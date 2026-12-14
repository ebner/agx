"""Compose-file mutation with a strict atomicity contract.

Pattern (a locked architecture rule — see AGENTS.md and
https://ebner.github.io/agx/concepts/architecture/):

1. Hold ``flock`` on ``<data-dir>/.agents.lock`` for the duration.
2. Read+mutate the compose doc with ``ruamel.yaml``. Reads come straight
   off the host mount in host-mount mode (fast), or are pulled from the
   VM in ``--data-dir-in-vm`` mode.
3. Dump the new content to a host-side temp at ``<host_data_dir>/.staging/<pid>-<uuid>.yml``.
4. ``multipass transfer`` the host temp into the VM's project dir at
   ``<vm_agents_root>/.compose.<pid>.<uuid>.new`` — same filesystem as
   the final ``docker-compose.yml``, so the subsequent rename is
   guaranteed atomic. Staging in the project dir also means the
   validation step sees the same relative ``volumes:`` paths that will
   run in production.
5. Validate inside the VM: ``docker compose --project-directory ...
   -f <staged> --env-file ... config -q``.
6. Atomic same-fs rename inside the VM: ``mv <staged> docker-compose.yml``.
7. Cleanup. Host temp goes away in ``finally``; VM-side stage gets a
   sweep on success and on any error path.

``cleanup_stale_temps(cfg)`` is called by ``vm.start`` and at the head
of every mutation, so stragglers from a prior crash never accumulate.

Works uniformly in both modes:

- **Host-mount mode** (default): the VM-side write also lands on the
  host through the multipass mount, so ``<data-dir>/docker-compose.yml``
  on the host is always the same file as ``/home/ubuntu/agents/docker-compose.yml``
  in the VM.
- **--data-dir-in-vm mode**: same VM-side mechanics; nothing lands on
  the host. Reads pull via ``multipass transfer`` first.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import io
import json
import os
import re
import time
import uuid
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any, Final

from ruamel.yaml import YAML

from agx_cli import mp, templates, ui
from agx_cli.config import AgentsConfig, DefaultsConfig
from agx_cli.errors import RuntimeFailure, UserError

HERMES_IMAGE_BASE: Final = "nousresearch/hermes-agent"
OPENCLAW_IMAGE_BASE: Final = "openclaw/openclaw"

# Hermes runtime env pin (see hermes_service_fragment).
HERMES_HOME_DIR: Final = "/opt/data"
# PATH for every command agx runs as ROOT in a Hermes container (compose
# exec --user 0, compose run --user 0, the cont-init hook): root-owned dirs
# only, the image's own PATH since v1.0.2. Images up to v1.0.0 (and agx's
# fragment until 2026-12) also listed the agent-writable /opt/data/.local/bin,
# so a binary the agent planted there (a fake `chown`) ran as root. The
# venv comes before the system dirs: agx's in-container probes need its
# python3 (ruamel.yaml).
HERMES_ROOT_PATH: Final = (
    "/opt/hermes/bin:/opt/hermes/.venv/bin:"
    "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
)

# OpenClaw: the image runs as ``node`` (uid 1000). Its state lives in
# these per-agent dirs (relative to ``<data-dir>/<name>/``) mounted under
# /home/node. ``.config`` carries OpenClaw's auth-profile secret key
# (``.config/openclaw``, part of upstream's official compose since 2.0)
# plus gh/git/... config; ``.local`` carries tools the agent installs
# (``~/.local/bin`` is on the image PATH, pnpm's global dir lives under
# ``.local/share``). The rest of /home/node stays image-owned on purpose:
# bind-mounting over it would hide files the image ships there.
OPENCLAW_RUNTIME_UID: Final = 1000
OPENCLAW_STATE_MOUNTS: Final = (
    (".openclaw", "/home/node/.openclaw"),
    ("workspace", "/home/node/.openclaw/workspace"),
    (".config", "/home/node/.config"),
    (".local", "/home/node/.local"),
)

# Toolkit-managed s6 cont-init.d perms hook (see templates.HERMES_CONT_INIT_FIXPERMS).
# Lives in the project dir (shared across all Hermes agents — it reads the
# runtime uid from the live container, so it's agent-independent) and is
# bind-mounted read-only into each Hermes container.
CONT_INIT_REL: Final = ".toolkit/cont-init/99-fixperms"
CONT_INIT_CONTAINER_PATH: Final = "/etc/cont-init.d/99-toolkit-fixperms"
# Sibling-service memory backends managed by the toolkit. Whitelisted by
# the same parsed (registry, repo) tuple check as the agent images so an
# attacker-controlled compose can't sneak in a typo-squatted variant.
OPENVIKING_IMAGE_BASE: Final = "volcengine/openviking"
# Firecrawl (self-hosted web-scrape backend). Five images; upstream
# publishes only floating tags (linux-amd64, latest) on GHCR — `agx
# firecrawl up` self-pins to the resolved digest on first run, so the
# compose file only ever references images by `@sha256:…`.
FIRECRAWL_API_IMAGE_BASE: Final = "ghcr.io/firecrawl/firecrawl"
FIRECRAWL_PLAYWRIGHT_IMAGE_BASE: Final = "ghcr.io/firecrawl/playwright-service"
FIRECRAWL_POSTGRES_IMAGE_BASE: Final = "ghcr.io/firecrawl/nuq-postgres"
FIRECRAWL_REDIS_IMAGE_BASE: Final = "redis"
FIRECRAWL_RABBITMQ_IMAGE_BASE: Final = "rabbitmq"
# Local-inference backends (Phase 1: Ollama, Phase 2: llama.cpp).
# Project-scoped sibling services like Firecrawl; one Ollama service
# serves every agent via Docker DNS. vLLM intentionally not in the
# allowlist — see GitHub issue #2 (libvirt + GPU passthrough); use
# `provider: custom + base_url` to point at an externally-hosted vLLM
# instead.
OLLAMA_IMAGE_BASE: Final = "ollama/ollama"
LLAMACPP_IMAGE_BASE: Final = "ghcr.io/ggml-org/llama.cpp"
# Honcho memory server (``agx honcho``): api + deriver share ONE image
# digest, the database runs pgvector. Both digest-pinned on first up.
HONCHO_IMAGE_BASE: Final = "ghcr.io/plastic-labs/honcho"
PGVECTOR_IMAGE_BASE: Final = "pgvector/pgvector"
# HTTPS for agent web UIs (``agx web``): the proxy runs the official Caddy
# image, certificates come from the official lego image (run by agx, never
# a compose service). Both digest-pinned on first ``agx web up``.
CADDY_IMAGE_BASE: Final = "caddy"
LEGO_IMAGE_BASE: Final = "goacme/lego"
ALLOWED_IMAGE_BASES: Final = frozenset(
    {
        HERMES_IMAGE_BASE,
        OPENCLAW_IMAGE_BASE,
        OPENVIKING_IMAGE_BASE,
        FIRECRAWL_API_IMAGE_BASE,
        FIRECRAWL_PLAYWRIGHT_IMAGE_BASE,
        FIRECRAWL_POSTGRES_IMAGE_BASE,
        FIRECRAWL_REDIS_IMAGE_BASE,
        FIRECRAWL_RABBITMQ_IMAGE_BASE,
        OLLAMA_IMAGE_BASE,
        LLAMACPP_IMAGE_BASE,
        HONCHO_IMAGE_BASE,
        PGVECTOR_IMAGE_BASE,
        CADDY_IMAGE_BASE,
        LEGO_IMAGE_BASE,
    }
)


def _yaml() -> YAML:
    y = YAML()
    y.preserve_quotes = True
    y.indent(mapping=2, sequence=4, offset=2)
    y.width = 4096  # never wrap, even on long port mappings
    return y


# ---------- locking ----------


@contextlib.contextmanager
def acquire_lock(data_dir: Path) -> Iterator[None]:
    """Hold an exclusive ``flock`` on ``<data-dir>/.agents.lock`` for the
    duration of a mutation. Mutation = any change to the compose file,
    .env, or an agent's config.yaml. Read-only callers do not lock.
    """
    lock_path = data_dir / ".agents.lock"
    lock_path.touch(exist_ok=True)
    with lock_path.open("r+b") as fd:
        try:
            fcntl.flock(fd.fileno(), fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fd.fileno(), fcntl.LOCK_UN)


# ---------- file I/O ----------


def load_compose(path: Path) -> Any:
    """Round-trip read. Returns a ruamel doc; falls back to an empty
    ``services: {}`` doc if the file is missing.
    """
    y = _yaml()
    if not path.exists():
        return y.load("services: {}\n")
    return y.load(path.read_text(encoding="utf-8"))


def dump_compose(doc: Any) -> str:
    """Round-trip dump as a string."""
    buf = io.StringIO()
    _yaml().dump(doc, buf)
    return buf.getvalue()


OVERRIDE_FILENAME = "docker-compose.override.yml"


def override_path(cfg: AgentsConfig) -> Path:
    """Host-side location of the user/toolkit-extra compose override.

    ``docker compose`` auto-merges this file alongside ``docker-compose.yml``
    when it sits next to it. The toolkit's main compose file is owned by
    the CLI (``agx reseat`` / ``upgrade`` rewrite blocks in it), so any
    user customization or `agx mount`-style additions live here instead.
    """
    return cfg.paths.host_data_dir / OVERRIDE_FILENAME


def read_override_doc(cfg: AgentsConfig) -> Any:
    """Round-trip read of the override file. Returns an empty
    ``services: {}`` doc if it doesn't exist yet — callers can build up
    additions and then write atomically.
    """
    return load_compose(override_path(cfg))


def override_file_args(cfg: AgentsConfig) -> list[str]:
    """Extra ``-f`` pair for the override file — present iff it exists.

    ``docker compose`` only auto-merges ``docker-compose.override.yml``
    when NO explicit ``-f`` is given. Every toolkit invocation pins the
    main compose with ``-f``, so the override layer (the delivery
    mechanism for ``agx mount`` and user hand edits — architecture
    rule #10) must be passed explicitly or it is silently ignored.

    Existence is checked against the host-side authoritative copy;
    the path handed to ``docker compose`` is the VM-side one (identical
    on bare-metal, where ``vm_agents_root == host_data_dir``).
    """
    if override_path(cfg).exists():
        return ["-f", f"{cfg.paths.vm_agents_root}/{OVERRIDE_FILENAME}"]
    return []


def write_override_atomically(cfg: AgentsConfig, doc: Any) -> None:
    """Write the override file via host-temp → rename (same-filesystem).

    The host-side copy is authoritative — :func:`override_file_args`
    checks it to decide whether the extra ``-f`` gets passed. In
    host-mount mode (and on bare-metal) the host write is all that's
    needed: the file lands in the very project dir the VM's ``docker
    compose`` reads. In ``--data-dir-in-vm`` mode the VM-side project
    dir is a separate filesystem, so the file is additionally mirrored
    into the VM via the same staging → transfer → atomic ``mv`` pattern
    the main compose uses. The VM mirror happens BEFORE the host
    ``os.replace``: if the transfer fails, the host copy — and thus the
    extra ``-f`` — stays at its previous state instead of pointing at a
    file the VM doesn't have.

    Atomic via ``os.replace`` on the same filesystem (host data-dir).
    """
    content = dump_compose(doc)
    target = override_path(cfg)
    tmp = host_staging_dir(cfg) / f"override-{os.getpid()}-{uuid.uuid4().hex[:8]}.yml"
    try:
        tmp.write_text(content, encoding="utf-8")
        if cfg.paths.data_dir_in_vm:
            _transfer_override_to_vm(cfg, tmp)
        os.replace(tmp, target)
        ui.info(f"compose: wrote {target}")
        await_vm_view(cfg, target)
    finally:
        tmp.unlink(missing_ok=True)


def write_override_validated(cfg: AgentsConfig, doc: Any) -> None:
    """:func:`write_override_atomically`, but only after the candidate
    override validates together with the current main compose (the plain
    writer publishes first; a broken override would strand every later
    compose command). Then :func:`require_vm_view`: callers use this for
    security-relevant changes (network membership of exposed agents)."""
    if not cfg.vm_runtime.is_populated():
        raise UserError("vm_runtime fields are not populated; run `agx vm init` first")
    tmp = host_staging_dir(cfg) / f"override-check-{os.getpid()}-{uuid.uuid4().hex[:8]}.yml"
    vm_stage = f"{cfg.paths.vm_agents_root}/.staging/{tmp.name}"
    try:
        tmp.write_text(dump_compose(doc), encoding="utf-8")
        if cfg.paths.data_dir_in_vm or cfg.vm.backend == "bare_metal":
            mp.transfer_to_vm(tmp, cfg.vm.name, vm_stage)
        else:
            require_vm_view(cfg, tmp)
        root = cfg.paths.vm_agents_root
        result = mp.exec_in_vm(
            cfg.vm.name,
            "docker",
            "compose",
            "--project-directory",
            str(root),
            "-f",
            f"{root}/docker-compose.yml",
            "-f",
            vm_stage,
            "--env-file",
            f"{root}/.env",
            "config",
            "-q",
            check=False,
        )
        if result.returncode != 0:
            raise UserError(f"override change doesn't validate: {result.stderr.strip()}")
    finally:
        tmp.unlink(missing_ok=True)
        if cfg.paths.data_dir_in_vm:
            mp.exec_in_vm(cfg.vm.name, "rm", "-f", vm_stage, check=False)
    write_override_atomically(cfg, doc)
    require_vm_view(cfg, override_path(cfg))


def rename_override_service(cfg: AgentsConfig, old_svc: str, new_svc: str) -> bool:
    """Move ``old_svc``'s override block to ``new_svc``, keys untouched
    (``agx rename``). Returns True iff it moved something. Idempotent:
    a block already under the new name (a resumed rename) is left as
    is. Caller holds the lock and must run this BEFORE the main compose
    renames the service: the main write validates the merged view, and
    an override block for a service the main file lacks fails it."""
    doc = read_override_doc(cfg)
    services = doc.get("services") or {}
    if old_svc not in services:
        return False
    if new_svc in services:
        raise UserError(
            f"{OVERRIDE_FILENAME} has blocks for both {old_svc!r} and {new_svc!r}; "
            f"merge them by hand and re-run"
        )
    services[new_svc] = services.pop(old_svc)
    write_override_atomically(cfg, doc)
    return True


def _transfer_override_to_vm(cfg: AgentsConfig, src: Path) -> None:
    """Mirror a host file into the VM as ``<vm_agents_root>/docker-compose.override.yml``
    via stage → atomic ``mv`` (``--data-dir-in-vm`` only; the VM project
    dir is a separate filesystem there)."""
    vm_stage = f"{cfg.paths.vm_agents_root}/.compose.{os.getpid()}.{uuid.uuid4().hex[:8]}.new"
    vm_target = f"{cfg.paths.vm_agents_root}/{OVERRIDE_FILENAME}"
    try:
        mp.transfer_to_vm(src, cfg.vm.name, vm_stage)
        mp.exec_in_vm(cfg.vm.name, "mv", vm_stage, vm_target)
    except Exception:
        mp.exec_in_vm(cfg.vm.name, "rm", "-f", vm_stage, check=False)
        raise


def sync_override_to_vm(cfg: AgentsConfig, *, only_if_missing: bool = False) -> bool:
    """Push the host-side override file into the VM project dir
    (``--data-dir-in-vm`` only). Returns ``True`` iff a file was pushed.
    ``only_if_missing`` skips the push when the VM already has a mirror
    (``vm start``'s heal path — never clobbers a live copy).

    The host copy is authoritative and outlives the VM: ``vm rebuild``
    destroys the VM disk (and with it the mirror that
    :func:`write_override_atomically` made), while the host file — and
    therefore the extra ``-f`` from :func:`override_file_args` — stays.
    Without re-pushing, every ``docker compose`` verb in the fresh VM
    fails on the missing file, which stranded ``agx mount`` users
    after a rebuild. Called from the in-VM data-dir seeding that
    ``vm init`` (and hence ``vm rebuild``) runs. The raw file is
    transferred verbatim so user hand edits keep their formatting.
    No-op in host-mount mode and on bare-metal (one filesystem) or when
    there is no host override.
    """
    src = override_path(cfg)
    if not cfg.paths.data_dir_in_vm or not src.exists():
        return False
    if only_if_missing:
        vm_copy = f"{cfg.paths.vm_agents_root}/{OVERRIDE_FILENAME}"
        if mp.exec_in_vm(cfg.vm.name, "test", "-f", vm_copy, check=False).returncode == 0:
            return False
    _transfer_override_to_vm(cfg, src)
    ui.info(f"compose: mirrored {OVERRIDE_FILENAME} into the VM")
    return True


def host_staging_dir(cfg: AgentsConfig) -> Path:
    """Host-side scratch dir for anything that's about to be
    ``multipass transfer``\\ -ed into the VM (compose files, Hermes
    config.yaml writes, codex sandbox Dockerfiles, codex auth tars).

    Lives under ``<host_data_dir>/.staging/``. Two reasons:

    - Snap-confined ``multipass`` (the default Ubuntu install) cannot
      SFTP from ``/tmp/`` (``cannot access``) and the snap home
      interface excludes dotfiles in ``$HOME`` (so ``~/.cache/`` also
      fails with ``Permission denied``).
    - The host data dir is already ``multipass mount``ed into the VM,
      which means multipass has explicit access to it — guaranteed
      readable across both snap and deb installs of multipass.
    """
    from agx_cli import backup_tags

    d = cfg.paths.host_data_dir / ".staging"
    if not d.is_dir():
        d.mkdir(parents=True, exist_ok=True)
        backup_tags.tag_dir(d)
    return d


def ensure_cont_init_script(cfg: AgentsConfig) -> None:
    """Materialize the toolkit-managed s6 cont-init.d perms hook in the
    project dir so the Hermes fragment's read-only bind-mount source exists
    (and is executable) before any container start.

    The script is shared across all Hermes agents and rewritten on every
    call, so a template bump propagates on the next create / reseat /
    recreate. Idempotent. Materialized by the toolkit paths that (re)start a
    Hermes container with this fragment — ``create`` (before the fragment is
    written), ``reseat``, ``fix-perms``, and ``upgrade`` — *before* the
    ``compose up`` they issue. The file then persists on the project dir, so
    other recreate paths (``secret set``, ``memory``, ``codex skill-*``, vm
    rebuild) find it already present; a template bump is re-applied on the
    next ``reseat``.

    Defends against the "Docker auto-created a directory at the bind source"
    race: if a ``compose up`` ran before the file existed, the daemon creates
    an (empty) directory at the mount path. We detect that and remove it so
    the atomic file write below succeeds rather than raising ``IsADirectoryError``.

    Two write paths, mirroring the rest of the module:

    - Host-mounted data dir (multipass / libvirt / bare-metal): write
      straight into ``<host_data_dir>/<CONT_INIT_REL>``. That dir is already
      mounted into the VM at ``vm_agents_root``, so the file appears there
      with its mode bits intact — the exec bit survives host → 9p →
      container bind-mount (verified), which s6-overlay requires for
      cont-init.d scripts.
    - ``--data-dir-in-vm``: stage on the host, ``multipass transfer`` into a
      VM-side temp in the target dir, ``chmod 0755`` the temp, then ``mv`` it
      into place — so a crash never leaves a partial/non-executable hook.
    """
    body = templates.HERMES_CONT_INIT_FIXPERMS
    if cfg.paths.data_dir_in_vm:
        vm_path = f"{cfg.paths.vm_agents_root}/{CONT_INIT_REL}"
        vm_dir = vm_path.rsplit("/", 1)[0]
        vm_tmp = f"{vm_path}.{os.getpid()}.{uuid.uuid4().hex[:8]}.new"
        host_temp = host_staging_dir(cfg) / f"continit-{os.getpid()}-{uuid.uuid4().hex[:8]}.sh"
        try:
            host_temp.write_text(body, encoding="utf-8")
            mp.exec_in_vm(cfg.vm.name, "mkdir", "-p", vm_dir)
            # Clear a stray Docker-auto-created directory at the final path.
            mp.exec_in_vm(cfg.vm.name, "rmdir", vm_path, check=False)
            mp.transfer_to_vm(host_temp, cfg.vm.name, vm_tmp)
            mp.exec_in_vm(cfg.vm.name, "chmod", "0755", vm_tmp)
            mp.exec_in_vm(cfg.vm.name, "mv", vm_tmp, vm_path)
        except Exception:
            mp.exec_in_vm(cfg.vm.name, "rm", "-f", vm_tmp, check=False)
            raise
        finally:
            host_temp.unlink(missing_ok=True)
        return

    target = cfg.paths.host_data_dir / CONT_INIT_REL
    target.parent.mkdir(parents=True, exist_ok=True)
    # If a `compose up` beat us to it, Docker created an (empty) directory at
    # the bind source. Remove it so the rename below lands a file, not EISDIR.
    if target.is_dir() and not target.is_symlink():
        target.rmdir()
    # Atomic create with the exec bit set, via same-filesystem rename
    # (staging dir and target both live under the host data dir).
    tmp = host_staging_dir(cfg) / f"continit-{os.getpid()}-{uuid.uuid4().hex[:8]}.sh"
    try:
        tmp.write_text(body, encoding="utf-8")
        os.chmod(tmp, 0o755)
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)
    await_vm_view(cfg, target)


# How long a host-side write may take to show up in the VM. virtiofs
# (libvirt) caches attributes/dentries for ~1 s by default: a host
# rename was measured invisible to the VM for 0.5-1 s, so an
# `agx mount remove --restart` handed `docker compose up` the OLD
# override, compose saw no change, and the container kept the removed
# bind mount. 9p (multipass) has its own caching; the check is cheap.
VM_VIEW_TIMEOUT_S = 5.0


def await_vm_view(cfg: AgentsConfig, host_path: Path) -> None:
    """Block until the VM reads ``host_path``'s current content.

    Call after a host-side write that a VM-side ``docker compose`` (or
    container start) consumes right away: override file, per-agent and
    project ``.env``, the cont-init hook. No-op on bare-metal (same
    filesystem) and under ``--data-dir-in-vm`` (those writes go through
    the VM already). Never raises: on timeout it warns and the caller
    proceeds.
    """
    if cfg.vm.backend not in ("multipass", "libvirt") or cfg.paths.data_dir_in_vm:
        return
    try:
        rel = host_path.relative_to(cfg.paths.host_data_dir)
        want = hashlib.sha256(host_path.read_bytes()).hexdigest()
    except (ValueError, OSError):
        return
    vm_path = f"{cfg.paths.vm_agents_root}/{rel.as_posix()}"
    deadline = time.monotonic() + VM_VIEW_TIMEOUT_S
    while True:
        res = mp.exec_in_vm(cfg.vm.name, "sha256sum", vm_path, check=False)
        got = res.stdout.split()[0] if res.returncode == 0 and res.stdout.split() else None
        if got == want:
            return
        if time.monotonic() >= deadline:
            ui.warn(
                f"the VM still sees an outdated {vm_path} after {VM_VIEW_TIMEOUT_S:.0f}s "
                "(shared-folder caching); if the change doesn't take effect, re-run the command"
            )
            return
        time.sleep(0.2)


def require_vm_view(cfg: AgentsConfig, host_path: Path) -> None:
    """Strict :func:`await_vm_view`: raise instead of warning when the VM
    does not see ``host_path``'s current content within the timeout.

    For files whose stale copy must never be used (Honcho's env and config
    generations): starting a container on an old secret or config is worse
    than refusing."""
    if cfg.vm.backend not in ("multipass", "libvirt") or cfg.paths.data_dir_in_vm:
        return
    rel = host_path.relative_to(cfg.paths.host_data_dir)
    want = hashlib.sha256(host_path.read_bytes()).hexdigest()
    vm_path = f"{cfg.paths.vm_agents_root}/{rel.as_posix()}"
    deadline = time.monotonic() + VM_VIEW_TIMEOUT_S
    while True:
        res = mp.exec_in_vm(cfg.vm.name, "sha256sum", vm_path, check=False)
        got = res.stdout.split()[0] if res.returncode == 0 and res.stdout.split() else None
        if got == want:
            return
        if time.monotonic() >= deadline:
            raise RuntimeFailure(
                f"the VM does not see the current {vm_path} (read as the VM user) after "
                f"{VM_VIEW_TIMEOUT_S:.0f}s; refusing to start on a stale or unreadable copy"
            )
        time.sleep(0.2)


def cleanup_stale_temps(cfg: AgentsConfig) -> None:
    """Sweep any ``.compose.*.new`` left behind in the VM project dir by
    prior crashes. Also sweeps host-side stragglers from this process.

    Safe to call before the VM exists (it just no-ops).
    """
    for tmp in host_staging_dir(cfg).glob("*.yml"):
        with contextlib.suppress(OSError):
            tmp.unlink()
    if not cfg.vm_runtime.is_populated():
        return
    mp.exec_bash(
        cfg.vm.name,
        f"rm -f {cfg.paths.vm_agents_root}/.compose.*.new 2>/dev/null || true",
        check=False,
    )


def read_compose_doc(cfg: AgentsConfig) -> Any:
    """Read the current compose YAML, transparent to ``data_dir_in_vm`` mode.

    In host-mount mode this is a direct file read off the mount. In
    ``--data-dir-in-vm`` mode it ``multipass transfer``s from the VM
    into a host temp, parses, and deletes the temp.
    """
    if cfg.paths.data_dir_in_vm:
        host_temp = host_staging_dir(cfg) / f"read-{os.getpid()}-{uuid.uuid4().hex[:8]}.yml"
        try:
            mp.transfer_from_vm(
                cfg.vm.name,
                f"{cfg.paths.vm_agents_root}/docker-compose.yml",
                host_temp,
            )
            return load_compose(host_temp)
        finally:
            host_temp.unlink(missing_ok=True)
    return load_compose(cfg.paths.host_data_dir / "docker-compose.yml")


def write_compose_atomically(cfg: AgentsConfig, doc: Any) -> None:
    """Host-temp → multipass transfer → validate via docker compose config -q →
    VM-side ``mv``. Same flow in both ``data_dir_in_vm`` modes.

    Sweeps stale temps before staging so a half-finished previous run
    can never confuse this one. Cleans up its own host temp in
    ``finally`` and rms the VM stage on any error.
    """
    if not cfg.vm_runtime.is_populated():
        raise UserError("vm_runtime fields are not populated; run `agx vm init` first")

    cleanup_stale_temps(cfg)

    content = dump_compose(doc)
    pid = os.getpid()
    suffix = uuid.uuid4().hex[:8]
    stage_name = f".compose.{pid}.{suffix}.new"
    vm_stage = f"{cfg.paths.vm_agents_root}/{stage_name}"
    vm_target = f"{cfg.paths.vm_agents_root}/docker-compose.yml"
    host_temp = host_staging_dir(cfg) / f"{pid}-{suffix}.yml"

    try:
        host_temp.write_text(content, encoding="utf-8")
        mp.transfer_to_vm(host_temp, cfg.vm.name, vm_stage)
        _validate_via_vm(cfg, vm_stage)
        mp.exec_in_vm(cfg.vm.name, "mv", vm_stage, vm_target)
        ui.info(f"compose: wrote {vm_target}")
    except Exception:
        mp.exec_in_vm(cfg.vm.name, "rm", "-f", vm_stage, check=False)
        raise
    finally:
        host_temp.unlink(missing_ok=True)


def _validate_via_vm(cfg: AgentsConfig, vm_path: str) -> None:
    # The override is merged into every runtime compose invocation, so
    # validate the same combined view — a broken override (or a staged
    # main compose that conflicts with it) is caught at write time
    # instead of on the next `compose up`.
    env_file = f"{cfg.paths.vm_agents_root}/.env"
    project_dir = str(cfg.paths.vm_agents_root)
    result = mp.exec_in_vm(
        cfg.vm.name,
        "docker",
        "compose",
        "--project-directory",
        project_dir,
        "-f",
        vm_path,
        *override_file_args(cfg),
        "--env-file",
        env_file,
        "config",
        "-q",
        check=False,
    )
    if result.returncode != 0:
        raise UserError(f"compose file invalid: {result.stderr.strip()}")


# ---------- service fragments ----------


def hermes_service_fragment(
    *,
    name: str,
    cfg: AgentsConfig,
    port: int,
    image_tag: str,
) -> dict[str, Any]:
    """Compose service block for a Hermes agent.

    Mounts the per-agent data dir at /opt/data ($HERMES_HOME for the
    official image) and the toolkit's cont-init perms hook.

    Deliberately NO Docker socket: whoever can use it controls the whole
    daemon (every agent's data and secrets). Only Hermes' docker sandbox
    (``terminal.backend: docker``) would need it, and that sandbox does
    not work under agx (see AGENTS.md). Before 2026-11 every fragment
    carried it anyway; ``agx reseat`` drops that old entry and doctor's
    ``docker_socket`` check flags agents that still have it.

    Deliberately NO mount of the toolkit-scoped ``<data-dir>/.codex``: a
    Hermes agent authenticates its ``openai-codex`` provider inside the
    container (``hermes auth add openai-codex``) so the credential and
    its single-use OAuth refresh chain are owned by the agent alone —
    two copies of one chain invalidate each other on refresh.

    No ``user:`` override. Under rootless Docker, container UID 0 (the
    image's default entrypoint user) maps to the rootless host user
    (``ubuntu`` / uid 1000 in the VM), which through the multipass
    ``-u 1000:1000`` mapping is the host user owning the data dir on
    the host. Setting ``user: 1000:1000`` would force the container into
    a subuid that does NOT match the multipass mount ownership, breaking
    every write into ``/opt/data``.

    HOME mirrors the image instead of fighting it: ``docker exec``
    (``agx exec``/``doctor``) bypasses the entrypoint, so it is pinned to
    the runtime user's passwd home ``/opt/data`` (persisted: anything a
    shell, the gateway or ``gh``/``git``/``npm`` writes under ``~``
    survives every recreate). Tool subprocesses get Hermes' per-profile
    ``$HERMES_HOME/home`` on top of that. PATH is NOT pinned (it was until
    2026-12): the image's own ``Config.Env`` PATH applies, so an image
    that hardens it (v1.0.2 dropped the agent-writable
    ``/opt/data/.local/bin`` from root's PATH) isn't undone here. Root
    commands agx runs get :data:`HERMES_ROOT_PATH` explicitly.

    A fixed ``hostname``: Docker's default is the container id, which
    changes on every recreate, and Hermes' Honcho plugin files every
    session under a Honcho scope named after the short hostname — so each
    recreate started a new scope and stranded the old one.
    """
    return {
        "image": f"{HERMES_IMAGE_BASE}:{image_tag}",
        "container_name": f"hermes-{name}",
        "hostname": f"hermes-{name}",
        "restart": "unless-stopped",
        "command": "gateway run",
        "ports": [f"127.0.0.1:{port}:8642"],
        "volumes": [
            f"./{name}/.data:/opt/data",
            # Toolkit-managed perms hook. Runs as root on every boot to
            # chown image-baked install paths + pre-create the gateway
            # logdir, so rootless-Docker perm drift no longer needs a
            # post-recreate `agx fix-perms`. Source materialized by
            # compose.ensure_cont_init_script before any container start.
            f"./{CONT_INIT_REL}:{CONT_INIT_CONTAINER_PATH}:ro",
        ],
        # Per-agent secrets: KEY=VALUE pairs in `<data-dir>/<name>/.env`
        # become container env. Skills like firecrawl read their API keys
        # from there. Managed via `agx secret {set,unset,list,clear}`.
        # File is created (empty) by `agx create` so compose validation
        # never trips on a missing path.
        "env_file": [f"./{name}/.env"],
        "environment": {
            # The runtime user's passwd home — ON the bind mount, so what
            # `docker exec` processes (`agx exec` sessions) write under ~
            # survives recreates; a HOME on the container overlay would be
            # wiped each time. The gateway itself always gets HOME from
            # passwd (s6 resets it).
            "HOME": HERMES_HOME_DIR,
            # The Hermes image entrypoint reads HERMES_UID/GID to remap
            # its internal `hermes` user (default uid 10000) and chown
            # /opt/data before `gosu hermes`. WITHOUT these vars the
            # entrypoint skips the remap, hermes stays at uid 10000, and
            # the toolkit's `--user 1000:1000` exec ends up at a uid no
            # in-container user matches — every `agx exec coder
            # hermes ...` then hits "permission denied" on /opt/data
            # (which is mode 700 owned by the entrypoint's hermes).
            # Interpolated from `.env` (HERMES_UID/HERMES_GID are written
            # there by `vm init` to the host user's primary uid/gid).
            "HERMES_UID": "${HERMES_UID}",
            "HERMES_GID": "${HERMES_GID}",
            # Firecrawl self-host wiring (project-level, set by
            # `agx firecrawl up`). ``${X:-}`` keeps these empty when
            # firecrawl is off so firecrawl-py's "non-empty key" check
            # only succeeds when the user actually opted in.
            "FIRECRAWL_API_KEY": "${FIRECRAWL_API_KEY:-}",
            "FIRECRAWL_API_URL": "${FIRECRAWL_API_URL:-}",
            # No unattended installs. Hermes >= v0.23.5 installs the plugin
            # catalog's "default" plugins into every profile on every boot,
            # profile create and CLI start (v1.0.0: google, Hermes Mobile,
            # qqbot, weixin; the live catalog can add more), and lazily
            # installs optional SDKs on first use. This is the only switch
            # that covers every profile (security.allow_lazy_installs is
            # per profile, and a new profile starts without it). Explicit
            # installs (`hermes plugins install --yes-deps`, `plugins
            # enable`, `hermes pm install`) still work. Upstream calls the
            # variable internal; doctor's `default_plugins` check notices
            # if it stops working.
            "HERMES_DISABLE_LAZY_INSTALLS": "1",
        },
        "mem_limit": cfg.defaults.hermes_mem_limit,
        "cpus": cfg.defaults.hermes_cpus,
        "pids_limit": cfg.defaults.agent_pids_limit,
    }


def openviking_sidecar_fragment(
    *,
    agent_name: str,
    image_tag: str,
    api_key_env: str | None,
    embed_provider_url: str,
    embed_model: str,
    llm_provider_url: str,
    llm_model: str,
) -> dict[str, Any]:
    """Compose service block for a per-agent OpenViking memory sidecar.

    OpenViking ships as a long-running HTTP service. We bind it to
    ``127.0.0.1`` only — the Hermes container reaches it over the
    docker default network using the service name as DNS. The data
    volume sits under the agent's host dir so ``agx export``
    captures it.

    ``api_key_env``, if set, is the name of an env var present in the
    project ``.env`` carrying the user's OpenAI-compatible bearer
    token (for vendor-cloud Ollama endpoints, or an nginx-protected
    Ollama). Vanilla Ollama uses no auth — leave it None.
    """
    env: dict[str, str] = {
        "OPENVIKING_EMBEDDING_PROVIDER": "openai_compatible",
        "OPENVIKING_EMBEDDING_BASE_URL": embed_provider_url,
        "OPENVIKING_EMBEDDING_MODEL": embed_model,
        "OPENVIKING_LLM_PROVIDER": "openai_compatible",
        "OPENVIKING_LLM_BASE_URL": llm_provider_url,
        "OPENVIKING_LLM_MODEL": llm_model,
    }
    if api_key_env:
        env["OPENVIKING_EMBEDDING_API_KEY"] = "${" + api_key_env + "}"
        env["OPENVIKING_LLM_API_KEY"] = "${" + api_key_env + "}"
    return {
        "image": f"{OPENVIKING_IMAGE_BASE}:{image_tag}",
        "container_name": f"openviking-{agent_name}",
        "restart": "unless-stopped",
        "volumes": [
            f"./{agent_name}/.openviking:/home/openviking/data",
        ],
        "environment": env,
        # No host port mapping — only the Hermes container talks to it
        # via the default docker network. Reachable inside the network
        # as `http://openviking-<agent>:1933`.
        "expose": ["1933"],
    }


def openclaw_service_fragment(
    *,
    name: str,
    port: int,
    image_tag: str,
    pids_limit: int = DefaultsConfig().agent_pids_limit,
) -> dict[str, Any]:
    """Compose service block for an OpenClaw agent.

    No Codex mount — OpenClaw manages its own bundled Codex plugin.
    Multicast (Bonjour) is disabled because Docker bridges don't forward
    it reliably.
    """
    return {
        "image": f"{OPENCLAW_IMAGE_BASE}:{image_tag}",
        "container_name": f"openclaw-{name}",
        "restart": "unless-stopped",
        "ports": [f"127.0.0.1:{port}:18789"],
        "volumes": [f"./{name}/{sub}:{target}" for sub, target in OPENCLAW_STATE_MOUNTS],
        "environment": {
            "OPENCLAW_DISABLE_BONJOUR": "1",
            # Firecrawl self-host wiring (project-level, set by
            # `agx firecrawl up`). OpenClaw's bundled Firecrawl
            # plugin reads ``FIRECRAWL_API_KEY`` + ``FIRECRAWL_BASE_URL``
            # — NOT ``FIRECRAWL_API_URL`` like Hermes — so we bridge
            # the env-var-name asymmetry here via compose interpolation
            # from the same project ``.env`` entry. ``${X:-}`` keeps
            # the values empty when firecrawl is off so OpenClaw's
            # "plugin configured?" check correctly reports unconfigured.
            #
            # Note: setting the env vars is NOT enough on its own —
            # OpenClaw also needs ``plugins.entries.firecrawl.enabled:
            # true`` flipped in its in-container config, which happens
            # the first time the user picks Firecrawl during
            # ``openclaw onboard`` / ``openclaw configure``. The toolkit
            # stays out of OpenClaw's plugin lifecycle by design.
            "FIRECRAWL_API_KEY": "${FIRECRAWL_API_KEY:-}",
            "FIRECRAWL_BASE_URL": "${FIRECRAWL_API_URL:-}",
        },
        # See hermes_service_fragment for the per-agent .env story.
        "env_file": [f"./{name}/.env"],
        # See DefaultsConfig.agent_pids_limit.
        "pids_limit": pids_limit,
    }


# ---------- firecrawl (project-level self-host) ----------


FIRECRAWL_SERVICE_PREFIX: Final = "firecrawl-"

# ---------- local inference (Phase 1: Ollama, Phase 2: llama.cpp) ----------

OLLAMA_SERVICE_NAME: Final = "ollama"
OLLAMA_DEFAULT_PORT: Final = 11434
LLAMACPP_SERVICE_PREFIX: Final = "llama-cpp-"
# Where the ollama container sees the shared llama-cpp GGUF dir
# (``<data-dir>/models/llama-cpp/``). ``agx model pull --engine
# llama-cpp`` runs hf_hub_download inside the ollama container and MUST
# target this path — anything else lands on the container overlay and is
# wiped on recreate.
LLAMACPP_DOWNLOAD_MOUNT: Final = "/llama-cpp"


def ollama_service_fragment(*, image: str, port: int = OLLAMA_DEFAULT_PORT) -> dict[str, Any]:
    """Compose block for the project-scoped Ollama inference server.

    One Ollama instance serves every Hermes agent over the project's
    default docker network as ``http://ollama:11434/v1``. The host port
    is bound to ``127.0.0.1`` so a host-side ``ollama`` CLI invocation
    works (useful for debugging), but it is NEVER exposed to the
    network — Ollama has no auth, so a bind to 0.0.0.0 would expose
    every loaded model to the LAN.

    Models live on a bind mount at ``./models/ollama/`` (relative to
    the project compose dir, i.e. ``<data-dir>/models/ollama/``) so
    they're host-visible for inspection and survive ``agx inference
    down``. The full Ollama blob store layout is under that path
    (manifests + blobs subdirs).

    A second bind at ``./models/llama-cpp/`` → :data:`LLAMACPP_DOWNLOAD_MOUNT`
    exists because ``agx model pull --engine llama-cpp`` reuses this
    container as its HF download host (it has Python; no extra image
    needed). Downloads land host-visible in the same dir the per-model
    ``llama-cpp-*`` services mount read-only at ``/models``. An ollama
    container created from the pre-bind fragment only gains this mount
    on recreate (``agx inference down ollama && agx inference up
    ollama``) — the pull path probes for it and refuses with that hint.

    ``OLLAMA_KEEP_ALIVE: -1m`` keeps loaded models in RAM until
    explicitly evicted; the default 5-minute idle timeout would
    constantly unload-and-reload the agent's chosen model between
    requests on a low-traffic agent setup, defeating the cache.

    ``mem_limit`` deliberately not set: model weights + KV cache size
    varies wildly across models (~2 GB for 1.5B Q4, ~6 GB for 7B Q4,
    ~10 GB for 13B Q4), and a hard cap would kill loads. Users on
    constrained VMs (RPi5) pick smaller models; doctor's
    ``inference_model_memory_fit`` warns if the chosen model exceeds
    75% of VM RAM.
    """
    return {
        "image": image,
        "container_name": OLLAMA_SERVICE_NAME,
        "restart": "unless-stopped",
        "ports": [f"127.0.0.1:{port}:11434"],
        "volumes": [
            "./models/ollama:/root/.ollama",
            f"./models/llama-cpp:{LLAMACPP_DOWNLOAD_MOUNT}",
        ],
        "environment": {
            "OLLAMA_HOST": "0.0.0.0:11434",
            "OLLAMA_KEEP_ALIVE": "-1m",
        },
        "expose": ["11434"],
        # Healthcheck via Ollama's own /api/tags. Doctor reuses the
        # same path for its `inference_health` probe.
        "healthcheck": {
            "test": [
                "CMD-SHELL",
                "ollama list >/dev/null 2>&1 || exit 1",
            ],
            "interval": "30s",
            "timeout": "5s",
            "retries": 3,
            "start_period": "20s",
        },
    }


def llamacpp_service_fragment(
    *,
    model_slug: str,
    image: str,
    gguf_relative_path: str,
    port: int,
    ctx_size: int = 4096,
    n_gpu_layers: int = 0,
) -> dict[str, Any]:
    """Compose block for ONE llama.cpp server bound to ONE GGUF file.

    Unlike Ollama, llama.cpp's server is single-model — each loaded
    model is a separate `llama-server` process. We model this as one
    compose service per model, named ``llama-cpp-<slug>``. The slug is
    a sanitized form of the model name (lowercase, ``[a-z0-9-]+``).

    ``gguf_relative_path`` is relative to the shared models dir
    (``<data-dir>/models/llama-cpp/``); the container mounts that dir
    read-only at ``/models``.

    ``ctx_size`` and ``n_gpu_layers`` are exposed because they're the
    two knobs that materially affect a llama-server's resource budget;
    other tuning belongs in ``docker-compose.override.yml``.

    The host port is bound to ``127.0.0.1`` for the same reason as
    Ollama (no auth on the server).
    """
    return {
        "image": image,
        "container_name": f"{LLAMACPP_SERVICE_PREFIX}{model_slug}",
        "restart": "unless-stopped",
        "ports": [f"127.0.0.1:{port}:8080"],
        "volumes": ["./models/llama-cpp:/models:ro"],
        "command": [
            "--server",
            "--host",
            "0.0.0.0",
            "--port",
            "8080",
            "-m",
            f"/models/{gguf_relative_path}",
            "-c",
            str(ctx_size),
            "-ngl",
            str(n_gpu_layers),
        ],
        "expose": ["8080"],
    }


def firecrawl_service_fragments(
    *,
    images: dict[str, str],
) -> dict[str, dict[str, Any]]:
    """Build the five compose service blocks for a self-hosted Firecrawl
    stack: ``firecrawl-api``, ``firecrawl-playwright``, ``firecrawl-redis``,
    ``firecrawl-rabbitmq``, ``firecrawl-postgres``.

    ``images`` keys: ``api``, ``playwright``, ``redis``, ``rabbitmq``,
    ``postgres`` — each maps to a digest-pinned image reference
    (``ghcr.io/firecrawl/firecrawl@sha256:…``). The toolkit resolves
    floating upstream tags to digests on first ``agx firecrawl up``
    so the compose file only ever sees pinned refs.

    Design notes:

    - Only the api expects to be reachable from sibling containers; it
      listens on port 3002 over the project's default docker network
      and is NOT published on the host (use ``agx firecrawl logs``
      / shell-into-VM debugging if you need to inspect it).
    - Postgres is on a bind-mount under ``./firecrawl/postgres/`` so
      ``agx export`` and duplicity cover it. Redis + RabbitMQ stay
      ephemeral — losing in-flight scrape jobs on restart is fine.
    - Playwright is the resource hog. We cap concurrency at 2 pages
      and block media downloads via env, which keeps idle RAM under
      ~600 MB on a single-user setup.
    - ``host.docker.internal:host-gateway`` mirrors upstream's
      compose so the api can reach the host where applicable; it
      works fine under rootless Docker on Linux 6.x.
    """
    return {
        "firecrawl-api": {
            "image": images["api"],
            "container_name": "firecrawl-api",
            "restart": "unless-stopped",
            "environment": {
                "PORT": "3002",
                "HOST": "0.0.0.0",
                "USE_DB_AUTHENTICATION": "false",
                "BULL_AUTH_KEY": "${FIRECRAWL_BULL_AUTH_KEY}",
                "REDIS_URL": "redis://firecrawl-redis:6379",
                # Firecrawl uses TWO distinct Redis clients: REDIS_URL
                # for the job queue, REDIS_RATE_LIMIT_URL for the
                # rate-limiter + session store. Both default to
                # 127.0.0.1:6379 in-source if unset, which fails
                # silently in a multi-container setup — the api logs
                # ECONNREFUSED on the rate-limit client and every
                # /v1/scrape request 408s.
                "REDIS_RATE_LIMIT_URL": "redis://firecrawl-redis:6379",
                "PLAYWRIGHT_MICROSERVICE_URL": "http://firecrawl-playwright:3000/scrape",
                "NUQ_RABBITMQ_URL": "amqp://firecrawl-rabbitmq:5672",
                "POSTGRES_HOST": "firecrawl-postgres",
                "POSTGRES_USER": "postgres",
                "POSTGRES_PASSWORD": "${FIRECRAWL_POSTGRES_PASSWORD}",
                "POSTGRES_DB": "postgres",
            },
            "depends_on": {
                "firecrawl-redis": {"condition": "service_started"},
                "firecrawl-playwright": {"condition": "service_started"},
                "firecrawl-rabbitmq": {"condition": "service_healthy"},
                "firecrawl-postgres": {"condition": "service_healthy"},
            },
            "extra_hosts": ["host.docker.internal:host-gateway"],
            "expose": ["3002"],
            "mem_limit": "3g",
            "cpus": 2.0,
        },
        "firecrawl-playwright": {
            "image": images["playwright"],
            "container_name": "firecrawl-playwright",
            "restart": "unless-stopped",
            "environment": {
                "PORT": "3000",
                "BLOCK_MEDIA": "true",
                "MAX_CONCURRENT_PAGES": "2",
            },
            "tmpfs": ["/tmp/.cache:size=1g"],
            "expose": ["3000"],
            "mem_limit": "2g",
            "cpus": 2.0,
        },
        "firecrawl-redis": {
            "image": images["redis"],
            "container_name": "firecrawl-redis",
            "restart": "unless-stopped",
            # Disable both RDB snapshots and AOF — queue state is fine
            # to drop on restart for a single-user setup, and avoids the
            # SQLite-WAL-on-9p class of issue documented in AGENTS.md
            # for redis' append-only-log under host-mount mode.
            "command": ["redis-server", "--save", "", "--appendonly", "no"],
            "expose": ["6379"],
            "mem_limit": "512m",
        },
        "firecrawl-rabbitmq": {
            "image": images["rabbitmq"],
            "container_name": "firecrawl-rabbitmq",
            "restart": "unless-stopped",
            "expose": ["5672"],
            "healthcheck": {
                "test": ["CMD", "rabbitmq-diagnostics", "ping"],
                "interval": "10s",
                "timeout": "5s",
                "retries": 6,
            },
            "mem_limit": "512m",
        },
        "firecrawl-postgres": {
            "image": images["postgres"],
            "container_name": "firecrawl-postgres",
            "restart": "unless-stopped",
            "environment": {
                "POSTGRES_USER": "postgres",
                "POSTGRES_PASSWORD": "${FIRECRAWL_POSTGRES_PASSWORD}",
                "POSTGRES_DB": "postgres",
            },
            "volumes": ["./firecrawl/postgres:/var/lib/postgresql/data"],
            "expose": ["5432"],
            "healthcheck": {
                "test": ["CMD-SHELL", "pg_isready -U postgres"],
                "interval": "5s",
                "timeout": "3s",
                "retries": 10,
            },
            "mem_limit": "512m",
        },
    }


# ---------- honcho ----------

HONCHO_SERVICES: Final = ("honcho-db", "honcho-api", "honcho-deriver")
# Top-level network only the honcho services join. ``internal: true``: no
# route out, so the database is reachable from honcho-api/-deriver only.
# The name can't collide with an agent: agent names are lowercase
# ``[a-z0-9-]`` and never start with ``agx-`` networks (agx writes no others).
HONCHO_NETWORK: Final = "agx-honcho-internal"
HONCHO_DB_USER: Final = "honcho"
HONCHO_DB_NAME: Final = "honcho"
_SHA256_REF = re.compile(r"^(?P<repo>[^@\s]+)@sha256:[0-9a-f]{64}$")


def validate_honcho_pin(role: str, ref: str) -> str:
    """``ref`` must be a digest pin of the image the role requires
    (``app`` = Honcho, ``db`` = pgvector). Returns the ref."""
    want = {"app": HONCHO_IMAGE_BASE, "db": PGVECTOR_IMAGE_BASE}.get(role)
    if want is None:
        raise UserError(f"unknown honcho image role {role!r}")
    m = _SHA256_REF.match(ref)
    if not m or m.group("repo") != want:
        raise UserError(f"honcho {role} image must be {want}@sha256:<digest>, got {ref!r}")
    validate_image_ref(ref)
    return ref


HONCHO_TOKENIZER_DIR: Final = "tokenizer"
HONCHO_TOKENIZER_TARGET: Final = "/tiktoken"


def honcho_service_fragments(
    *,
    images: Mapping[str, str],
    cluster_dir: str,
    config_file: str,
    api_env_file: str,
    db_env_file: str,
    pids_limit: int,
) -> dict[str, dict[str, Any]]:
    """Compose blocks for the three honcho services.

    Paths are relative to ``honcho/`` in the project dir. Binds use long
    syntax with ``create_host_path: false``: a missing source (share not
    mounted, cluster dir gone) makes the container fail to start instead
    of Docker creating an empty directory that Postgres would initialise
    as a brand-new database. The api only serves (no migrations at
    container start); agx runs migrations in its journaled jobs.
    """
    app = validate_honcho_pin("app", images["app"])
    db = validate_honcho_pin("db", images["db"])
    config_bind = {
        "type": "bind",
        "source": f"./honcho/{config_file}",
        "target": "/app/config.toml",
        "read_only": True,
        "bind": {"create_host_path": False},
    }
    # tiktoken's encodings come from a persisted cache, never downloaded at boot:
    # without it the api needs internet access to start (live VM, 2026-12-05).
    tokenizer_bind = {
        "type": "bind",
        "source": f"./honcho/{HONCHO_TOKENIZER_DIR}",
        "target": HONCHO_TOKENIZER_TARGET,
        "read_only": True,
        "bind": {"create_host_path": False},
    }
    app_env = {"PYTHON_DOTENV_DISABLED": "1", "TIKTOKEN_CACHE_DIR": HONCHO_TOKENIZER_TARGET}
    return {
        "honcho-db": {
            "image": db,
            "restart": "unless-stopped",
            "env_file": [f"./honcho/{db_env_file}"],
            "volumes": [
                {
                    "type": "bind",
                    "source": f"./honcho/postgres/{cluster_dir}",
                    "target": "/var/lib/postgresql/data",
                    "bind": {"create_host_path": False},
                }
            ],
            "networks": [HONCHO_NETWORK],
            "healthcheck": {
                # TCP: on first start the image runs a socket-only temporary
                # server for initialisation that would already look ready
                "test": [
                    "CMD",
                    "pg_isready",
                    "-h",
                    "127.0.0.1",
                    "-U",
                    HONCHO_DB_USER,
                    "-d",
                    HONCHO_DB_NAME,
                ],
                "interval": "5s",
                "timeout": "5s",
                "retries": 12,
            },
            "mem_limit": "1g",
            "pids_limit": min(pids_limit, 1024),
        },
        "honcho-api": {
            "image": app,
            "restart": "unless-stopped",
            "entrypoint": [
                "/app/.venv/bin/fastapi",
                "run",
                "--host",
                "0.0.0.0",
                "--workers",
                "1",
                "src/main.py",
            ],
            "env_file": [f"./honcho/{api_env_file}"],
            "environment": dict(app_env),
            "volumes": [dict(config_bind), dict(tokenizer_bind)],
            "networks": ["default", HONCHO_NETWORK],
            "depends_on": {"honcho-db": {"condition": "service_healthy"}},
            "healthcheck": {
                "test": [
                    "CMD",
                    "/app/.venv/bin/python",
                    "-c",
                    "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8000/health',timeout=4)",
                ],
                "interval": "10s",
                "timeout": "5s",
                "retries": 6,
            },
            "mem_limit": "1g",
            "pids_limit": pids_limit,
        },
        "honcho-deriver": {
            "image": app,
            "restart": "unless-stopped",
            "entrypoint": ["/app/.venv/bin/python", "-m", "src.deriver"],
            "env_file": [f"./honcho/{api_env_file}"],
            "environment": dict(app_env),
            "volumes": [dict(config_bind), dict(tokenizer_bind)],
            "networks": ["default", HONCHO_NETWORK],
            "depends_on": {"honcho-db": {"condition": "service_healthy"}},
            "mem_limit": "1g",
            "pids_limit": pids_limit,
        },
    }


def set_honcho_blocks(doc: Any, fragments: Mapping[str, Mapping[str, Any]]) -> None:
    """Write the honcho services + internal network into ``doc`` in place.
    Touches only agx's own keys; refuses a foreign network of the same name."""
    services = doc.setdefault("services", {})
    for name, frag in fragments.items():
        if name not in HONCHO_SERVICES:
            raise UserError(f"not a honcho service: {name!r}")
        services[name] = dict(frag)
    networks = doc.get("networks")
    if networks is None:
        doc["networks"] = {HONCHO_NETWORK: {"internal": True}}
        return
    existing = networks.get(HONCHO_NETWORK)
    if existing is not None and dict(existing) != {"internal": True}:
        raise UserError(
            f"docker-compose.yml already defines a network {HONCHO_NETWORK!r} that agx did not "
            "write; rename or remove it first"
        )
    networks[HONCHO_NETWORK] = {"internal": True}


def remove_honcho_blocks(doc: Any) -> None:
    """Remove the honcho services, and the internal network if nothing else
    in ``doc`` references it."""
    services = doc.get("services") or {}
    for name in HONCHO_SERVICES:
        services.pop(name, None)
    networks = doc.get("networks")
    if networks is None or HONCHO_NETWORK not in networks:
        return
    if HONCHO_NETWORK in dump_compose({"services": services}):
        return
    del networks[HONCHO_NETWORK]
    if not networks:
        del doc["networks"]


def _service_refs(block: Any) -> tuple[set[str], set[str]]:
    """(services, networks) a compose service block names: depends_on,
    links, network_mode/ipc/pid ``service:<x>``, volumes_from, extends and
    networks. Exact names, never substrings."""
    services: set[str] = set()
    networks: set[str] = set()
    if not isinstance(block, Mapping):
        return services, networks
    dep = block.get("depends_on")
    if isinstance(dep, Mapping):
        services.update(str(k) for k in dep)
    elif isinstance(dep, list):
        services.update(str(x) for x in dep)
    for link in block.get("links") or []:
        services.add(str(link).split(":", 1)[0])
    for key in ("network_mode", "ipc", "pid"):
        val = str(block.get(key) or "")
        if val.startswith("service:"):
            services.add(val.removeprefix("service:"))
    for vf in block.get("volumes_from") or []:
        name = str(vf).split(":", 1)[0]
        if not name.startswith("container"):
            services.add(name)
    ext = block.get("extends")
    if isinstance(ext, Mapping) and ext.get("service"):
        services.add(str(ext["service"]))
    elif isinstance(ext, str):
        services.add(ext)
    nets = block.get("networks")
    if isinstance(nets, Mapping):
        networks.update(str(k) for k in nets)
    elif isinstance(nets, list):
        networks.update(str(x) for x in nets)
    return services, networks


def honcho_override_conflicts(override_doc: Any) -> list[str]:
    """Places where ``docker-compose.override.yml`` reaches into the honcho
    stack: a block for a honcho service, a reference to the internal
    network, or a dependency on a honcho service. Rule 10 keeps the override
    sacred, so agx refuses instead of editing it."""
    found: list[str] = []
    services = (override_doc or {}).get("services") or {}
    for name, block in services.items():
        if name in HONCHO_SERVICES:
            found.append(f"services.{name}")
            continue
        refs, nets = _service_refs(block)
        if HONCHO_NETWORK in nets:
            found.append(f"services.{name}: joins network {HONCHO_NETWORK}")
        for svc in sorted(refs & set(HONCHO_SERVICES)):
            found.append(f"services.{name}: references {svc}")
    networks = (override_doc or {}).get("networks") or {}
    if HONCHO_NETWORK in networks:
        found.append(f"networks.{HONCHO_NETWORK}")
    return found


# ---------- agx web (HTTPS proxy for agent web UIs) ----------

WEB_PROXY_SERVICE: Final = "agx-web-proxy"
# Internal network between the proxy and exposed agents: ``internal: true``
# so it has no gateway — joining it doesn't move an agent's default route
# (a normal second network did, live 2026-12-14) and nobody uses it for
# egress. The proxy publishes its port through the small non-internal edge
# network (port publishing needs one).
WEB_NETWORK: Final = "agx-web"
WEB_EDGE_NETWORK: Final = "agx-web-edge"
WEB_PROXY_PORT: Final = 8443  # inside the proxy container


def validate_web_pin(role: str, ref: str) -> str:
    """``ref`` must be a digest pin of the image the role requires
    (``caddy`` = the proxy, ``lego`` = the ACME client). Returns the ref."""
    want = {"caddy": CADDY_IMAGE_BASE, "lego": LEGO_IMAGE_BASE}.get(role)
    if want is None:
        raise UserError(f"unknown web image role {role!r}")
    m = _SHA256_REF.match(ref)
    if not m or m.group("repo") != want:
        raise UserError(f"web {role} image must be {want}@sha256:<digest>, got {ref!r}")
    validate_image_ref(ref)
    return ref


def web_proxy_fragment(*, image: str, tls_port: int, proxy_ip: str) -> dict[str, Any]:
    """Compose block for the proxy. Paths are relative to the project dir.

    Hardened: no capabilities, no privilege gain, read-only root with tmpfs
    for Caddy's own data. It runs as root inside the user namespace (root
    there is the unprivileged rootless-Docker user; needed to read the 0600
    key on the share). The admin API stays on localhost of its own network
    namespace (reload via ``docker exec``), unreachable from other containers.
    Config and certificates are mounted as DIRECTORIES: a single-file bind
    keeps the old inode after an atomic rename."""
    validate_web_pin("caddy", image)
    return {
        "image": image,
        "container_name": WEB_PROXY_SERVICE,
        "restart": "unless-stopped",
        "command": ["caddy", "run", "--config", "/etc/caddy/Caddyfile", "--adapter", "caddyfile"],
        "ports": [f"127.0.0.1:{tls_port}:{WEB_PROXY_PORT}"],
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges:true"],
        "read_only": True,
        "tmpfs": ["/data", "/config", "/tmp"],
        "volumes": ["./.web/caddy:/etc/caddy:ro", "./.web/certs:/certs:ro"],
        "networks": {WEB_EDGE_NETWORK: {}, WEB_NETWORK: {"ipv4_address": proxy_ip}},
        "mem_limit": "256m",
        "pids_limit": 256,
    }


def web_networks(*, subnet: str, ip_range: str) -> dict[str, Any]:
    return {
        WEB_NETWORK: {
            "internal": True,
            "ipam": {"config": [{"subnet": subnet, "ip_range": ip_range}]},
        },
        WEB_EDGE_NETWORK: {},
    }


def set_web_blocks(doc: Any, proxy: Mapping[str, Any], networks: Mapping[str, Any]) -> None:
    """Write the proxy service + its two networks into ``doc``. Refuses a
    foreign block under agx's names (Honcho pattern)."""
    services = doc.setdefault("services", {})
    existing = services.get(WEB_PROXY_SERVICE)
    if existing is not None and str(existing.get("container_name", "")) != WEB_PROXY_SERVICE:
        raise UserError(
            f"compose already has a service {WEB_PROXY_SERVICE!r} that agx didn't write"
        )
    services[WEB_PROXY_SERVICE] = dict(proxy)
    nets = doc.get("networks")
    if nets is None:
        doc["networks"] = {}
        nets = doc["networks"]
    for name, body in networks.items():
        current = nets.get(name)
        if current is not None and dict(current) != dict(body) and name == WEB_EDGE_NETWORK:
            raise UserError(f"compose already has a network {name!r} that agx didn't write")
        nets[name] = dict(body)


def remove_web_blocks(doc: Any) -> None:
    services = doc.get("services") or {}
    services.pop(WEB_PROXY_SERVICE, None)
    nets = doc.get("networks")
    if nets is not None:
        nets.pop(WEB_NETWORK, None)
        nets.pop(WEB_EDGE_NETWORK, None)
        if not nets:
            del doc["networks"]


def web_override_conflicts(override_doc: Any, managed: Mapping[str, list[str]]) -> list[str]:
    """Override entries that reach into the web proxy/networks and that agx
    didn't write. ``managed`` maps service name → the networks list agx wrote
    for it (the expose manifests)."""
    found: list[str] = []
    services = (override_doc or {}).get("services") or {}
    for name, block in services.items():
        if not isinstance(block, Mapping):
            continue
        if name == WEB_PROXY_SERVICE:
            found.append(f"services.{name}")
            continue
        refs, nets = _service_refs(block)
        if WEB_PROXY_SERVICE in refs:
            found.append(f"services.{name}: references {WEB_PROXY_SERVICE}")
        value = block.get("networks")
        ours = managed.get(name)
        # agx's entry is exactly the plain list it wrote; a mapping is the user's
        exact = isinstance(value, list) and ours is not None and [str(v) for v in value] == ours
        if (WEB_NETWORK in nets or WEB_EDGE_NETWORK in nets) and not exact:
            found.append(f"services.{name}: joins the web networks")
    networks = (override_doc or {}).get("networks") or {}
    for net in (WEB_NETWORK, WEB_EDGE_NETWORK):
        if net in networks:
            found.append(f"networks.{net}")
    return found


def is_firecrawl_service(svc_name: str) -> bool:
    return svc_name.startswith(FIRECRAWL_SERVICE_PREFIX)


def validate_image_ref(image_ref: str) -> str:
    """Return the ``<registry>/<repo>`` base, raising ``UserError`` if
    it isn't on the allowlist. Handles three ref shapes:

    - bare ``repo``
    - tag-pinned ``repo:tag``
    - digest-pinned ``repo@sha256:...`` (used by firecrawl self-pinning)

    Strips the ``@sha256:...`` part first, then the ``:tag`` part — so
    ``ghcr.io/firecrawl/firecrawl@sha256:abc`` resolves to the right
    base without the digest's leading-colon confusing the tag split.
    """
    repo_and_tag = image_ref.split("@", 1)[0]
    repo, _, _tag = repo_and_tag.partition(":")
    if repo not in ALLOWED_IMAGE_BASES:
        raise UserError(
            f"image base {repo!r} not on the allowlist; permitted: {sorted(ALLOWED_IMAGE_BASES)}"
        )
    return repo


# ---------- service add / remove ----------


def add_service(doc: Any, service_name: str, fragment: Mapping[str, Any]) -> None:
    services = doc.setdefault("services", {})
    if service_name in services:
        raise UserError(f"service {service_name!r} already exists in compose")
    services[service_name] = dict(fragment)


def remove_service(doc: Any, service_name: str) -> None:
    services = doc.get("services") or {}
    if service_name not in services:
        raise UserError(f"service {service_name!r} not in compose")
    del services[service_name]


def rename_service(doc: Any, old_name: str, new_name: str) -> None:
    services = doc.get("services") or {}
    if old_name not in services:
        raise UserError(f"service {old_name!r} not in compose")
    if new_name in services:
        raise UserError(f"service {new_name!r} already exists")
    services[new_name] = services.pop(old_name)


# ---------- port allocator ----------


def used_ports(cfg: AgentsConfig) -> set[int]:
    """Read the live compose (main file + any docker-compose.override.yml)
    and return all published host ports."""
    result = mp.exec_in_vm(
        cfg.vm.name,
        "docker",
        "compose",
        "--project-directory",
        str(cfg.paths.vm_agents_root),
        "-f",
        f"{cfg.paths.vm_agents_root}/docker-compose.yml",
        *override_file_args(cfg),
        "--env-file",
        f"{cfg.paths.vm_agents_root}/.env",
        "config",
        "--format",
        "json",
        check=False,
    )
    data: Any = None
    if result.returncode == 0:
        try:
            data = json.loads(result.stdout)
        except json.JSONDecodeError:
            data = None
    if data is None:
        # Don't fail open: "couldn't determine" must not read as "no
        # ports in use" — the port allocator would hand a fresh agent an
        # already-published port. Fall back to parsing the compose docs
        # directly (less precise — no ${VAR} interpolation — but the
        # toolkit always writes literal host ports).
        ui.warn(
            "could not read published ports via `docker compose config` "
            f"(rc={result.returncode}); falling back to parsing the compose files directly"
        )
        return _used_ports_from_docs(cfg)
    ports: set[int] = set()
    for service in (data.get("services") or {}).values():
        for entry in service.get("ports", []) or []:
            published = entry.get("published") if isinstance(entry, dict) else None
            if published is None:
                continue
            with contextlib.suppress(TypeError, ValueError):
                ports.add(int(published))
    return ports


def _used_ports_from_docs(cfg: AgentsConfig) -> set[int]:
    """Fallback for :func:`used_ports`: parse the main compose + override
    docs directly. Handles both the short string form the toolkit writes
    (``127.0.0.1:8642:8642`` — host port is the second-to-last field)
    and the long dict form (``{target: ..., published: ...}``).
    """
    ports: set[int] = set()
    for doc in (read_compose_doc(cfg), read_override_doc(cfg)):
        for service in (doc.get("services") or {}).values():
            for entry in service.get("ports", []) or []:
                published: Any = None
                if isinstance(entry, str):
                    parts = entry.split(":")
                    if len(parts) >= 2:
                        published = parts[-2]
                elif isinstance(entry, dict):
                    published = entry.get("published")
                if published is None:
                    continue
                with contextlib.suppress(TypeError, ValueError):
                    ports.add(int(published))
    return ports


def next_free_port(cfg: AgentsConfig, *, base: int, used: set[int] | None = None) -> int:
    """First port at or above ``base`` that isn't in ``used`` (or in the
    live compose if ``used`` is omitted)."""
    if used is None:
        used = used_ports(cfg)
    p = base
    while p in used:
        p += 1
        if p > 65535:
            raise RuntimeFailure(f"no free port >= {base}")
    return p
