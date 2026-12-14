"""Agent CRUD: create, list, remove, rename.

Every multi-phase op writes a journal and re-running the command resumes
from the last completed phase. Each phase is independently idempotent
(checks whether its work is already done before redoing it), so the
journal records progress without making the implementation rely on
exactly-once execution.

Service-name conventions:
- Hermes agents become compose service ``hermes-<name>``.
- OpenClaw agents become compose service ``openclaw-<name>``.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path

from agx_cli import compose, compose_runner, mp, permissions, ui
from agx_cli import config as cfg_mod
from agx_cli.compose import HERMES_IMAGE_BASE, OPENCLAW_IMAGE_BASE
from agx_cli.config import AgentsConfig
from agx_cli.errors import HealthCheckFailure, RuntimeFailure, UserError
from agx_cli.journal import Journal

AGENT_TYPES = ("hermes", "openclaw")
_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,49}")

# Top-level dirs under the data dir that belong to project-scoped
# features, not to an agent. An agent with one of these names would
# share its directory with that feature — and `agx remove` deletes
# the agent dir as root inside the VM, so `create --reuse-data firecrawl`
# followed by `remove` would take the postgres data with it. ``honcho``
# holds the Honcho stack's database, secrets and generated config.
RESERVED_NAMES = frozenset({"backups", "firecrawl", "honcho", "models"})


# ---------- helpers ----------


def validate_name(name: str) -> None:
    # fullmatch, not match + ``$``: ``$`` also matches before a trailing
    # newline, and names are interpolated into VM-side paths.
    if not _NAME_RE.fullmatch(name):
        raise UserError(
            f"invalid agent name {name!r}; use lowercase letters, digits, _ or - "
            "(start with a letter or digit, 1-50 chars)"
        )


def refuse_reserved_name(name: str) -> None:
    if name in RESERVED_NAMES:
        raise UserError(
            f"agent name {name!r} is reserved — <data-dir>/{name}/ belongs to a "
            "project-scoped toolkit feature. Pick a different name."
        )


def service_name(name: str, agent_type: str) -> str:
    if agent_type == "hermes":
        return f"hermes-{name}"
    if agent_type == "openclaw":
        return f"openclaw-{name}"
    raise UserError(f"unknown agent type {agent_type!r}; expected one of {AGENT_TYPES}")


def _agent_type_from_service(service_name_value: str) -> str | None:
    if service_name_value.startswith("hermes-"):
        return "hermes"
    if service_name_value.startswith("openclaw-"):
        return "openclaw"
    return None


def _name_from_service(service_name_value: str, agent_type: str) -> str:
    return service_name_value[len(agent_type) + 1 :]


def _agent_data_subpaths(agent_type: str) -> list[str]:
    """Per-agent subdirectory names relative to the agent's root dir."""
    if agent_type == "hermes":
        return [".data"]
    if agent_type == "openclaw":
        return [sub for sub, _target in compose.OPENCLAW_STATE_MOUNTS]
    return []


def _agent_data_paths(cfg: AgentsConfig, name: str, agent_type: str) -> list[Path]:
    """Per-agent directories that should exist after `data_dir_created`
    (host-side; valid only in host-mount mode)."""
    root = cfg.paths.host_data_dir / name
    return [root, *(root / sub for sub in _agent_data_subpaths(agent_type))]


def _vm_agent_data_paths(cfg: AgentsConfig, name: str, agent_type: str) -> list[str]:
    """Per-agent directories that should exist after `data_dir_created`
    (VM-side; the canonical layout in ``--data-dir-in-vm`` mode)."""
    root = f"{cfg.paths.vm_agents_root}/{name}"
    return [root, *(f"{root}/{sub}" for sub in _agent_data_subpaths(agent_type))]


def _data_dir_exists(cfg: AgentsConfig, name: str, agent_type: str) -> bool:
    if cfg.paths.data_dir_in_vm:
        result = mp.exec_in_vm(
            cfg.vm.name,
            "test",
            "-d",
            f"{cfg.paths.vm_agents_root}/{name}",
            check=False,
        )
        return result.returncode == 0
    return any(p.exists() for p in _agent_data_paths(cfg, name, agent_type))


def _service_in_compose(cfg: AgentsConfig, service_name_value: str) -> bool:
    doc = compose.read_compose_doc(cfg)
    return service_name_value in (doc.get("services") or {})


def _has_live_container(cfg: AgentsConfig, service_name_value: str) -> bool:
    """Return True if a running container with ``container_name = <service>``
    is currently up. Conservatively returns False on any docker error so
    that ``--reuse-data`` doesn't refuse based on a docker hiccup."""
    result = mp.exec_in_vm(
        cfg.vm.name,
        "docker",
        "ps",
        "--filter",
        f"name=^{service_name_value}$",
        "--format",
        "{{.Names}}",
        check=False,
    )
    if result.returncode != 0:
        return False
    names = {ln.strip() for ln in (result.stdout or "").splitlines() if ln.strip()}
    return service_name_value in names


# ---------- create ----------


CREATE_PHASES = ["data_dir_created", "compose_updated", "service_up", "setup_done"]


def create(
    *,
    name: str,
    agent_type: str,
    port: int | None = None,
    image_tag: str | None = None,
    run_setup: bool = False,
    reuse_data: bool = False,
    pinned: bool = False,
    config_path: Path = cfg_mod.DEFAULT_CONFIG_PATH,
) -> None:
    validate_name(name)
    refuse_reserved_name(name)
    if agent_type not in AGENT_TYPES:
        raise UserError(f"unknown agent type {agent_type!r}; expected one of {AGENT_TYPES}")

    cfg = cfg_mod.load(config_path)
    svc = service_name(name, agent_type)

    # Decide tag before the lock: a network lookup has no business
    # holding it.
    tag, resolved_latest = _resolve_create_tag(cfg, agent_type, image_tag, pinned=pinned)

    required = ["data_dir_created", "compose_updated", "service_up"]
    if run_setup:
        required.append("setup_done")

    with compose.acquire_lock(cfg.paths.host_data_dir):
        # Everything that observes or mutates compose / data-dir state must
        # be inside the lock, including port allocation (which scans the
        # live compose) and the --reuse-data live-container check.
        if port is None:
            base = (
                cfg.defaults.hermes_base_port
                if agent_type == "hermes"
                else cfg.defaults.openclaw_base_port
            )
            port = compose.next_free_port(cfg, base=base)

        # A resumable journal is an explicit "this is a continuation, not a
        # fresh attempt" signal, so it bypasses the data-dir-exists refusal
        # below — that guard exists to protect orphaned dirs without a
        # journal, not to block the resume path the journal was built for.
        # The live-container guard still applies in both cases.
        resumable = Journal.find_resumable(cfg.paths.host_data_dir, "create", name)

        # An interrupted `agx remove` still owns this name: its journal
        # resumes at ``data_dir_deleted`` without re-running the stop
        # phase, so attaching new or reused data now would hand a live
        # agent's dir to a pending root-powered delete.
        if Journal.find_resumable(cfg.paths.host_data_dir, "remove", name) is not None:
            raise UserError(
                f"a previous `agx remove {name}` did not finish. Re-run it to "
                "completion (add --keep-data if the data should survive) before "
                "creating an agent with this name."
            )

        if reuse_data:
            _refuse_pending_memory(cfg, name, "re-create")
        if _data_dir_exists(cfg, name, agent_type):
            if resumable is None and not reuse_data:
                if _service_in_compose(cfg, svc):
                    raise UserError(
                        f"agent {name!r} already exists. "
                        f"To re-create, run `agx remove {name}` first."
                    )
                raise UserError(
                    f"data directory for {name!r} already exists at "
                    f"{cfg.paths.host_data_dir / name}. Pass --reuse-data to attach to it, "
                    f"or pick a different name."
                )
            # Both --reuse-data and resume paths must refuse if a live
            # container is currently mapping the dir.
            if _has_live_container(cfg, svc):
                raise UserError(
                    f"refusing to {'resume' if resumable else 'attach'}: "
                    f"container {svc!r} is currently running and maps the data dir. "
                    f"Stop it first with `agx stop {name}`."
                )

        journal = resumable or Journal.begin(cfg.paths.host_data_dir, "create", name, CREATE_PHASES)

        for phase in required:
            if journal.is_phase_done(phase):
                continue
            if phase == "data_dir_created":
                _create_data_dirs(cfg, name, agent_type)
            elif phase == "compose_updated":
                if agent_type == "hermes":
                    # Materialize the cont-init.d perms hook BEFORE writing the
                    # fragment that bind-mounts it, so the source always exists
                    # before any `compose up` — otherwise an interrupted/raced
                    # start lets Docker auto-create a directory at the mount
                    # path. The hook then re-applies the install-path chown on
                    # EVERY boot, not just toolkit-driven recreates.
                    compose.ensure_cont_init_script(cfg)
                _add_service_to_compose(cfg, name, agent_type, svc, port, tag)
            elif phase == "service_up":
                if agent_type == "openclaw":
                    prepare_openclaw_state(cfg, name, svc)
                if agent_type == "hermes" and reuse_data:
                    # reused files: no Honcho key agx's record doesn't give it
                    from agx_cli.memory import honcho as memory_honcho

                    memory_honcho.defuse_before_start(cfg, name)
                ui.progress(f"starting container {svc}...")
                compose_runner.up(cfg, svc)
                if agent_type == "hermes":
                    # Auto-chown the image-baked paths Hermes' setup
                    # wizard writes into (/opt/hermes/scripts/ for
                    # bridge npm-installs) so first-run `hermes setup` doesn't hit
                    # EACCES on its install branches. Lost on every
                    # container recreate — re-applied by fix-perms
                    # and reseat. See fixperms_cmd.HERMES_WRITABLE_PATHS.
                    from agx_cli import fixperms_cmd

                    try:
                        huid = fixperms_cmd.container_hermes_uid(cfg, svc)
                    except RuntimeFailure:
                        huid = 1000  # best-effort; entrypoint usually maps to 1000
                    fixperms_cmd.chown_hermes_install_paths(cfg, svc, huid)
                    if reuse_data:
                        # reused files may carry Honcho settings agx's record disagrees with
                        from agx_cli.memory import honcho as memory_honcho

                        memory_honcho.reconcile_best_effort(cfg, name)
                    apply_hermes_config_defaults(cfg, name, svc)
            elif phase == "setup_done":
                _run_agent_setup(cfg, svc, agent_type)
            journal.advance(phase)

        journal.complete()
        # Success path only: the new agent demonstrably runs this tag.
        cfg_mod.persist_default_image_tag(cfg, agent_type, resolved_latest, config_path)

    ui.emit(
        {
            "name": name,
            "type": agent_type,
            "service": svc,
            "port": port,
            "image_tag": tag,
            "data_dir": str(cfg.paths.host_data_dir / name),
        },
        human=(
            f"created {agent_type} agent {name!r}\n"
            f"  service: {svc}\n"
            f"  port: 127.0.0.1:{port}\n"
            f"  image: {_image_base(agent_type)}:{tag}\n"
            f"  data: {cfg.paths.host_data_dir / name}\n"
            + ("  setup wizard ran" if run_setup else f"  run `agx setup {name}` when ready")
        ),
    )


def _resolve_create_tag(
    cfg: AgentsConfig, agent_type: str, image_tag: str | None, *, pinned: bool
) -> tuple[str, str | None]:
    """Image tag for a new agent, plus the resolved upstream-latest tag
    (``None`` unless it came from GitHub) for the default-tag refresh.

    Precedence: explicit ``--image-tag`` > upstream latest release >
    ``defaults.<type>_image_tag``. ``pinned`` skips the lookup and uses
    the config default (offline / reproducible creates). An unreachable
    GitHub degrades to the default with a warning — unlike ``upgrade
    --latest``, where silently staying put would defeat the request, a
    create on the known-good baseline is still what the user asked for.
    Every tag is normalized to the upstream IMAGE-tag form.
    """
    from agx_cli import outdated_cmd

    if image_tag:
        return outdated_cmd.normalize_image_tag(agent_type, image_tag), None
    default_raw = (
        cfg.defaults.hermes_image_tag if agent_type == "hermes" else cfg.defaults.openclaw_image_tag
    )
    default = outdated_cmd.normalize_image_tag(agent_type, default_raw) if default_raw else ""
    if not pinned:
        ui.progress(f"resolving latest upstream {agent_type} release...")
        latest = outdated_cmd.fetch_latest_tag(agent_type)
        if latest and outdated_cmd.image_tag_published(agent_type, latest) is False:
            # Released on GitHub but no image under that tag (yet, or
            # upstream only publishes floating tags for it).
            if not default:
                raise UserError(
                    f"latest {agent_type} release {latest!r} has no image tag "
                    f"{_image_base(agent_type)}:{latest} and no pinned default is "
                    "configured; pass --image-tag"
                )
            ui.warn(
                f"latest {agent_type} release {latest!r} has no published image "
                f"{_image_base(agent_type)}:{latest}; using the pinned default {default!r}"
            )
            return default, None
        if latest:
            return latest, latest
        if default:
            ui.warn(
                f"could not reach GitHub to resolve the latest {agent_type} release; "
                f"using the pinned default {default!r}"
            )
    if not default:
        raise UserError(
            f"no pinned {agent_type} image tag in config and the latest release could not "
            "be resolved; pass --image-tag or re-run `agx vm init`"
        )
    return default, None


def apply_hermes_config_defaults(cfg: AgentsConfig, name: str, svc: str) -> None:
    """agx's defaults inside a Hermes agent, applied after create and
    reseat: ``web.keyless_fallback: false`` in every profile's config.yaml
    (no anonymous public web search, see
    ``hermes_config.turn_off_keyless_web``), and the Firecrawl SDK when the
    agent is wired to agx's Firecrawl (``hermes_deps``). Waits for the
    gateway first, so Hermes' init scripts have written config.yaml and are
    done with it. Best-effort: a failure warns (doctor's ``web_keyless`` /
    ``firecrawl_sdk`` checks keep pointing at it) and never fails create or
    reseat.
    """
    from agx_cli import hermes_config, ops

    try:
        ops.wait_for_hermes_gateway(cfg, svc, name)
        changed = hermes_config.apply_web_defaults(cfg, name)
    except (HealthCheckFailure, UserError, RuntimeFailure) as e:
        ui.warn(
            f"could not turn off anonymous web search in {name!r}'s config.yaml ({e}); "
            f"`agx reseat {name}` retries"
        )
        return
    if changed:
        ui.progress(
            f"turned off Hermes' anonymous web-search fallback (web.keyless_fallback: false) "
            f"in {name!r}: {', '.join(changed)}"
        )
    # Unattended installs are off, so the Firecrawl SDK an agent wired to
    # agx's Firecrawl needs is installed explicitly (hermes_deps).
    from agx_cli import hermes_deps

    try:
        hermes_deps.ensure_firecrawl_sdk(cfg, name, svc)
    except (HealthCheckFailure, UserError, RuntimeFailure) as e:
        ui.warn(
            f"could not install Hermes' Firecrawl SDK into {name!r} ({e}); its web search "
            f"fails until it is: `{hermes_deps.install_command(name)}`, then `agx restart {name}`"
        )


def prepare_openclaw_state(cfg: AgentsConfig, name: str, svc: str) -> None:
    """Create OpenClaw's state dirs and hand them to the image's ``node``
    user (uid 1000) before the container starts.

    The image runs as non-root ``node``, which cannot write to dirs the
    toolkit creates: those belong to the host user, i.e. container ROOT
    under rootless Docker, while ``node`` maps to a subuid — so OpenClaw
    could persist nothing ("Permission denied" on its own state dir,
    reproduced with ``openclaw/openclaw:2026.10.1``). Upstream's fix is ``chown -R 1000:1000`` on the
    bind sources; here the chown must happen inside the userns (the host
    user can't chown to a subuid), so it runs as root in a one-off
    container of the service, with the service's own mounts. Idempotent —
    safe on every create/reseat. Missing dirs would otherwise be
    auto-created by Docker, root-owned, with the same result.
    """
    _create_data_dirs(cfg, name, "openclaw")
    targets = [target for _sub, target in compose.OPENCLAW_STATE_MOUNTS]
    uid = compose.OPENCLAW_RUNTIME_UID
    ui.progress(f"handing {svc}'s state dirs to the container's node user (uid {uid})...")
    result = compose_runner.run_as_root(cfg, svc, "chown", "-R", f"{uid}:{uid}", *targets)
    if result.returncode != 0:
        raise RuntimeFailure(
            f"could not chown {svc}'s state dirs to uid {uid}: "
            f"{(result.stderr or '').strip() or 'unknown error'}"
        )


def _create_data_dirs(cfg: AgentsConfig, name: str, agent_type: str) -> None:
    if cfg.paths.data_dir_in_vm:
        mp.exec_in_vm(
            cfg.vm.name,
            "mkdir",
            "-p",
            *_vm_agent_data_paths(cfg, name, agent_type),
        )
        # Touch per-agent .env so the compose fragment's env_file: clause
        # validates even before the user has set any secrets.
        mp.exec_in_vm(
            cfg.vm.name,
            "touch",
            f"{cfg.paths.vm_agents_root}/{name}/.env",
        )
        return
    for p in _agent_data_paths(cfg, name, agent_type):
        p.mkdir(parents=True, exist_ok=True)
    env_path = cfg.paths.host_data_dir / name / ".env"
    if not env_path.exists():
        env_path.write_text("", encoding="utf-8")
    # compose's env_file existence check runs in the VM moments later.
    compose.await_vm_view(cfg, env_path)


def _refuse_if_host_view(cfg: AgentsConfig, name: str, action: str) -> None:
    # Lazy import: access_cmd imports this module.
    from agx_cli import access_cmd

    access_cmd.refuse_if_view_registered(cfg, name, action)


def _delete_data_dir(cfg: AgentsConfig, name: str, *, yes: bool = False) -> None:
    """Delete ``<data-dir>/<name>`` without traversing it as the host user.

    The runtime-owned subtree (``.data`` / ``.openclaw``) belongs to a
    rootless-Docker subuid under mode 700, so a host-side ``rmtree``
    fails — and host ACLs can't be relied on to change that (a
    ``mkdir(0700)`` under a default ACL is born with ``mask::---``).
    VM backends delete as root inside the VM instead: guest root acts as
    root on the share, same as the ``sudo tar`` export/snapshot paths.
    """
    validate_name(name)
    refuse_reserved_name(name)
    if cfg.vm.backend in ("multipass", "libvirt"):
        _delete_data_dir_in_vm(cfg, name)
        return
    _delete_data_dir_on_host(cfg, name, yes=yes)


def _delete_data_dir_in_vm(cfg: AgentsConfig, name: str) -> None:
    vm_root = str(cfg.paths.vm_agents_root)
    vm_target = f"{vm_root}/{name}"
    manual = f"sudo rm -rf {cfg.paths.host_data_dir / name}"
    if cfg.paths.data_dir_in_vm:
        manual = f"`agx vm shell`, then: sudo rm -rf {vm_target}"

    def fail(why: str) -> RuntimeFailure:
        return RuntimeFailure(
            f"could not delete {name!r}'s data dir: {why}. The removal journal stays "
            f"resumable: fix the cause (or delete manually: {manual}) and re-run "
            f"`agx remove {name}` to finish."
        )

    if not cfg.paths.data_dir_in_vm:
        # A detached share would make the VM-side path an empty stub:
        # ``rm -rf`` succeeds, the real host data survives, and the
        # journal would record a delete that never happened.
        mounted = mp.exec_in_vm(cfg.vm.name, "mountpoint", "-q", vm_root, check=False)
        if mounted.returncode != 0:
            raise fail(f"{vm_root} is not mounted in the VM (run `agx vm start`)")

    # ``--one-file-system`` does not stop at same-filesystem bind mounts,
    # so refuse outright if anything is mounted beneath the target.
    mounts = mp.exec_in_vm(cfg.vm.name, "findmnt", "-rno", "TARGET", check=False)
    nested = [
        line
        for line in (mounts.stdout or "").splitlines()
        if line == vm_target or line.startswith(vm_target + "/")
    ]
    if nested:
        raise fail(f"mounts are still active beneath it in the VM ({', '.join(nested)})")

    rm = mp.exec_in_vm(
        cfg.vm.name,
        "sudo",
        "rm",
        "-rf",
        "--one-file-system",
        "--preserve-root=all",
        "--",
        vm_target,
        check=False,
    )
    if rm.returncode != 0:
        raise fail((rm.stderr or "").strip() or f"rm exited {rm.returncode}")
    if not cfg.paths.data_dir_in_vm and (cfg.paths.host_data_dir / name).exists():
        raise fail("the VM-side delete reported success but the directory is still there")


def _delete_data_dir_on_host(cfg: AgentsConfig, name: str, *, yes: bool) -> None:
    """bare_metal: no VM to borrow root from, and the agent's files are
    subuid-owned here too (rootless Docker on the host). ``rootlesskit``
    enters a user namespace whose root owns the subuid range, so it can
    delete them without sudo; confirmed sudo is the fallback.
    """
    target = cfg.paths.host_data_dir / name
    if not target.exists():
        return
    try:
        shutil.rmtree(target)
        return
    except PermissionError:
        pass
    rootlesskit = shutil.which("rootlesskit")
    if rootlesskit:
        subprocess.run(
            [rootlesskit, "rm", "-rf", "--one-file-system", "--", str(target)],
            capture_output=True,
            check=False,
        )
    if target.exists():
        try:
            permissions.run_with_sudo(
                [["rm", "-rf", "--one-file-system", "--", str(target)]], yes=yes
            )
        except (UserError, RuntimeFailure) as exc:
            raise RuntimeFailure(
                f"could not delete {target} ({exc}). The removal journal stays "
                f"resumable: delete the directory manually with "
                f"`sudo rm -rf {target}` and re-run `agx remove {name}` to "
                "finish."
            ) from exc
    if target.exists():
        raise RuntimeFailure(
            f"could not delete {target}. The removal journal stays resumable: "
            f"delete it manually with `sudo rm -rf {target}` and re-run "
            f"`agx remove {name}` to finish."
        )


def _add_service_to_compose(
    cfg: AgentsConfig,
    name: str,
    agent_type: str,
    svc: str,
    port: int,
    tag: str,
) -> None:
    doc = compose.read_compose_doc(cfg)
    if svc in (doc.get("services") or {}):
        return  # already there from a prior partial run
    if agent_type == "hermes":
        _ensure_hermes_image_pulled(cfg, tag)
        fragment = compose.hermes_service_fragment(name=name, cfg=cfg, port=port, image_tag=tag)
    else:
        fragment = compose.openclaw_service_fragment(
            name=name, port=port, image_tag=tag, pids_limit=cfg.defaults.agent_pids_limit
        )
    compose.add_service(doc, svc, fragment)
    compose.write_compose_atomically(cfg, doc)


def _ensure_hermes_image_pulled(cfg: AgentsConfig, tag: str) -> None:
    """Pull the Hermes image up front so `docker compose up` doesn't hit a
    network failure mid-mutation. The image's entrypoint USER/HOME need
    no verification: the fragment pins `HOME` in env and the entrypoint
    remaps the runtime uid via HERMES_UID. We just need the image local
    before compose up.
    """
    image_ref = f"{HERMES_IMAGE_BASE}:{tag}"
    inspect = mp.exec_in_vm(cfg.vm.name, "docker", "image", "inspect", image_ref, check=False)
    if inspect.returncode == 0:
        return
    ui.progress(f"pulling {image_ref} (multi-GB on first create — can take minutes)...")
    pull = mp.exec_in_vm(cfg.vm.name, "docker", "pull", image_ref, check=False)
    if pull.returncode != 0:
        raise UserError(
            f"could not pull {image_ref} (rc={pull.returncode}): "
            f"{pull.stderr.strip() or pull.stdout.strip()}"
        )
    ui.progress(f"pulled {image_ref}")


def _run_agent_setup(cfg: AgentsConfig, svc: str, agent_type: str) -> None:
    """Drop the user into the agent's setup wizard interactively.

    Hermes:   `hermes setup`
    OpenClaw: `openclaw onboard`

    Uses ``exec_in_vm_interactive`` so stdin/stdout/stderr inherit
    from the parent process. The non-interactive ``exec_in_vm`` was
    swallowing the wizard's prompts and reporting success — the user
    saw "setup wizard ran" but never got to answer any questions.
    """
    binary = "hermes" if agent_type == "hermes" else "openclaw"
    sub = "setup" if agent_type == "hermes" else "onboard"
    from agx_cli import mp
    from agx_cli.ops import _compose_exec_in_vm_argv

    rc = mp.exec_in_vm_interactive(
        cfg.vm.name,
        *_compose_exec_in_vm_argv(cfg, svc, binary, sub),
    )
    if rc != 0:
        raise UserError(
            f"{binary} {sub} exited with rc={rc}. Re-run with `agx setup {_name_from_service(svc, agent_type)}`."
        )


def _image_base(agent_type: str) -> str:
    return HERMES_IMAGE_BASE if agent_type == "hermes" else OPENCLAW_IMAGE_BASE


# ---------- list ----------


def list_agents(*, config_path: Path = cfg_mod.DEFAULT_CONFIG_PATH) -> list[dict[str, object]]:
    cfg = cfg_mod.load(config_path)
    doc = compose.read_compose_doc(cfg)
    rows: list[dict[str, object]] = []
    for svc_name, svc in (doc.get("services") or {}).items():
        agent_type = _agent_type_from_service(svc_name)
        if agent_type is None:
            continue
        rows.append(
            {
                "name": _name_from_service(svc_name, agent_type),
                "type": agent_type,
                "service": svc_name,
                "image": svc.get("image", ""),
                "ports": ", ".join(svc.get("ports", []) or []),
            }
        )
    ui.table(rows, ["name", "type", "service", "image", "ports"])
    return rows


# ---------- remove ----------


REMOVE_PHASES = [
    "mounts_torn_down",
    "web_unexposed",
    "container_stopped",
    "compose_updated",
    "memory_released",
    "data_dir_deleted",
]


def removal_confirm_message(cfg: AgentsConfig, name: str, *, delete_data: bool) -> str:
    """Confirmation prompt for removing an agent.

    Shared by :func:`remove` and the CLI layer — ``agx remove
    --export-first`` hoists the prompt above the export so a declined
    removal never leaves a fresh tarball behind.
    """
    msg = f"remove agent {name!r}"
    if delete_data:
        msg += f" and its data dir at {cfg.paths.host_data_dir / name}"
    return msg + "?"


def honcho_memory_choice(
    cfg: AgentsConfig,
    name: str,
    *,
    keep_data: bool,
    purge_memory: bool,
    keep_memory: bool,
    interactive: bool,
) -> str | None:
    """For an agent connected to Honcho: delete (``purge``) or keep (``keep``)
    its workspace on remove. Its own question, never implied by ``--yes``:
    non-interactive callers must pass ``--purge-memory`` or ``--keep-memory``.
    None when the agent isn't connected."""
    from agx_cli.memory import honcho as memory_honcho

    if purge_memory and keep_memory:
        raise UserError("--purge-memory and --keep-memory exclude each other")
    if purge_memory and keep_data:
        raise UserError(
            "--keep-data keeps the agent's Honcho workspace too (create --reuse-data can reconnect "
            "it); --purge-memory would delete it. Pick one."
        )
    if memory_honcho.memory_journals(cfg, name):
        raise UserError(
            f"an `agx memory` change of {name!r} is unfinished; finish it or "
            f"`agx memory disable {name}` first"
        )
    found = memory_honcho.entry_for(memory_honcho.read_registry(cfg), name)
    if found is None:
        return None
    if purge_memory:
        return "purge"
    if keep_memory or keep_data:
        return "keep"
    what = (
        "is connected to Honcho"
        if found[1].get("status") != "detached"
        else ("has a disconnected Honcho workspace")
    )
    if not interactive:
        raise UserError(
            f"{name!r} {what}: pass --purge-memory (delete its Honcho workspace "
            "with its data) or --keep-memory (keep the workspace; "
            "`agx honcho workspaces purge` deletes it later)"
        )
    if ui.confirm(
        f"Also delete {name!r}'s Honcho workspace, i.e. everything Honcho derived from its "
        "conversations? (backups in backups/honcho/ keep it; no = keep the workspace)",
        default=False,
    ):
        return "purge"
    return "keep"


def remove(
    name: str,
    *,
    agent_type: str | None = None,
    yes: bool = False,
    delete_data: bool = True,
    memory_choice: str | None = None,
    purge_memory: bool = False,
    keep_memory: bool = False,
    config_path: Path = cfg_mod.DEFAULT_CONFIG_PATH,
) -> None:
    validate_name(name)
    cfg = cfg_mod.load(config_path)

    agent_type = agent_type or _detect_type_from_compose(cfg, name)
    if agent_type is None:
        # A prior removal may have died AFTER ``compose_updated`` (the
        # compose entry is gone) but BEFORE ``data_dir_deleted``.
        # Refusing with "not found" here would strand the open journal
        # forever; consult it before giving up. The pre-meta fallback
        # type is safe: a missing compose entry proves the
        # container-facing phases already completed, so from here the
        # type only labels the final emit.
        stranded = Journal.find_resumable(cfg.paths.host_data_dir, "remove", name)
        if stranded is None:
            raise UserError(f"agent {name!r} not found in compose")
        agent_type = str(stranded.meta.get("agent_type") or AGENT_TYPES[0])
    svc = service_name(name, agent_type)
    if delete_data:
        _refuse_if_host_view(cfg, name, f"remove {name!r}'s data")
    _refuse_if_user_override(cfg, name, svc, "remove")
    from agx_cli.memory import honcho as memory_honcho

    flag_choice = "purge" if purge_memory else "keep" if keep_memory else None
    stranded_remove = Journal.find_resumable(cfg.paths.host_data_dir, "remove", name)
    if stranded_remove is not None and "delete_data" in stranded_remove.meta:
        # a resumed remove keeps the decisions it started with
        if bool(stranded_remove.meta["delete_data"]) != delete_data:
            raise UserError("resume the interrupted remove with the same --keep-data choice")
        pinned = stranded_remove.meta.get("memory_choice")
        for given in (memory_choice, flag_choice):
            if given is not None and pinned is not None and given != pinned:
                raise UserError(f"the interrupted remove was started with --{pinned}-memory")
        memory_choice = pinned
    elif memory_choice is None:
        memory_choice = honcho_memory_choice(
            cfg,
            name,
            keep_data=not delete_data,
            purge_memory=purge_memory,
            keep_memory=keep_memory,
            interactive=not yes and not ui.is_json(),
        )
    if memory_choice not in (None, "purge", "keep"):
        raise UserError(f"unknown memory choice {memory_choice!r}")
    approved = memory_honcho.entry_for(memory_honcho.read_registry(cfg), name)
    memory_ws = approved[0] if approved and memory_choice else None
    if memory_choice == "purge" and memory_ws is not None:
        # check before anything is torn down (the delete itself resumes on retry)
        memory_honcho.require_serving(cfg)

    if not yes and not ui.confirm(
        removal_confirm_message(cfg, name, delete_data=delete_data), default=False
    ):
        raise UserError("aborted by user")

    with compose.acquire_lock(cfg.paths.host_data_dir):
        # Again under the lock: `access mount` registers views under this
        # same lock, and one may have appeared while we sat at the prompt.
        if delete_data:
            _refuse_if_host_view(cfg, name, f"remove {name!r}'s data")
        _refuse_if_user_override(cfg, name, svc, "remove")  # re-check under the lock
        if memory_honcho.memory_journals(cfg, name):
            raise UserError(f"an `agx memory` change of {name!r} is unfinished; finish it first")
        journal = Journal.find_resumable(cfg.paths.host_data_dir, "remove", name)
        if journal is None:
            now = memory_honcho.entry_for(memory_honcho.read_registry(cfg), name)
            if (now[0] if now else None) != memory_ws:
                # the answer was given for another workspace (or none)
                raise UserError(f"{name!r}'s Honcho connection changed meanwhile; run remove again")
            journal = Journal.begin(
                cfg.paths.host_data_dir,
                "remove",
                name,
                REMOVE_PHASES,
                meta={
                    "agent_type": agent_type,
                    "memory_choice": memory_choice,
                    "memory_ws": memory_ws,
                    "delete_data": delete_data,
                },
            )

        for phase in _phases_to_run(journal):
            if phase == "mounts_torn_down":
                # Wipe any host-folder mounts the user added via
                # `agx mount add` BEFORE stopping the container — the
                # container holds the bind mounts open, but the VM-side
                # mount needs the agent's compose-override entry gone
                # first to avoid `compose down`'s implicit re-up.
                from agx_cli import mounts_cmd

                mounts_cmd.remove_all_for_agent(cfg, name)
                journal.advance(phase)
            elif phase == "web_unexposed":
                # route + override network entry first: compose rejects an
                # override block for a service that is gone (rule 10)
                from agx_cli import web_cmd

                web_cmd.unexpose_for_remove(cfg, name)
                journal.advance(phase)
            elif phase == "container_stopped":
                if _service_in_compose(cfg, svc):
                    # `compose stop` + `compose rm -fs <svc>` is service-scoped;
                    # `compose down <svc>` is version-dependent and historically
                    # has brought the whole project down regardless of args.
                    compose_runner.stop(cfg, svc)
                    compose_runner.rm(cfg, svc)
                journal.advance(phase)
            elif phase == "compose_updated":
                doc = compose.read_compose_doc(cfg)
                if svc in (doc.get("services") or {}):
                    compose.remove_service(doc, svc)
                    compose.write_compose_atomically(cfg, doc)
                journal.advance(phase)
            elif phase == "memory_released":
                choice = journal.meta.get("memory_choice")
                approved_ws = journal.meta.get("memory_ws")
                memory_honcho.release_on_remove(
                    cfg,
                    name,
                    str(choice) if choice else None,
                    str(approved_ws) if approved_ws else None,
                    keep_data=not delete_data,
                )
                journal.advance(phase)
            elif phase == "data_dir_deleted":
                if delete_data:
                    _delete_data_dir(cfg, name, yes=yes)
                    # The memory record describes stores inside the data
                    # dir; left behind, a later agent of the same name
                    # would be reported as having that backend.
                    _move_memory_state(cfg, name, None)
                journal.advance(phase)

        journal.complete()

    ui.emit(
        {"name": name, "type": agent_type, "status": "removed"},
        human=f"removed agent {name!r}",
    )


def _detect_type_from_compose(cfg: AgentsConfig, name: str) -> str | None:
    doc = compose.read_compose_doc(cfg)
    services = doc.get("services") or {}
    for at in AGENT_TYPES:
        if service_name(name, at) in services:
            return at
    return None


# ---------- rename ----------


# ``dir_renamed`` deliberately precedes ``compose_updated``: the rewritten
# service block points its env_file (and volumes) at ``./<new>/…``, and
# ``write_compose_atomically`` validates via ``docker compose config -q``,
# which errors on a missing env_file. The new dir must therefore exist
# before the compose write — the reverse order can never validate.
RENAME_PHASES = ["dir_renamed", "compose_updated", "container_recreated"]


def rename(
    old_name: str,
    new_name: str,
    *,
    yes: bool = False,
    config_path: Path = cfg_mod.DEFAULT_CONFIG_PATH,
) -> None:
    validate_name(old_name)
    validate_name(new_name)
    # the destination only: a legacy agent with a now-reserved name must
    # stay renamable away
    refuse_reserved_name(new_name)
    cfg = cfg_mod.load(config_path)

    resuming = Journal.find_resumable(cfg.paths.host_data_dir, "rename", old_name)
    if resuming is not None and resuming.meta.get("new_name") not in (None, new_name):
        raise UserError(
            f"an interrupted rename of {old_name!r} to {resuming.meta['new_name']!r} is pending; "
            "finish that one first"
        )
    agent_type = _detect_type_from_compose(cfg, old_name)
    if agent_type is None and resuming is not None and resuming.meta.get("new_name") == new_name:
        # killed after the compose write: the service already has its new name
        agent_type = resuming.meta.get("agent_type") or _detect_type_from_compose(cfg, new_name)
    if agent_type is None:
        raise UserError(f"agent {old_name!r} not in compose")
    _refuse_if_host_view(cfg, old_name, f"rename {old_name!r}")
    if resuming is None and _detect_type_from_compose(cfg, new_name) is not None:
        raise UserError(f"agent {new_name!r} already exists")
    _refuse_rename_with_openviking_sidecar(cfg, old_name)
    _refuse_pending_memory(cfg, old_name, "rename")
    _refuse_rename_with_mounts(cfg, old_name)
    from agx_cli import web_cmd

    web_cmd.refuse_if_exposed(cfg, old_name, "rename")

    if not yes and not ui.confirm(
        f"rename will force-recreate {old_name!r}'s container as {new_name!r} "
        f"(brief downtime while the container is replaced). Proceed?",
        default=False,
    ):
        raise UserError("aborted by user")

    old_svc = service_name(old_name, agent_type)
    new_svc = service_name(new_name, agent_type)
    old_dir = cfg.paths.host_data_dir / old_name
    new_dir = cfg.paths.host_data_dir / new_name

    with compose.acquire_lock(cfg.paths.host_data_dir):
        _refuse_if_host_view(cfg, old_name, f"rename {old_name!r}")  # re-check under the lock
        _refuse_pending_memory(cfg, old_name, "rename")
        journal = Journal.find_resumable(
            cfg.paths.host_data_dir, "rename", old_name
        ) or Journal.begin(
            cfg.paths.host_data_dir,
            "rename",
            old_name,
            RENAME_PHASES,
            meta={"new_name": new_name, "agent_type": agent_type},
        )

        for phase in _phases_to_run(journal):
            if phase == "dir_renamed":
                # This phase must FAIL LOUDLY rather than advance on a
                # botched move: the next phase rewrites env_file to
                # ``./<new>/.env`` and validates via `docker compose
                # config -q`, which errors on a missing env file — and a
                # journaled-but-not-actually-moved dir means every retry
                # skips this phase, leaving the rename unrecoverable
                # without hand-editing the journal. The idempotency
                # contract: already-moved (new exists, old gone) is a
                # resume and counts as success; a missing source with no
                # target — or a stray target alongside the source — is
                # an error.
                if cfg.paths.data_dir_in_vm:
                    vm_old = f"{cfg.paths.vm_agents_root}/{old_name}"
                    vm_new = f"{cfg.paths.vm_agents_root}/{new_name}"
                    result = mp.exec_bash(
                        cfg.vm.name,
                        f"set -eu\n"
                        f"if [ -d {vm_new} ] && [ ! -d {vm_old} ]; then exit 0; fi\n"
                        f"if [ ! -d {vm_old} ]; then "
                        f"echo 'source dir {vm_old} is missing' >&2; exit 1; fi\n"
                        f"if [ -d {vm_new} ]; then "
                        f"echo 'target dir {vm_new} already exists' >&2; exit 1; fi\n"
                        f"mv {vm_old} {vm_new}\n",
                        check=False,
                    )
                    if result.returncode != 0:
                        raise RuntimeFailure(
                            f"could not move VM data dir {vm_old} -> {vm_new} "
                            f"(exit {result.returncode}): "
                            f"{(result.stderr or '').strip() or 'unknown error'}. "
                            f"Nothing was journaled — re-run "
                            f"`agx rename {old_name} {new_name}` to retry."
                        )
                elif new_dir.is_dir() and not old_dir.exists():
                    pass  # already moved by a previous partially-completed run
                elif not old_dir.exists():
                    raise RuntimeFailure(
                        f"data dir {old_dir} is missing and {new_dir} does not "
                        f"exist — cannot rename the agent's data dir"
                    )
                elif new_dir.exists():
                    raise RuntimeFailure(
                        f"target data dir {new_dir} already exists while {old_dir} "
                        f"is still present — move it aside and re-run the rename"
                    )
                else:
                    old_dir.rename(new_dir)
                # The memory record follows the data dir (it names stores
                # inside it); without this, `memory status/disable` under
                # the new name report nothing enabled. Idempotent.
                _move_memory_state(cfg, old_name, new_name)
                from agx_cli.memory import honcho as memory_honcho

                memory_honcho.rename_agent(cfg, old_name, new_name)  # same workspace, new owner
                journal.advance(phase)
            elif phase == "compose_updated":
                # Override block first: the main write below validates
                # the merged view, which rejects an override block for a
                # service the main file no longer has. A crash between
                # the two writes resumes here (both steps idempotent).
                compose.rename_override_service(cfg, old_svc, new_svc)
                doc = compose.read_compose_doc(cfg)
                if old_svc in (doc.get("services") or {}):
                    compose.rename_service(doc, old_svc, new_svc)
                    # Also update container_name and any path references that mention old_name.
                    _rewrite_service_paths(doc["services"][new_svc], old_name, new_name)
                    compose.write_compose_atomically(cfg, doc)
                journal.advance(phase)
            elif phase == "container_recreated":
                # Old container's container_name no longer matches anything in
                # compose; remove it explicitly so it doesn't linger. Then
                # bring up the renamed service.
                old_container = f"{agent_type}-{old_name}"
                mp.exec_in_vm(cfg.vm.name, "docker", "rm", "-f", old_container, check=False)
                compose_runner.up(cfg, new_svc)
                journal.advance(phase)

        journal.complete()

    ui.emit(
        {"old": old_name, "new": new_name, "type": agent_type, "status": "renamed"},
        human=f"renamed {old_name!r} -> {new_name!r}",
    )


def _move_memory_state(cfg: AgentsConfig, name: str, new_name: str | None) -> None:
    """Rename (``new_name``) or delete (``None``) the agent's records in
    ``<data-dir>/.memory-state/``: ``<name>.json`` plus one
    ``<name>@<profile>.json`` per profile. Toolkit metadata, host-owned."""
    state_dir = cfg.paths.host_data_dir / ".memory-state"
    if not state_dir.is_dir():
        return
    for path in [state_dir / f"{name}.json", *state_dir.glob(f"{name}@*.json")]:
        if not path.is_file():
            continue
        if new_name is None:
            path.unlink()
        else:
            path.replace(state_dir / f"{new_name}{path.name[len(name) :]}")


def _refuse_if_user_override(cfg: AgentsConfig, name: str, svc: str, op: str) -> None:
    """Refuse ``op`` while the override file holds the user's own
    settings for ``svc``. Once the service leaves the main compose,
    compose rejects such a block ("neither an image nor a build
    context"), and the toolkit never deletes the user's entries (rule
    #10) — so stop before anything changes. ``agx mount`` entries are
    the toolkit's and are removed by the remove flow itself."""
    from agx_cli import mounts_cmd  # lazy: mounts_cmd imports this module

    leftovers = mounts_cmd.user_override_entries(cfg, name, svc)
    if leftovers:
        raise UserError(
            f"{compose.OVERRIDE_FILENAME} has your own settings for {svc!r} "
            f"({'; '.join(leftovers)}). Compose rejects them once the service is gone, "
            f"and agx never deletes your entries, so nothing was changed. Delete that "
            f"block from {compose.override_path(cfg)} and re-run `agx {op} {name}`."
        )


def _refuse_rename_with_mounts(cfg: AgentsConfig, name: str) -> None:
    """Refuse to rename an agent with ``agx mount`` entries: their VM-side
    mount points and bind sources carry the agent's name, and the VM
    mount would have to be re-attached. Hand-written override settings
    are fine — rename moves that block to the new service name."""
    from agx_cli import mounts_cmd  # lazy: mounts_cmd imports this module

    entries = mounts_cmd.load_manifest(cfg, name)
    if entries:
        paths = ", ".join(e.container_path for e in entries)
        raise UserError(
            f"{name!r} has `agx mount` entries ({paths}), whose VM-side paths include the "
            f"agent's name. Run `agx mount remove {name} --container <path>` for each, "
            f"rename, then add them again under the new name."
        )


def _refuse_pending_memory(cfg: AgentsConfig, name: str, action: str) -> None:
    """An unfinished `agx memory enable/disable` is keyed by the agent's name."""
    from agx_cli.memory import honcho as memory_honcho

    if memory_honcho.memory_journals(cfg, name):
        raise UserError(
            f"an `agx memory` change of {name!r} is unfinished; finish it (run it again) or "
            f"`agx memory disable {name}` before you {action} it"
        )


def _refuse_rename_with_openviking_sidecar(cfg: AgentsConfig, name: str) -> None:
    """Refuse to rename an agent that has an OpenViking memory sidecar.

    The sidecar is a *sibling* compose service (``openviking-<name>``,
    referenced from the agent's ``depends_on``) with its own
    container_name, volume path, and DNS-based endpoint baked into the
    agent's config.yaml. Renaming only the agent would strand all of
    that under the old name — a partially-renamed sidecar is worse
    than a refusal.
    """
    doc = compose.read_compose_doc(cfg)
    has_sidecar_service = f"openviking-{name}" in (doc.get("services") or {})
    if not has_sidecar_service:
        # Lazy import: memory/__init__ imports from this module.
        from agx_cli import memory as memory_mod

        state = memory_mod.read_state(cfg, name)
        if not (state and state.get("plugin") == "openviking"):
            return
    raise UserError(
        f"agent {name!r} has an OpenViking memory sidecar (openviking-{name}) "
        f"that rename cannot migrate. Disable memory first "
        f"(`agx memory disable {name}`), rename, then re-enable."
    )


def _rewrite_service_paths(service: dict[str, object], old_name: str, new_name: str) -> None:
    """Update container_name and every ``./<old>/...``-prefixed string value
    in the service block, in place.

    ``env_file`` matters as much as ``volumes``: both agent fragments carry
    ``env_file: [./<name>/.env]``, and a stale entry breaks EVERY compose
    op for EVERY agent once the old dir is gone ("env file not found").
    Rather than enumerating keys, rewrite any matching string anywhere in
    the block (handles string and list forms of env_file, nested maps,
    and future fragment evolution).
    """
    container_name = service.get("container_name")
    if isinstance(container_name, str):
        service["container_name"] = container_name.replace(old_name, new_name)

    old_prefix = f"./{old_name}/"
    new_prefix = f"./{new_name}/"

    def rewrite(value: str) -> str:
        if value.startswith(old_prefix):
            return new_prefix + value[len(old_prefix) :]
        return value

    def walk(node: object) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if isinstance(value, str):
                    node[key] = rewrite(value)
                else:
                    walk(value)
        elif isinstance(node, list):
            for i, value in enumerate(node):
                if isinstance(value, str):
                    node[i] = rewrite(value)
                else:
                    walk(value)

    walk(service)


# ---------- reseat ----------


def reseat(
    name: str,
    *,
    yes: bool = False,
    config_path: Path = cfg_mod.DEFAULT_CONFIG_PATH,
) -> dict[str, object]:
    """Regenerate the agent's compose service block from the current fragment.

    Use case: the toolkit's service-fragment template evolves (e.g. a new
    env var is added, a volume entry changes), but agents created before
    the change keep their stale service block forever. ``reseat`` rewrites
    just that block to match what ``agx create`` would produce today —
    preserving the published host port(s), the pinned image tag, env_file
    additions (per-agent secrets file), depends_on additions (e.g. an
    OpenViking sidecar), and any volumes the stock fragment doesn't claim,
    so the user doesn't lose those. Works for both agent types.

    For Hermes agents, also materializes the cont-init perms hook and runs
    the ``fix-perms`` chown/chmod dance after the recreate, since a
    fragment that didn't include ``HERMES_UID`` will have left
    ``/opt/data`` owned by uid 10000. OpenClaw skips those Hermes-only
    steps (no cont-init hook, no install-path chown, no HERMES_UID dance).

    Force-recreates the container so the new fragment takes effect on the
    next entrypoint pass.
    """
    from agx_cli import fixperms_cmd

    validate_name(name)
    cfg = cfg_mod.load(config_path)
    agent_type = _detect_type_from_compose(cfg, name)
    if agent_type is None:
        raise UserError(f"agent {name!r} not in compose")
    svc = service_name(name, agent_type)

    if not yes and not ui.confirm(
        f"reseat will regenerate {name!r}'s compose service block from the "
        f"current toolkit template and force-recreate the container. Proceed?",
        default=False,
    ):
        raise UserError("aborted by user")

    with compose.acquire_lock(cfg.paths.host_data_dir):
        doc = compose.read_compose_doc(cfg)
        services = doc.get("services") or {}
        existing = services.get(svc)
        if not isinstance(existing, dict):
            raise UserError(f"service {svc!r} missing from compose")

        # Pull out the values worth preserving from the existing entry.
        port = _extract_host_port(existing)
        tag = _extract_image_tag(existing)

        # Built with the preserved name/port/tag, the fresh fragment
        # doubles as the diff baseline: its entries are exactly what a
        # stock block would carry today, so anything in the existing
        # block beyond it is a user/toolkit addition worth keeping.
        if agent_type == "hermes":
            new_fragment: dict[str, object] = compose.hermes_service_fragment(
                name=name, cfg=cfg, port=port, image_tag=tag
            )
        else:
            new_fragment = compose.openclaw_service_fragment(
                name=name, port=port, image_tag=tag, pids_limit=cfg.defaults.agent_pids_limit
            )

        # Every Hermes fragment used to mount the Docker socket at its VM
        # path; the stock fragment no longer does, so without this the
        # diff would keep it as a "user addition" forever.
        retired = {cfg.vm_runtime.docker_socket_path} if agent_type == "hermes" else set()
        dropped_socket = _carry_user_additions(new_fragment, existing, retired_volumes=retired)

        ui.progress(f"rewriting {svc}'s compose service block from the current template...")
        services[svc] = new_fragment
        compose.write_compose_atomically(cfg, doc)

        # Recreate so the new fragment is actually applied. Hermes additionally
        # gets the chown/chmod dance — adding HERMES_UID to env will fix newly
        # created files, but stale files from the previous container are still
        # at the old uid.
        if agent_type == "hermes":
            # The regenerated fragment now bind-mounts the cont-init.d perms
            # hook; materialize its source before recreating so the mount
            # resolves to a file (not an auto-created dir).
            compose.ensure_cont_init_script(cfg)
        else:
            # The template may mount state dirs the old block didn't
            # (e.g. .config / .local) — create + hand them to `node`.
            prepare_openclaw_state(cfg, name, svc)
        fixperms_cmd.force_recreate(cfg, svc)
        if agent_type == "hermes":
            huid = fixperms_cmd.container_hermes_uid(cfg, svc)
            fixperms_cmd.chown_data_dir(cfg, svc, huid)
            fixperms_cmd.chmod_data_dir_traversable(cfg, svc)
            fixperms_cmd.chown_hermes_install_paths(cfg, svc, huid)
            apply_hermes_config_defaults(cfg, name, svc)

    payload: dict[str, object] = {
        "name": name,
        "type": agent_type,
        "service": svc,
        "image_tag": tag,
        "port": port,
        "status": "reseated",
        "dropped_docker_socket": dropped_socket,
    }
    if dropped_socket:
        ui.info("dropped the unused Docker socket mount older agx versions gave every Hermes agent")
    ui.emit(
        payload,
        human=(
            f"reseated {agent_type} agent {name!r}\n"
            f"  service block regenerated from current fragment\n"
            f"  container force-recreated\n"
            + (
                "  /opt/data ownership re-aligned"
                if agent_type == "hermes"
                else "  state dirs handed to the container's node user"
            )
        ),
    )
    return payload


def _extract_host_port(service: dict[str, object]) -> int:
    """Pull the host-side port out of an existing service's ``ports:`` list.

    Compose port entries look like ``"127.0.0.1:8642:8642"`` — the middle
    field is the host port. Falls back to the agent type's base port if
    we can't parse anything, so reseat doesn't silently drift the port.
    """
    ports = service.get("ports") or []
    if isinstance(ports, list):
        for entry in ports:
            if isinstance(entry, str):
                parts = entry.split(":")
                if len(parts) >= 2:
                    try:
                        return int(parts[-2])
                    except ValueError:
                        continue
    raise UserError(
        "could not extract host port from existing service entry; compose file may be malformed"
    )


def _extract_image_tag(service: dict[str, object]) -> str:
    image = service.get("image")
    if not isinstance(image, str) or ":" not in image:
        raise UserError(f"existing service has no parseable image tag (got {image!r})")
    return image.rsplit(":", 1)[1]


def _carry_user_additions(
    new_fragment: dict[str, object],
    existing: dict[str, object],
    *,
    retired_volumes: set[str] | frozenset[str] = frozenset(),
) -> bool:
    """Re-attach additions the user/toolkit layered onto the stock block:
    extra env_file entries (secrets multi-file setups), depends_on
    additions (sidecars), extra published ports, and hand-added volumes.

    ``new_fragment`` — freshly built from the current template — is the
    diff baseline; existing entries the stock list doesn't claim are
    classified as additions and appended (when in doubt, preserve).
    Ports diff by host port and volumes by container target, so a
    template evolution that reshapes a stock entry (new source path, new
    mount options) supersedes the stale variant instead of producing a
    duplicate binding compose would refuse.

    ``retired_volumes`` are container targets an OLDER stock fragment
    mounted and the current one deliberately doesn't; existing entries
    at those targets are dropped instead of carried. Returns True iff
    one was dropped.
    """
    _merge_list_additions(new_fragment, existing, "env_file")
    _merge_list_additions(new_fragment, existing, "depends_on")
    _merge_list_additions(new_fragment, existing, "ports", entry_identity=_port_identity)
    old_volumes = existing.get("volumes")
    dropped = False
    if retired_volumes and isinstance(old_volumes, list):
        kept = [v for v in old_volumes if _volume_identity(v) not in retired_volumes]
        dropped = len(kept) != len(old_volumes)
        existing = {**existing, "volumes": kept}
    _merge_list_additions(new_fragment, existing, "volumes", entry_identity=_volume_identity)
    return dropped


def _merge_list_additions(
    new_fragment: dict[str, object],
    existing: dict[str, object],
    key: str,
    entry_identity: Callable[[object], object] = lambda entry: entry,
) -> None:
    """Merge ``existing[key]``'s additions into ``new_fragment[key]``.

    Stock entries come first and win for any shared identity; existing
    entries whose identity the stock list doesn't claim are appended in
    their original order. Shapes the classifier can't diff (string-form
    env_file, dict-form depends_on) are preserved wholesale rather than
    dropped.
    """
    old = existing.get(key)
    if old is None:
        return
    stock = new_fragment.get(key)
    if not isinstance(old, list) or not (stock is None or isinstance(stock, list)):
        new_fragment[key] = old
        return
    stock_list: list[object] = list(stock) if isinstance(stock, list) else []
    # A list (not a set) so unhashable long-form entries still compare.
    stock_ids = [entry_identity(entry) for entry in stock_list]
    additions = [entry for entry in old if entry_identity(entry) not in stock_ids]
    if stock_list or additions:
        new_fragment[key] = stock_list + additions


def _port_identity(entry: object) -> object:
    """Identity of a ``ports:`` entry — ``(host port, protocol)``. Two
    published entries collide iff they claim the same host port on the
    same protocol, regardless of bind address (``127.0.0.1:8642:8642``
    vs ``8642:8642``). TCP and UDP can publish the same numeric host
    port simultaneously, so a user's UDP twin of the stock TCP port
    (``127.0.0.1:8642:9000/udp``) is an addition, not a duplicate.
    """
    if isinstance(entry, str):
        spec, _, proto = entry.partition("/")
        parts = spec.split(":")
        if len(parts) >= 2:
            return (parts[-2], proto or "tcp")
    return entry


def _volume_identity(entry: object) -> object:
    """Identity of a ``volumes:`` entry — its container-side target.
    Docker refuses duplicate mount targets, so when a template evolution
    reshapes a stock entry, the fresh form must supersede the stale one
    rather than sit next to it.
    """
    if isinstance(entry, str):
        parts = entry.split(":")
        # "src:target" / "src:target:opts" — or a bare anonymous-volume
        # target with no colon at all.
        return parts[1] if len(parts) >= 2 else parts[0]
    if isinstance(entry, dict):
        target = entry.get("target")
        if target is not None:
            return target
    return entry


# ---------- shared journal walker ----------


def _phases_to_run(journal: Journal) -> Iterator[str]:
    """Yield each phase that has not yet been completed, in declared order."""
    for phase in journal.phases:
        if phase not in journal.completed_phases:
            yield phase
