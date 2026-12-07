"""``agx honcho`` — the project-scoped Honcho memory server.

Three compose services: ``honcho-db`` (pgvector Postgres, data bind-mounted
from ``<data-dir>/honcho/postgres/<cluster>/``), ``honcho-api`` and
``honcho-deriver`` (one Honcho image digest). Nothing talks to Honcho until
an agent is wired to it (``agx memory enable honcho``, phase C).

Design rules (plan + reviews, see AGENTS.md "Honcho"):

- **Supported where tested.** libvirt with the host-mounted data dir only;
  every other backend/mode is refused before anything changes.
- **One lock.** Every mutation holds ``.agents.lock`` for its whole run
  (``_locked`` helpers for callers that already hold it).
- **Journaled.** ``up``, ``backup``, ``restore``, ``upgrade`` and
  ``destroy`` write a phase journal (op ``honcho-*``, name = VM name).
  Every entry point first runs :func:`recover_pending`: an interrupted
  backup is discarded, an interrupted restore is rolled back (the old
  database was never touched), an interrupted upgrade is recorded as
  failed. ``up`` and ``destroy`` resume. Commit points are checked against
  the state file, not the recorded phase.
- **Fail closed.** A corrupt state or secrets file is an error, never
  "not installed". An initialised deployment whose cluster directory is
  missing, empty or a different cluster refuses to start.
- **Secrets** live in ``honcho/secrets.json`` (0600) and reach containers
  only through generated, versioned env files (``api-<hash>.env``,
  ``db-<hash>.env``); the database never sees the LLM key or the JWT
  signing secret. Values are never printed, logged or put into argv.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets as secrets_mod
import shlex
import shutil
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from agx_cli import backup_tags, compose, compose_runner, honcho_render, mp, secretfile, ui
from agx_cli import config as cfg_mod
from agx_cli.config import AgentsConfig
from agx_cli.errors import RuntimeFailure, UserError
from agx_cli.journal import JOURNAL_DIR_NAME, Journal

STATE_FILE: Final = ".honcho-state.json"
STACK_DIR: Final = "honcho"
POSTGRES_DIR: Final = "postgres"
SECRETS_FILE: Final = "secrets.json"
DB_FLOATING_REF: Final = "pgvector/pgvector:pg15"
API_URL_IN_VM: Final = "http://honcho-api:8000"
STATE_VERSION: Final = 1

UP_OP: Final = "honcho-up"
# deriver before api: nothing reaches Honcho before the last check passed
UP_PHASES: Final = ["pins", "secrets", "rendered", "storage", "db", "schema", "deriver", "api"]
_JOURNAL_OPS: Final = (
    "honcho-up",
    "honcho-backup",
    "honcho-restore",
    "honcho-upgrade",
    "honcho-destroy",
)

_CLUSTER_RE: Final = re.compile(r"^c-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}$")
_HEALTH_TIMEOUT_S: Final = 180.0
_HEALTH_INTERVAL_S: Final = 2.0


# ---------------------------------------------------------------- paths


def stack_dir(cfg: AgentsConfig) -> Path:
    return cfg.paths.host_data_dir / STACK_DIR


def postgres_dir(cfg: AgentsConfig) -> Path:
    return stack_dir(cfg) / POSTGRES_DIR


def _state_path(cfg: AgentsConfig) -> Path:
    return cfg.paths.host_data_dir / STATE_FILE


def _secrets_path(cfg: AgentsConfig) -> Path:
    return stack_dir(cfg) / SECRETS_FILE


def _vm_path(cfg: AgentsConfig, host_path: Path) -> str:
    rel = host_path.relative_to(cfg.paths.host_data_dir)
    return f"{cfg.paths.vm_agents_root}/{rel.as_posix()}"


# ---------------------------------------------------------------- state


def read_state(cfg: AgentsConfig) -> dict[str, Any]:
    """The state file, or ``{}`` when Honcho was never installed. A corrupt
    file raises (fail closed)."""
    data = secretfile.read_private_json(_state_path(cfg))
    if data is None:
        return {}
    if data.get("version") != STATE_VERSION:
        raise UserError(f"{_state_path(cfg)} has an unknown format version; refusing to use it")
    return data


def write_state(cfg: AgentsConfig, state: dict[str, Any]) -> None:
    state["version"] = STATE_VERSION
    secretfile.write_private_json(_state_path(cfg), state)


def is_installed(cfg: AgentsConfig) -> bool:
    """True when the state file exists, the compose file carries honcho
    services, database directories exist or a Honcho operation is pending
    (a lost state file, or a restore interrupted after a destroy, is still
    an installation)."""
    if _state_path(cfg).exists() or _cluster_dirs(cfg):
        return True
    journals = cfg.paths.host_data_dir / JOURNAL_DIR_NAME
    if journals.is_dir() and any(journals.glob(f"honcho-*-{cfg.vm.name}-*.json")):
        return True
    try:
        services = compose.read_compose_doc(cfg).get("services") or {}
    except (RuntimeFailure, UserError):
        return False
    return any(s in services for s in compose.HONCHO_SERVICES)


def honcho_journals(cfg: AgentsConfig) -> list[Journal]:
    """Every pending Honcho journal, oldest first. Unlike
    ``Journal.find_resumable`` an unreadable one raises: skipping it would
    hide exactly the interrupted operation recovery must deal with."""
    d = cfg.paths.host_data_dir / JOURNAL_DIR_NAME
    out: list[Journal] = []
    if not d.is_dir():
        return out
    for op in _JOURNAL_OPS:
        for p in sorted(d.glob(f"{op}-{cfg.vm.name}-*.json")):
            try:
                j = Journal.load(p)
            except (ValueError, KeyError, TypeError, OSError) as e:
                raise UserError(
                    f"the journal {p} is unreadable ({type(e).__name__}); agx won't guess what the "
                    "interrupted Honcho operation did. Check `agx honcho status`, then move the "
                    "file away."
                ) from e
            if j.op == op and j.name == cfg.vm.name:
                out.append(j)
    return sorted(out, key=lambda j: j.started_at)


def pending_journal(cfg: AgentsConfig) -> Journal | None:
    js = honcho_journals(cfg)
    return js[0] if js else None


# ---------------------------------------------------------------- secrets


def read_secrets(cfg: AgentsConfig) -> dict[str, Any]:
    data = secretfile.read_private_json(_secrets_path(cfg))
    return data or {}


def write_secrets(cfg: AgentsConfig, data: dict[str, Any]) -> None:
    secretfile.ensure_private_dir(stack_dir(cfg))  # honcho/ is agx's own: 0700
    secretfile.write_private_json(_secrets_path(cfg), data)


def _local_endpoint(url: str) -> bool:
    """An unencrypted endpoint is a local one (host or in-VM Ollama); no key needed."""
    return url.startswith("http://")


def _llm_key_required(cfg: AgentsConfig) -> bool:
    return not _local_endpoint(cfg.honcho.llm_base_url)


def _embedding_key_required(cfg: AgentsConfig) -> bool:
    return cfg.honcho.embedding.separate_key and not _local_endpoint(
        honcho_render.embedding_base_url(cfg.honcho)
    )


def set_key(
    *,
    embedding: bool = False,
    value: str,
    config_path: Path = cfg_mod.DEFAULT_CONFIG_PATH,
) -> dict[str, Any]:
    """Store the LLM (or embedding) API key. ``value`` comes from stdin or a
    no-echo prompt (cli). Running containers are recreated by the next
    ``agx honcho up`` (an env file is read when a container is created)."""
    cfg = cfg_mod.load(config_path)
    _check_supported(cfg)
    name = "embedding_key" if embedding else "llm_key"
    value = value.strip()
    secretfile.check_value(name, value)
    with compose.acquire_lock(cfg.paths.host_data_dir):
        secrets = read_secrets(cfg)
        secrets[name] = value
        write_secrets(cfg, secrets)
    payload = {"stored": name, "applies_on": "agx honcho up"}
    ui.emit(
        payload, human=f"honcho: {name.replace('_', ' ')} stored; run `agx honcho up` to apply it"
    )
    return payload


# ---------------------------------------------------------------- generations


def _gen_name(prefix: str, suffix: str, content: bytes) -> str:
    return f"{prefix}-{hashlib.sha256(content).hexdigest()[:12]}.{suffix}"


def render_generation(cfg: AgentsConfig, secrets: dict[str, Any]) -> dict[str, tuple[str, bytes]]:
    """``{role: (file name, bytes)}`` for config, api env and db env."""
    h = cfg.honcho
    toml = honcho_render.render_config_toml(h).encode("utf-8")
    llm_key = secrets.get("llm_key") or "local-no-key"
    api_env: dict[str, str] = {
        honcho_render.LLM_KEY_ENV: llm_key,
        "AUTH_JWT_SECRET": secrets["jwt_secret"],
        "DB_CONNECTION_URI": (
            f"postgresql+psycopg://{compose.HONCHO_DB_USER}:{secrets['db_password']}"
            f"@honcho-db:5432/{compose.HONCHO_DB_NAME}"
        ),
    }
    if h.embedding.separate_key:
        api_env[honcho_render.EMBEDDING_KEY_ENV] = secrets.get("embedding_key") or "local-no-key"
    db_env = {
        "POSTGRES_USER": compose.HONCHO_DB_USER,
        "POSTGRES_PASSWORD": secrets["db_password"],
        "POSTGRES_DB": compose.HONCHO_DB_NAME,
    }
    api_bytes = secretfile.render_env(api_env).encode("utf-8")
    db_bytes = secretfile.render_env(db_env).encode("utf-8")
    return {
        "config": (_gen_name("config", "toml", toml), toml),
        "api_env": (_gen_name("api", "env", api_bytes), api_bytes),
        "db_env": (_gen_name("db", "env", db_bytes), db_bytes),
    }


def _write_generation(cfg: AgentsConfig, gen: dict[str, tuple[str, bytes]]) -> dict[str, str]:
    d = stack_dir(cfg)
    secretfile.ensure_private_dir(d)
    secretfile.remove_stale_temps(d)
    names: dict[str, str] = {}
    for role, (name, data) in gen.items():
        path = d / name
        secretfile.write_private(path, data)
        if role == "config":
            # read by the container's own (unprivileged) user; holds no secrets
            path.chmod(0o644)
        compose.require_vm_view(cfg, path)
        names[role] = name
    return names


def _prune_old_generations(cfg: AgentsConfig, keep: dict[str, str]) -> None:
    d = stack_dir(cfg)
    wanted = set(keep.values())
    for pattern in ("config-*.toml", "api-*.env", "db-*.env"):
        for p in d.glob(pattern):
            if p.name not in wanted:
                p.unlink(missing_ok=True)


# ---------------------------------------------------------------- VM primitives (patched in tests)


def _vm(cfg: AgentsConfig, *argv: str) -> mp.MpResult:
    return mp.exec_in_vm(cfg.vm.name, *argv, check=False)


def _compose(cfg: AgentsConfig, *args: str) -> mp.MpResult:
    return mp.exec_in_vm(cfg.vm.name, *compose_runner._base_argv(cfg), *args, check=False)


def _compose_stdin(cfg: AgentsConfig, data: bytes, *args: str) -> mp.MpResult:
    return mp.exec_in_vm_with_stdin(
        cfg.vm.name, *compose_runner._base_argv(cfg), *args, input_bytes=data, check=False
    )


def _docker_stdin(cfg: AgentsConfig, data: bytes, *args: str) -> mp.MpResult:
    return mp.exec_in_vm_with_stdin(cfg.vm.name, "docker", *args, input_bytes=data, check=False)


def _sh(cfg: AgentsConfig, script: str) -> mp.MpResult:
    return mp.exec_bash(cfg.vm.name, script, check=False, timeout=3600)


def redact(text: str) -> str:
    """Strip credentials from upstream text before it reaches an error or output."""
    return ui.redact_secrets(text)


def _need(res: mp.MpResult, what: str) -> mp.MpResult:
    if res.returncode != 0:
        detail = redact((res.stderr or "").strip()).splitlines()[-3:]
        raise RuntimeFailure(f"{what} failed: {' | '.join(detail) or f'exit {res.returncode}'}")
    return res


# ---------------------------------------------------------------- preflight


def _check_supported(cfg: AgentsConfig) -> None:
    """v1 runs only where its storage was verified (plan: libvirt + host share)."""
    if cfg.vm.backend != "libvirt":
        raise UserError(
            f"agx honcho is not supported on the {cfg.vm.backend} backend yet: Postgres on its "
            "storage has not been verified (crash consistency, permissions). Supported: libvirt "
            "with the data dir on the host. See https://ebner.github.io/agx/how-to/honcho/"
        )
    if cfg.paths.data_dir_in_vm:
        raise UserError(
            "agx honcho is not supported with --data-dir-in-vm yet: its database and secrets "
            "would live on the VM disk, which snapshots, rollback and `vm rebuild` reset. "
            "See https://ebner.github.io/agx/how-to/honcho/"
        )
    if not cfg.vm_runtime.is_populated():
        raise UserError("vm_runtime not initialised — run `agx vm init` first")


def _check_override(cfg: AgentsConfig) -> None:
    conflicts = compose.honcho_override_conflicts(compose.read_override_doc(cfg))
    if conflicts:
        raise UserError(
            "docker-compose.override.yml reaches into the Honcho stack; agx never edits that "
            "file, so remove these entries first:\n  " + "\n  ".join(conflicts)
        )


def _preflight(
    cfg: AgentsConfig, state: dict[str, Any], *, allow_failed_upgrade: bool = False
) -> None:
    """Checks every start path runs (up, upgrade, restore, snapshot/rebuild
    re-up). ``allow_failed_upgrade``: upgrade (a forward retry) and restore
    (the remedy) may run after a failed upgrade; nothing else may."""
    _check_supported(cfg)
    services = compose.read_compose_doc(cfg).get("services") or {}
    if "honcho" in services or (cfg.paths.host_data_dir / "honcho" / ".env").exists():
        raise UserError(
            "an agent named 'honcho' exists; its data dir would collide with the Honcho stack. "
            "Rename it first (`agx rename honcho <new-name>`)."
        )
    _check_override(cfg)
    _guard_lost_state(cfg, state)
    failed = state.get("failed_upgrade")
    if failed and not allow_failed_upgrade:
        raise UserError(
            "the last Honcho upgrade failed and the database may be partly migrated; restore the "
            f"pre-upgrade backup first: `agx honcho restore {failed['generation']}`"
        )
    emb = state.get("embedding")
    want = _embedding_identity(cfg)
    if state.get("initialized") and emb and emb != want:
        raise UserError(
            "the embedding model of this Honcho database is fixed: it was initialised with "
            f"{emb['model']} ({emb['dims']} dims) at {emb['base_url']}, but [honcho.embedding] now "
            f"says {want['model']} ({want['dims']} dims) at {want['base_url']}. Changing it means "
            "re-embedding everything (not supported); restore the previous values."
        )
    if _llm_key_required(cfg) and not read_secrets(cfg).get("llm_key"):
        raise UserError(
            "no LLM API key stored: run `agx honcho set-key` (reads the key from stdin or a prompt)"
        )
    if _embedding_key_required(cfg) and not read_secrets(cfg).get("embedding_key"):
        raise UserError(
            "[honcho.embedding].separate_key is on: run `agx honcho set-key --embedding`"
        )


def _embedding_identity(cfg: AgentsConfig) -> dict[str, Any]:
    e = cfg.honcho.embedding
    return {
        "model": e.model,
        "dims": e.dims,
        "base_url": honcho_render.embedding_base_url(cfg.honcho),
    }


# ---------------------------------------------------------------- pins


def _resolve_pin(cfg: AgentsConfig, role: str, floating_ref: str) -> str:
    """Pull ``floating_ref`` in the VM and return the digest pin of exactly the
    role's repository (not just the first RepoDigests entry)."""
    want_repo = compose.HONCHO_IMAGE_BASE if role == "app" else compose.PGVECTOR_IMAGE_BASE
    if not floating_ref.startswith(want_repo + ":"):
        raise UserError(f"refusing to pull {floating_ref!r} for the honcho {role} image")
    ui.progress(f"pulling {floating_ref} ...")
    _need(_vm(cfg, "docker", "pull", floating_ref), f"docker pull {floating_ref}")
    res = _need(
        _vm(cfg, "docker", "image", "inspect", floating_ref, "--format", "{{json .RepoDigests}}"),
        f"docker image inspect {floating_ref}",
    )
    try:
        digests = json.loads(res.stdout.strip() or "[]")
    except ValueError as e:
        raise RuntimeFailure(f"unparseable RepoDigests for {floating_ref}") from e
    for ref in digests:
        if isinstance(ref, str) and ref.startswith(want_repo + "@sha256:"):
            return compose.validate_honcho_pin(role, ref)
    raise RuntimeFailure(f"no {want_repo} digest found for {floating_ref}")


def _validated_images(state: dict[str, Any]) -> dict[str, str] | None:
    images = state.get("images")
    if not images:
        return None
    if set(images) != {"app", "db"}:
        raise UserError("the Honcho state file has incomplete image pins; refusing to continue")
    return {role: compose.validate_honcho_pin(role, ref) for role, ref in images.items()}


# ---------------------------------------------------------------- storage


def new_cluster_dir() -> str:
    """Unique cluster directory name: ``c-<UTC>-<8 hex>``."""
    return f"c-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}-{secrets_mod.token_hex(4)}"


def _check_cluster_name(name: str) -> str:
    if not _CLUSTER_RE.fullmatch(name):
        raise UserError(f"invalid Honcho cluster directory name {name!r} in the state file")
    return name


def _share_mounted(cfg: AgentsConfig) -> bool:
    return _vm(cfg, "mountpoint", "-q", str(cfg.paths.vm_agents_root)).returncode == 0


def cluster_dir_status(cfg: AgentsConfig, cluster: str) -> str:
    """``missing`` | ``empty`` | ``initialised`` | ``partial`` — read in the VM
    as root (the cluster is owned by the container's postgres subuid, 0700)."""
    vm_dir = _vm_path(cfg, postgres_dir(cfg) / _check_cluster_name(cluster))
    q = shlex.quote(vm_dir)
    res = _sh(
        cfg,
        f"if sudo test ! -e {q}; then echo missing; "
        f'elif [ -z "$(sudo ls -A {q})" ]; then echo empty; '
        f"elif sudo test -f {q}/PG_VERSION && sudo test -f {q}/global/pg_control; then echo initialised; "
        "else echo partial; fi",
    )
    out = (res.stdout or "").strip()
    if res.returncode != 0 or out not in ("missing", "empty", "initialised", "partial"):
        raise RuntimeFailure(f"could not inspect the Honcho cluster directory {vm_dir}")
    return out


def _prepare_storage(cfg: AgentsConfig, state: dict[str, Any]) -> str:
    """Check the cluster directory BEFORE any database start; return its name.

    Never lets Postgres initialise a fresh cluster where an existing one is
    expected: an initialised deployment needs its directory, initialised,
    with the recorded system identifier (checked after the db start).
    """
    if not _share_mounted(cfg):
        raise RuntimeFailure(
            f"{cfg.paths.vm_agents_root} is not mounted in the VM (run `agx vm start`); refusing to "
            "start Honcho's database on an unmounted path"
        )
    pg = postgres_dir(cfg)
    secretfile.ensure_private_dir(stack_dir(cfg))
    pg.mkdir(mode=0o700, exist_ok=True)
    _tag_cache_dir(pg)
    recorded = (state.get("cluster") or {}).get("dir")
    cluster: str | None = str(recorded) if recorded else None
    if state.get("initialized"):
        if not cluster:
            raise UserError("the Honcho state says initialised but names no cluster directory")
        status = cluster_dir_status(cfg, cluster)
        if status != "initialised":
            raise UserError(
                f"Honcho's database directory honcho/postgres/{cluster} is {status}, but this "
                "deployment was initialised. Refusing to start an empty database in its place. "
                "Restore it (`agx honcho restore <generation>`) or bring the directory back."
            )
        _check_cluster_offline(cfg, state, cluster)
        return cluster
    cluster = cluster or new_cluster_dir()
    status = cluster_dir_status(cfg, cluster)
    if status == "missing":
        (pg / cluster).mkdir(mode=0o700)
        _await_vm_dir(cfg, pg / cluster)
    elif status == "partial":
        raise UserError(
            f"honcho/postgres/{cluster} holds a partly written database from an interrupted first "
            "start; remove it (`agx honcho destroy --purge`) and run `agx honcho up` again"
        )
    return cluster


def _check_cluster_offline(cfg: AgentsConfig, state: dict[str, Any], cluster: str) -> None:
    """Before the database starts writable: the directory holds the recorded
    cluster (system identifier, Postgres major), read with a throwaway
    read-only container. Repairs ownership once when a new VM maps the
    container's postgres user to a different subuid (after a rebuild)."""
    images = _validated_images(state) or {}
    image = images.get("db")
    rec = state.get("cluster") or {}
    if not image or not rec.get("system_identifier"):
        return
    vm_dir = _vm_path(cfg, postgres_dir(cfg) / _check_cluster_name(cluster))
    major = (_sh(cfg, f"sudo cat {shlex.quote(vm_dir + '/PG_VERSION')}").stdout or "").strip()
    if rec.get("pg_major") and major != str(rec["pg_major"]):
        raise UserError(
            f"honcho/postgres/{cluster} is a Postgres {major or '?'} cluster, but this deployment "
            f"runs Postgres {rec['pg_major']}; refusing to start it"
        )

    def read() -> mp.MpResult:
        return _vm(
            cfg,
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            "-u",
            "postgres",
            "-v",
            f"{vm_dir}:/var/lib/postgresql/data:ro",
            "--entrypoint",
            "pg_controldata",
            image,
            "-D",
            "/var/lib/postgresql/data",
        )

    res = read()
    if res.returncode != 0 and "ermission denied" in (res.stderr or ""):
        _repair_ownership(cfg, image, vm_dir)
        res = read()
    sysid = _parse_sysid(_need(res, "reading the database cluster offline").stdout or "")
    if sysid != rec["system_identifier"]:
        raise UserError(
            f"honcho/postgres/{cluster} holds a different database cluster than this deployment "
            "recorded; refusing to start it. Restore the right directory or a backup generation."
        )


def _repair_ownership(cfg: AgentsConfig, image: str, vm_dir: str) -> None:
    """Give the cluster to the subuid the CURRENT VM maps the image's postgres
    user to (guest root; container root can't, see the split-privilege rule)."""
    uid_in = (
        _vm(cfg, "docker", "run", "--rm", "--entrypoint", "id", image, "-u", "postgres").stdout
        or ""
    ).strip()
    gid_in = (
        _vm(cfg, "docker", "run", "--rm", "--entrypoint", "id", image, "-g", "postgres").stdout
        or ""
    ).strip()
    base_u = (_sh(cfg, "awk -F: '$1==\"ubuntu\"{print $2; exit}' /etc/subuid").stdout or "").strip()
    base_g = (_sh(cfg, "awk -F: '$1==\"ubuntu\"{print $2; exit}' /etc/subgid").stdout or "").strip()
    if not (uid_in.isdigit() and gid_in.isdigit() and base_u.isdigit() and base_g.isdigit()):
        raise RuntimeFailure("could not determine the subuid for Honcho's postgres user")
    uid, gid = int(base_u) + int(uid_in) - 1, int(base_g) + int(gid_in) - 1
    ui.warn(f"honcho: the database files belong to another subuid; handing them to {uid}:{gid}")
    _need(
        _vm(cfg, "sudo", "chown", "-R", f"{uid}:{gid}", "--", vm_dir),
        "fixing the cluster ownership",
    )


def _guard_lost_state(cfg: AgentsConfig, state: dict[str, Any]) -> None:
    """No state file, but Honcho blocks in compose or database directories on
    disk: the state was lost. Never treat that as a fresh install."""
    if state:
        return
    services = compose.read_compose_doc(cfg).get("services") or {}
    clusters = _cluster_dirs(cfg)
    if any(s in services for s in compose.HONCHO_SERVICES) or clusters:
        raise UserError(
            f"{STATE_FILE} is missing although Honcho data exists"
            + (f" (honcho/postgres/{', '.join(clusters)})" if clusters else "")
            + ". Restore the file from your host backup; agx won't start or delete a database it "
            "can't identify."
        )


def _check_compose_bind(cfg: AgentsConfig, state: dict[str, Any]) -> None:
    """honcho-db in the effective compose must mount the cluster the state names."""
    cluster = (state.get("cluster") or {}).get("dir")
    svc = (compose.read_compose_doc(cfg).get("services") or {}).get("honcho-db") or {}
    binds = [
        (str(v.get("source", "")), str(v.get("target", "")))
        for v in svc.get("volumes") or []
        if isinstance(v, dict)
    ]
    if not cluster or binds != [(f"./honcho/postgres/{cluster}", "/var/lib/postgresql/data")]:
        raise UserError(
            "the compose file's honcho-db does not mount the database the state file names; "
            "run `agx honcho up` to re-render it"
        )


def _await_vm_dir(cfg: AgentsConfig, path: Path) -> None:
    """Wait until the VM sees a directory created on the host (virtiofs lag)."""
    vm_dir = _vm_path(cfg, path)
    deadline = time.monotonic() + compose.VM_VIEW_TIMEOUT_S
    while _vm(cfg, "test", "-d", vm_dir).returncode != 0:
        if time.monotonic() >= deadline:
            raise RuntimeFailure(f"the VM does not see {vm_dir}; is the data dir mounted?")
        time.sleep(0.2)


def _tag_cache_dir(path: Path) -> None:
    """CACHEDIR.TAG on ``postgres/``: a live cluster copied by a file backup
    is not consistent — the verified dumps in backups/honcho are the backup."""
    tag = path / "CACHEDIR.TAG"
    if not tag.exists():
        tag.write_text(
            "Signature: 8a477f597d28d172789f06886806bc55\n"
            "# Live Postgres cluster of agx's Honcho stack. Back up the dumps in\n"
            "# <data-dir>/backups/honcho/ instead (agx honcho backup).\n",
            encoding="utf-8",
        )


# ---------------------------------------------------------------- db / schema checks


def _wait_healthy(cfg: AgentsConfig, service: str) -> None:
    deadline = time.monotonic() + _HEALTH_TIMEOUT_S
    while True:
        res = _compose(cfg, "ps", "--format", "json", service)
        health = _ps_field(res.stdout or "", service, "Health")
        state = _ps_field(res.stdout or "", service, "State")
        if health == "healthy" or (health == "" and state == "running"):
            return
        if state in ("exited", "dead") or time.monotonic() >= deadline:
            raise RuntimeFailure(
                f"{service} did not become healthy (state={state or 'absent'}, "
                f"health={health or 'none'}); see `agx honcho logs {service}`"
            )
        time.sleep(_HEALTH_INTERVAL_S)


def _ps_rows(stdout: str) -> list[dict[str, Any]]:
    """``docker compose ps --format json`` rows: one object per line (Compose
    ≥ 2.21) or a single JSON array (older)."""
    text = stdout.strip()
    if text.startswith("["):
        try:
            data = json.loads(text)
        except ValueError:
            return []
        return [r for r in data if isinstance(r, dict)]
    rows = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                rows.append(row)
    return rows


def _ps_field(stdout: str, service: str, field: str) -> str:
    for row in _ps_rows(stdout):
        if row.get("Service") == service:
            return str(row.get(field) or "").lower()
    return ""


_PSQL = (
    'PGPASSWORD="$POSTGRES_PASSWORD" psql -h 127.0.0.1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" '
    "-v ON_ERROR_STOP=1 -qAt"
)


def db_sql(cfg: AgentsConfig, sql: str, *, container: str | None = None) -> str:
    """Run ``sql`` with the app credentials over TCP, in honcho-db or in the
    temporary restore ``container``. The password comes from the container's
    own env (never argv)."""
    data = sql.encode("utf-8")
    if container:
        res = _docker_stdin(cfg, data, "exec", "-i", container, "sh", "-c", _PSQL)
    else:
        res = _compose_stdin(cfg, data, "exec", "-T", "honcho-db", "sh", "-c", _PSQL)
    return _need(res, "SQL in honcho-db").stdout or ""


def _parse_sysid(text: str) -> str:
    m = re.search(r"Database system identifier:\s*(\d+)", text or "")
    if not m:
        raise RuntimeFailure("could not read the database system identifier")
    return m.group(1)


def _system_identifier(cfg: AgentsConfig, *, container: str | None = None) -> str:
    args = ("pg_controldata", "-D", "/var/lib/postgresql/data")
    if container:
        res = _vm(cfg, "docker", "exec", "-u", "postgres", container, *args)
    else:
        res = _compose(cfg, "exec", "-T", "-u", "postgres", "honcho-db", *args)
    return _parse_sysid(_need(res, "pg_controldata").stdout or "")


def _pg_major(cfg: AgentsConfig, *, container: str | None = None) -> str:
    return db_sql(cfg, "show server_version_num;", container=container).strip()[:2]


def _ensure_extensions(cfg: AgentsConfig) -> None:
    db_sql(
        cfg,
        "create extension if not exists vector; create extension if not exists pg_trgm; "
        "create extension if not exists btree_gin;",
    )


def schema_report(cfg: AgentsConfig, *, container: str | None = None) -> dict[str, Any]:
    """Alembic revision, the dims of both vector columns, and whether both
    HNSW indexes exist."""
    out = db_sql(
        cfg,
        "select coalesce((select version_num from alembic_version limit 1), '');"
        "select coalesce(max(case when c.relname='documents' then a.atttypmod end), -1),"
        " coalesce(max(case when c.relname='message_embeddings' then a.atttypmod end), -1)"
        " from pg_attribute a join pg_class c on c.oid=a.attrelid"
        " where a.attname='embedding' and c.relname in ('documents','message_embeddings');"
        "select count(*) from pg_indexes where indexname in"
        " ('ix_documents_embedding_hnsw','ix_message_embeddings_embedding_hnsw');",
        container=container,
    )
    lines = [ln for ln in out.splitlines() if ln.strip()]
    if len(lines) != 3:
        raise RuntimeFailure("unexpected schema report from honcho-db")
    doc_dims, msg_dims = (int(x) for x in lines[1].split("|"))
    return {"revision": lines[0], "dims": [doc_dims, msg_dims], "hnsw_indexes": int(lines[2])}


def _run_app_script(cfg: AgentsConfig, *script_args: str) -> None:
    _need(
        _compose(
            cfg,
            "run",
            "--rm",
            "--no-deps",
            "-T",
            "--entrypoint",
            "/app/.venv/bin/python",
            "honcho-api",
            *script_args,
        ),
        f"honcho {' '.join(script_args)}",
    )


def _migrate_and_check(cfg: AgentsConfig, *, fresh: bool) -> dict[str, Any]:
    ui.progress("honcho: applying database migrations ...")
    _run_app_script(cfg, "scripts/provision_db.py")
    dims = cfg.honcho.embedding.dims
    report = schema_report(cfg)
    if fresh and report["dims"] != [dims, dims]:
        ui.progress(f"honcho: setting the vector columns to {dims} dimensions ...")
        _run_app_script(cfg, "scripts/configure_embeddings.py", "--yes")
        report = schema_report(cfg)
    if report["dims"] != [dims, dims] or report["hnsw_indexes"] != 2 or not report["revision"]:
        raise RuntimeFailure(
            f"Honcho's schema is not as expected (vector dims {report['dims']}, want {dims}; "
            f"HNSW indexes {report['hnsw_indexes']}/2; revision {report['revision'] or 'none'})"
        )
    return report


# ---------------------------------------------------------------- probes


def probe(cfg: AgentsConfig, service: str) -> list[str]:
    """Run the resolved-config probe in ``service``; return the differences."""
    res = _compose_stdin(
        cfg,
        honcho_render.PROBE_SCRIPT.encode("utf-8"),
        "exec",
        "-T",
        "-w",
        "/app",
        "-e",
        "PYTHONPATH=/app",
        service,
        "/app/.venv/bin/python",
        "-",
    )
    resolved = honcho_render.parse_probe(res.stdout or "")
    if res.returncode != 0 or resolved is None:
        return [f"{service}: the config probe did not run"]
    return [f"{service}: {p}" for p in honcho_render.compare_probe(cfg.honcho, resolved)]


# A protected READ (list workspaces: admin only) without a token must be refused,
# and the same request with an admin token minted in-container must succeed (the
# positive control: a 401 from a broken server proves nothing). Read-only on
# purpose: a write probe on a server with auth accidentally off creates data.
AUTH_CHECK: Final = (
    "import datetime,json,urllib.request,urllib.error\n"
    "from src.security import JWTParams, create_jwt\n"
    "def call(tok):\n"
    " h={'Content-Type':'application/json'}\n"
    " if tok: h['Authorization']='Bearer '+tok\n"
    " r=urllib.request.Request('http://127.0.0.1:8000/v3/workspaces/list',data=b'{}',headers=h,"
    "method='POST')\n"
    " try:\n  return urllib.request.urlopen(r,timeout=10).status\n"
    " except urllib.error.HTTPError as e:\n  return e.code\n"
    "def call_ws(ws,tok):\n"
    " r=urllib.request.Request('http://127.0.0.1:8000/v3/workspaces/%s/peers/list'%ws,"
    "data=b'{}',headers={'Content-Type':'application/json','Authorization':'Bearer '+tok},"
    "method='POST')\n"
    " try:\n  return urllib.request.urlopen(r,timeout=10).status\n"
    " except urllib.error.HTTPError as e:\n  return e.code\n"
    "exp=datetime.datetime.now(datetime.UTC)+datetime.timedelta(minutes=2)\n"
    "adm=create_jwt(JWTParams(ad=True,exp=exp))\n"
    "anon,admin=call(None),call(adm)\n"
    "own=foreign='-'\n"
    "try:\n"
    " r=urllib.request.Request('http://127.0.0.1:8000/v3/workspaces/list',data=b'{}',"
    "headers={'Content-Type':'application/json','Authorization':'Bearer '+adm},method='POST')\n"
    " items=json.loads(urllib.request.urlopen(r,timeout=10).read()).get('items') or []\n"
    "except Exception:\n items=[]\n"
    "if items:\n"
    " ws=items[0]['id']\n"
    " key=create_jwt(JWTParams(w=ws,exp=exp))\n"
    " own=call_ws(ws,key)\n"
    " foreign=call_ws('agx-no-such-workspace-0',key)\n"
    "print('AGX_AUTH:%s:%s:%s:%s'%(anon,admin,own,foreign))\n"
)


def auth_verdict(stdout: str) -> str | None:
    """None when auth is enforced, else what is wrong."""
    m = re.search(r"AGX_AUTH:(\d+):(\d+)(?::(\d+|-):(\d+|-))?", stdout or "")
    if not m:
        return "the authentication check did not run"
    anon, admin, own, foreign = m.groups()
    if anon not in ("401", "403"):
        return f"an unauthenticated request was answered with {anon}"
    if admin != "200":
        return f"an admin request was answered with {admin} (positive control failed)"
    if own not in (None, "-") and own != "200":
        return f"a workspace key was refused by its own workspace ({own})"
    if foreign not in (None, "-") and foreign not in ("401", "403"):
        return f"a workspace key was accepted by another workspace ({foreign})"
    return None


def _require_auth_enforced(cfg: AgentsConfig) -> None:
    res = _compose_stdin(
        cfg,
        AUTH_CHECK.encode(),
        "exec",
        "-T",
        "-w",
        "/app",
        "-e",
        "PYTHONPATH=/app",
        "honcho-api",
        "/app/.venv/bin/python",
        "-",
    )
    problem = auth_verdict(res.stdout or "")
    if problem:
        raise RuntimeFailure(f"honcho-api authentication check failed: {problem}")


# ---------------------------------------------------------------- tokenizer cache

_TOKENIZER_LOAD: Final = (
    "import tiktoken; tiktoken.get_encoding('o200k_base'); tiktoken.get_encoding('cl100k_base')"
)


def tokenizer_dir(cfg: AgentsConfig) -> Path:
    return stack_dir(cfg) / compose.HONCHO_TOKENIZER_DIR


def _tokenizer_run(cfg: AgentsConfig, image: str, *, network: str, writable: bool) -> mp.MpResult:
    mount = _mount_arg(_vm_path(cfg, tokenizer_dir(cfg)), compose.HONCHO_TOKENIZER_TARGET)
    return _vm(
        cfg,
        "docker",
        "run",
        "--rm",
        "--network",
        network,
        *(["-u", "0"] if writable else []),
        "-e",
        f"TIKTOKEN_CACHE_DIR={compose.HONCHO_TOKENIZER_TARGET}",
        "--mount",
        mount if writable else mount + ",readonly",
        "--entrypoint",
        "/app/.venv/bin/python",
        image,
        "-c",
        _TOKENIZER_LOAD,
    )


def ensure_tokenizer_cache(cfg: AgentsConfig, image: str) -> None:
    """Make sure ``honcho/tokenizer/`` holds the tiktoken encodings Honcho
    loads at startup, verified by loading them with NO network. Seeded once
    from a container with internet access (container root = the host user,
    so it can write on the share); tiktoken checks each file's hash itself.
    The directory is world-readable: the app runs as a subuid and the files
    are public data."""
    d = tokenizer_dir(cfg)
    if d.is_dir() and _tokenizer_run(cfg, image, network="none", writable=False).returncode == 0:
        return
    ui.progress("honcho: fetching the tokenizer files once (they are cached afterwards) ...")
    d.mkdir(mode=0o755, parents=True, exist_ok=True)
    d.chmod(0o755)
    backup_tags.tag_dir(d)  # rebuildable: fetched again when missing
    _await_vm_dir(cfg, d)
    _need(
        _tokenizer_run(cfg, image, network="bridge", writable=True),
        "fetching the tokenizer files (needs internet access once)",
    )
    _need(
        _tokenizer_run(cfg, image, network="none", writable=False),
        "loading the cached tokenizer files without network",
    )


# ---------------------------------------------------------------- checker (upgrade)

CHECKER_LABEL: Final = "agx.honcho=checker"


def _internal_network(cfg: AgentsConfig) -> str:
    """The Docker network compose created for the internal key, read from the
    running database container (not guessed from the project name)."""
    cid = (_compose(cfg, "ps", "-q", "honcho-db").stdout or "").strip().splitlines()
    if not cid:
        raise RuntimeFailure("honcho-db is not running; cannot find Honcho's internal network")
    res = _need(
        _vm(cfg, "docker", "inspect", cid[0], "--format", "{{json .NetworkSettings.Networks}}"),
        "inspecting honcho-db",
    )
    try:
        names = list(json.loads(res.stdout.strip() or "{}"))
    except ValueError as e:
        raise RuntimeFailure("unparseable network list for honcho-db") from e
    match = [n for n in names if n.endswith("_" + compose.HONCHO_NETWORK)]
    if len(match) != 1:
        raise RuntimeFailure(f"could not identify Honcho's internal network among {names}")
    net = str(match[0])
    res = _need(
        _vm(
            cfg,
            "docker",
            "network",
            "inspect",
            net,
            "--format",
            '{{.Internal}} {{index .Labels "com.docker.compose.network"}}',
        ),
        "inspecting Honcho's internal network",
    )
    internal, key = [*(res.stdout or "").split(), "", ""][:2]
    if internal != "true" or key != compose.HONCHO_NETWORK:
        raise RuntimeFailure(f"{net} is not agx's internal Honcho network; refusing to use it")
    return net


def api_reachable_for_agents(cfg: AgentsConfig) -> bool | None:
    """Is the running honcho-api on the agents' network under its service
    name? None when that can't be determined (not running)."""
    cid = (_compose(cfg, "ps", "-q", "honcho-api").stdout or "").strip().splitlines()
    if not cid:
        return None
    res = _vm(cfg, "docker", "inspect", cid[0], "--format", "{{json .NetworkSettings.Networks}}")
    try:
        nets = json.loads((res.stdout or "").strip() or "{}")
    except ValueError:
        return None
    for name, net in nets.items():
        if str(name).endswith("_" + compose.HONCHO_NETWORK) or not isinstance(net, dict):
            continue
        names = (net.get("Aliases") or []) + (net.get("DNSNames") or [])
        if "honcho-api" in names:
            return True
    return False


def _check_in_checker(cfg: AgentsConfig, image: str, files: dict[str, str]) -> None:
    """Start the api image as a throwaway container on the internal network
    only (no `honcho-api` alias, not on the agents' network, no restart
    policy), run health, resolved-config probe and auth check in it, remove
    it. Nothing outside Honcho can reach it, so no client write can be
    acknowledged before the upgrade commits."""
    name = f"agx-honcho-check-{secrets_mod.token_hex(4)}"
    sd = stack_dir(cfg)
    ui.progress("honcho: checking the new version in an isolated container ...")
    try:
        _need(
            _vm(
                cfg,
                "docker",
                "run",
                "-d",
                "--name",
                name,
                "--network",
                _internal_network(cfg),
                "--label",
                CHECKER_LABEL,
                # the production limits: a version that only fits without them fails here
                "--memory",
                "1g",
                "--pids-limit",
                str(cfg.defaults.agent_pids_limit),
                "--env-file",
                _vm_path(cfg, sd / files["api_env"]),
                "-e",
                "PYTHON_DOTENV_DISABLED=1",
                "-e",
                f"TIKTOKEN_CACHE_DIR={compose.HONCHO_TOKENIZER_TARGET}",
                "--mount",
                _mount_arg(_vm_path(cfg, sd / files["config"]), "/app/config.toml") + ",readonly",
                "--mount",
                _mount_arg(_vm_path(cfg, tokenizer_dir(cfg)), compose.HONCHO_TOKENIZER_TARGET)
                + ",readonly",
                "--entrypoint",
                "/app/.venv/bin/fastapi",
                image,
                "run",
                "--host",
                "127.0.0.1",  # its own loopback only: every check runs via docker exec
                "--workers",
                "1",
                "src/main.py",
            ),
            "starting the check container",
        )
        _wait_checker_healthy(cfg, name)
        res = _docker_stdin(
            cfg,
            honcho_render.PROBE_SCRIPT.encode("utf-8"),
            "exec",
            "-i",
            "-w",
            "/app",
            "-e",
            "PYTHONPATH=/app",
            name,
            "/app/.venv/bin/python",
            "-",
        )
        resolved = honcho_render.parse_probe(res.stdout or "")
        if res.returncode != 0 or resolved is None:
            raise RuntimeFailure("the config probe did not run in the check container")
        problems = honcho_render.compare_probe(cfg.honcho, resolved)
        if problems:
            raise RuntimeFailure(
                "the new version resolved a different config than agx rendered:\n  "
                + "\n  ".join(problems)
            )
        res = _docker_stdin(
            cfg,
            AUTH_CHECK.encode(),
            "exec",
            "-i",
            "-w",
            "/app",
            "-e",
            "PYTHONPATH=/app",
            name,
            "/app/.venv/bin/python",
            "-",
        )
        problem = auth_verdict(res.stdout or "")
        if problem:
            raise RuntimeFailure(f"the new version's authentication check failed: {problem}")
    finally:
        removed = _vm(cfg, "docker", "rm", "-f", name).returncode == 0
    if not removed:
        # an extra api against the live database must not outlive the upgrade
        raise RuntimeFailure(f"could not remove the check container {name}; not committing")


def _remove_checkers(cfg: AgentsConfig) -> None:
    for cid in (
        _vm(cfg, "docker", "ps", "-aq", "--filter", f"label={CHECKER_LABEL}").stdout or ""
    ).split():
        ui.warn("honcho: removing a leftover check container from an interrupted upgrade")
        _need(_vm(cfg, "docker", "rm", "-f", cid), "removing a leftover check container")


def _wait_checker_healthy(cfg: AgentsConfig, name: str) -> None:
    deadline = time.monotonic() + _HEALTH_TIMEOUT_S
    health = (
        "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8000/health',timeout=4)"
    )
    while True:
        if _vm(cfg, "docker", "exec", name, "/app/.venv/bin/python", "-c", health).returncode == 0:
            return
        running = _vm(cfg, "docker", "inspect", "-f", "{{.State.Running}}", name)
        if (running.stdout or "").strip() != "true" or time.monotonic() >= deadline:
            logs = _vm(cfg, "docker", "logs", "--tail", "5", name)
            tail = redact((logs.stderr or logs.stdout or "").strip()).splitlines()[-3:]
            raise RuntimeFailure(
                f"the new version did not come up in the check container: "
                f"{' | '.join(tail) or 'no output'}"
            )
        time.sleep(_HEALTH_INTERVAL_S)


# ---------------------------------------------------------------- up


@contextmanager
def _maybe_lock(cfg: AgentsConfig, held: bool) -> Iterator[None]:
    if held:
        yield
    else:
        with compose.acquire_lock(cfg.paths.host_data_dir):
            yield


def _up_journal(cfg: AgentsConfig) -> Journal:
    """The pending `honcho-up` journal, or a new one (never two at once)."""
    return Journal.find_resumable(cfg.paths.host_data_dir, UP_OP, cfg.vm.name) or Journal.begin(
        cfg.paths.host_data_dir, UP_OP, cfg.vm.name, UP_PHASES
    )


def up(
    *,
    config_path: Path = cfg_mod.DEFAULT_CONFIG_PATH,
    emit: bool = True,
) -> dict[str, Any]:
    """Install or (re)start the Honcho stack at the recorded pins."""
    cfg = cfg_mod.load(config_path)
    payload = up_locked(cfg, lock_held=False)
    if emit:
        _emit_up(payload)
    return payload


def up_locked(cfg: AgentsConfig, *, lock_held: bool) -> dict[str, Any]:
    with _maybe_lock(cfg, lock_held):
        _check_supported(cfg)
        recover_pending(cfg)
        state = read_state(cfg)
        _preflight(cfg, state)
        _refuse_pending(cfg, allow=UP_OP)
        journal = _up_journal(cfg)
        return _run_up(cfg, state, journal)


def _connected_agents(cfg: AgentsConfig) -> list[str]:
    from agx_cli.memory import honcho as memory_honcho

    return memory_honcho.connected_agents(cfg)


def _refuse_memory_pending(cfg: AgentsConfig) -> None:
    """A pending `agx memory enable/disable honcho` is half-way through an
    agent's wiring; restoring or upgrading the server under it would strand it."""
    from agx_cli.memory import honcho as memory_honcho

    pending = memory_honcho.memory_journals(cfg)
    if pending:
        j = pending[0]
        verb = "enable honcho" if j.op == memory_honcho.ENABLE_OP else "disable"
        raise UserError(
            f"an interrupted `agx memory {verb} {j.name}` is pending; run it again first"
        )


def _refuse_pending(cfg: AgentsConfig, *, allow: str | tuple[str, ...] = ()) -> None:
    """After :func:`recover_pending` only ``up`` and ``destroy`` journals can
    remain (both resume); refuse every operation they don't ``allow``."""
    allowed = (allow,) if isinstance(allow, str) else allow
    for j in honcho_journals(cfg):
        if j.op not in allowed:
            verb = "agx honcho " + j.op.removeprefix("honcho-")
            raise UserError(f"an interrupted `{verb}` is pending; run it again to finish it first")


# ---------------------------------------------------------------- recovery


def recover_pending(cfg: AgentsConfig) -> None:
    """Settle interrupted operations (Ctrl-C, SIGKILL, power loss). Caller
    holds ``.agents.lock``, so no journal found here belongs to a live run.

    - backup: discard the unfinished generation;
    - restore: roll back (the candidate ran in a throwaway container; the
      old database was never touched) unless the state file already names
      the new cluster (= it committed);
    - upgrade: record it as failed when the state still carries the
      in-progress marker (the database may be partly migrated);
    - up and destroy: left alone, they resume.
    """
    _sweep_partials(cfg)
    _remove_checkers(cfg)  # always: a checker can outlive its journal
    journals = honcho_journals(cfg)
    if journals:
        _remove_oneoffs(cfg)
    for j in journals:
        if j.op == BACKUP_OP:
            gen = str(j.meta.get("gen") or "")
            if gen and _GEN_RE.fullmatch(gen):
                _remove_tree(backups_dir(cfg) / f".{gen}.partial")
                _sh(cfg, f"rm -rf {shlex.quote(_vm_tmp(gen))}")
            _drop_scratch_databases(cfg)
            j.complete()
        elif j.op == RESTORE_OP:
            _recover_restore(cfg, j)
        elif j.op == UPGRADE_OP:
            _recover_upgrade(cfg, j)


def _remove_oneoffs(cfg: AgentsConfig) -> None:
    """Remove the project's leftover one-off Honcho containers (``compose
    run``: migrations, ``configure_embeddings``). The VM side of a command
    keeps running when the CLI is killed; seen on a live VM, 2026-12-05: a
    migration finished after its upgrade had been killed. Removing it kills
    a still-running migration, and Postgres rolls its transaction back."""
    res = _need(
        _vm(
            cfg,
            "docker",
            "ps",
            "-aq",
            "--filter",
            "label=com.docker.compose.oneoff=True",
            "--filter",
            f"label=com.docker.compose.project.working_dir={cfg.paths.vm_agents_root}",
        ),
        "listing one-off containers",
    )
    ids = (res.stdout or "").split()
    for cid in ids:
        svc = (
            _vm(
                cfg,
                "docker",
                "inspect",
                "--format",
                '{{index .Config.Labels "com.docker.compose.service"}}',
                cid,
            ).stdout
            or ""
        ).strip()
        if svc in compose.HONCHO_SERVICES:
            ui.warn(f"honcho: removing a leftover {svc} job container from an interrupted command")
            _need(_vm(cfg, "docker", "rm", "-f", cid), "removing a leftover job container")


def _drop_scratch_databases(cfg: AgentsConfig) -> None:
    """A backup killed during its scratch restore leaves ``agx_verify_*``
    databases in the cluster; drop them (only when the database runs)."""
    if not _db_running(cfg):
        return
    out = db_sql(cfg, "select datname from pg_database where datname like 'agx\\_verify\\_%';")
    base = " ".join(shlex.quote(a) for a in compose_runner._base_argv(cfg))
    for name in out.split():
        if re.fullmatch(r"agx_verify_[0-9a-f]{8}", name):
            _sh(
                cfg,
                f"{base} exec -T -u postgres honcho-db dropdb -U {compose.HONCHO_DB_USER} "
                f"--if-exists {name} < /dev/null",
            )


def _remove_tree(d: Path) -> None:
    """Delete a directory agx wrote itself (flat: backup generation files)."""
    if not d.is_dir():
        return
    for p in d.iterdir():
        p.unlink()
    d.rmdir()


def _sweep_partials(cfg: AgentsConfig) -> None:
    """Unfinished backup leftovers. Only ever called with the lock held, when
    no backup can be running."""
    d = backups_dir(cfg)
    if d.is_dir():
        for p in d.glob(".g-*.partial"):
            _remove_tree(p)
    staging = compose.host_staging_dir(cfg)
    if staging.is_dir():
        for p in staging.glob("honcho-g-*.dump"):
            p.unlink(missing_ok=True)


def _recover_restore(cfg: AgentsConfig, j: Journal) -> None:
    state = read_state(cfg)
    new_cluster = str(j.meta.get("new_cluster") or "")
    if new_cluster and (state.get("cluster") or {}).get("dir") == new_cluster:
        j.complete()  # the state write (the commit point) happened
        ui.warn("honcho: an interrupted restore had committed; run `agx honcho up` to start it")
        return
    container = str(j.meta.get("container") or "")
    if container:
        _need(_vm(cfg, "docker", "rm", "-f", container), "removing the restore container")
    gen = str(j.meta.get("gen") or "")
    if _GEN_RE.fullmatch(gen):
        _sh(cfg, f"rm -rf {shlex.quote(_vm_tmp(gen))}")
    _abandon_cluster(cfg, state, new_cluster)
    j.complete()
    ui.warn(
        f"honcho: an interrupted restore of {gen} was rolled back; the database is unchanged. "
        "If the stack was already stopped for the switch-over, `agx honcho up` starts it again."
    )


def _complete_up_journals(cfg: AgentsConfig) -> None:
    for j in honcho_journals(cfg):
        if j.op == UP_OP:
            j.complete()


def _defined_services(cfg: AgentsConfig) -> list[str]:
    """The Honcho services the compose file defines (compose refuses to stop
    or remove a service it doesn't know)."""
    services = compose.read_compose_doc(cfg).get("services") or {}
    return [svc for svc in compose.HONCHO_SERVICES if svc in services]


def _abandon_cluster(cfg: AgentsConfig, state: dict[str, Any], cluster: str) -> None:
    """Remember a failed restore candidate (``status`` lists it; agx never
    deletes it on its own, ``destroy`` removes it with everything else)."""
    if not (cluster and _CLUSTER_RE.fullmatch(cluster) and (postgres_dir(cfg) / cluster).exists()):
        return
    if not state:
        # restore after destroy: no deployment to record it in, and a stray
        # cluster would make the next `up` refuse as "state lost"
        try:
            _delete_postgres_dir(cfg, postgres_dir(cfg) / cluster)
        except RuntimeFailure as e:
            ui.warn(f"could not remove the failed restore candidate honcho/postgres/{cluster}: {e}")
        return
    abandoned = list(state.get("abandoned_clusters") or [])
    if cluster not in abandoned:
        abandoned.append(cluster)
        state["abandoned_clusters"] = abandoned
        write_state(cfg, state)


def _recover_upgrade(cfg: AgentsConfig, j: Journal) -> None:
    state = read_state(cfg)
    if state.get("upgrading"):
        # what upgrade's own failure path does: nothing may keep serving a
        # possibly half-migrated database, and its `up` journal is moot. A
        # failed stop keeps the journal, so the next command tries again.
        _need(_compose(cfg, "stop", "honcho-api", "honcho-deriver"), "stopping api/deriver")
        _complete_up_journals(cfg)
        _mark_upgrade_failed(cfg, state)
        ui.warn(
            "honcho: an upgrade was interrupted while migrating; the database may be partly "
            f"migrated. Restore with `agx honcho restore {state['failed_upgrade']['generation']}`."
        )
    elif "committed" in j.completed_phases or state.get("images") == j.meta.get("new_images"):
        # committed (the marker is gone and the new pins are recorded): only the
        # api start was cut off
        ui.warn("honcho: an upgrade had committed but its api didn't start; run `agx honcho up`")
    elif not state.get("stopped"):
        ui.warn("honcho: an upgrade was interrupted before migrating; run `agx honcho up`")
    j.complete()


def _mark_upgrade_failed(cfg: AgentsConfig, state: dict[str, Any]) -> None:
    """Turn the in-progress marker into ``failed_upgrade``. The first failure's
    pre-upgrade generation stays the restore point across failed retries."""
    marker = state.pop("upgrading")
    state["images"] = marker["old_images"]
    state["failed_upgrade"] = state.get("failed_upgrade") or {
        "generation": marker["generation"],
        "from": marker["old_images"]["app"],
        "to": marker["new_images"]["app"],
    }
    write_state(cfg, state)


def _run_up(
    cfg: AgentsConfig, state: dict[str, Any], journal: Journal, *, start_api: bool = True
) -> dict[str, Any]:
    """Bring the stack up through every check. ``start_api=False`` (upgrade)
    stops after the deriver: the caller checks the new api in an isolated
    container, commits, then starts the real api (:func:`_start_api`)."""
    for model in honcho_render.models_without_preset(cfg.honcho):
        ui.warn(
            f"no thinking preset for {model}: if it is a thinking model, Honcho's deriver can get "
            "empty answers. See https://ebner.github.io/agx/how-to/honcho/"
        )
    # pins: reuse the recorded ones (a retry never re-resolves = no surprise upgrade)
    images = _validated_images(state)
    if images is None:
        images = {
            "app": _resolve_pin(cfg, "app", f"{compose.HONCHO_IMAGE_BASE}:{cfg.honcho.image_tag}"),
            "db": _resolve_pin(cfg, "db", DB_FLOATING_REF),
        }
        state["images"] = images
        state["pins_tag"] = cfg.honcho.image_tag
        write_state(cfg, state)
    journal.advance("pins")

    secrets = read_secrets(cfg)
    if not state.get("initialized"):
        changed = False
        for key, n in (("jwt_secret", 48), ("db_password", 32), ("deployment_id", 12)):
            if not secrets.get(key):
                secrets[key] = secretfile.generate_token(n)
                changed = True
        if changed:
            write_secrets(cfg, secrets)
    for key in ("jwt_secret", "db_password", "deployment_id"):
        if not secrets.get(key):
            raise UserError(
                f"honcho/{SECRETS_FILE} lacks {key} but the database is initialised; a new value "
                "would lock agx out of its own database. Restore the file from your host backup."
            )
    state["deployment_id"] = secrets["deployment_id"]
    journal.advance("secrets")

    cluster = _prepare_storage(cfg, state)
    ensure_tokenizer_cache(cfg, images["app"])
    files = _write_generation(cfg, render_generation(cfg, secrets))
    doc = compose.read_compose_doc(cfg)
    compose.set_honcho_blocks(
        doc,
        compose.honcho_service_fragments(
            images=images,
            cluster_dir=cluster,
            config_file=files["config"],
            api_env_file=files["api_env"],
            db_env_file=files["db_env"],
            pids_limit=cfg.defaults.agent_pids_limit,
        ),
    )
    compose.write_compose_atomically(cfg, doc)
    state["cluster"] = {**(state.get("cluster") or {}), "dir": cluster}
    state["files"] = files
    write_state(cfg, state)
    journal.advance("rendered")
    journal.advance("storage")

    fresh = not state.get("initialized")
    ui.progress("honcho: starting the database ...")
    _need(_compose(cfg, "up", "-d", "--force-recreate", "honcho-db"), "starting honcho-db")
    _wait_healthy(cfg, "honcho-db")
    sysid = _system_identifier(cfg)
    known = (state.get("cluster") or {}).get("system_identifier")
    if known and known != sysid:
        _compose(cfg, "stop", "honcho-db")
        raise UserError(
            "honcho/postgres holds a different database cluster than the one this deployment "
            "recorded; stopped it. Restore the right directory or a backup generation."
        )
    db_sql(cfg, "select 1;")
    _ensure_extensions(cfg)
    state["cluster"].update({"system_identifier": sysid, "pg_major": _pg_major(cfg)})
    write_state(cfg, state)
    journal.advance("db")

    report = _migrate_and_check(cfg, fresh=fresh)
    state["schema_revision"] = report["revision"]
    state["initialized"] = True
    state["embedding"] = _embedding_identity(cfg)
    write_state(cfg, state)
    journal.advance("schema")

    # The deriver first: it only reads Honcho's own queue. The api, the only
    # way in for clients, starts last, so nothing is acknowledged to a client
    # before every check passed (an upgrade that fails here loses no writes).
    _start_checked(cfg, "honcho-deriver")
    journal.advance("deriver")
    if start_api:
        _start_api(cfg, journal)
        _ensure_agent_workspaces(cfg)
    _prune_old_generations(cfg, files)
    return {
        "running": True,
        "api_url": API_URL_IN_VM,
        "images": images,
        "cluster": cluster,
        "schema_revision": report["revision"],
        "embedding": state["embedding"],
        "fresh_install": fresh,
    }


def _ensure_agent_workspaces(cfg: AgentsConfig) -> None:
    """Connected agents' workspaces exist with their instructions (a restore
    or a fresh database may have lost them). Never fails the `up`."""
    from agx_cli.memory import honcho as memory_honcho

    try:
        memory_honcho.ensure_workspaces(cfg)
    except Exception as e:
        ui.warn(f"honcho: could not check the agents' workspaces ({e}); `agx doctor` shows them")


def _start_api(cfg: AgentsConfig, journal: Journal) -> None:
    """Start the real api (exposed to agents) and finish the `up` journal."""
    _start_checked(cfg, "honcho-api", auth=True)
    state = read_state(cfg)
    state["stopped"] = False
    write_state(cfg, state)
    journal.advance("api")
    journal.complete()


def _start_checked(cfg: AgentsConfig, service: str, *, auth: bool = False) -> None:
    """Start one app service and check what it resolved (and, for the api,
    that it refuses unauthenticated writes). Any failure, Ctrl-C included,
    stops the service again: a half-checked Honcho never keeps running."""
    ui.progress(f"honcho: starting {service} ...")
    try:
        _need(
            _compose(cfg, "up", "-d", "--force-recreate", "--no-deps", service),
            f"starting {service}",
        )
        _wait_healthy(cfg, service)
        problems = probe(cfg, service)
        if problems:
            raise RuntimeFailure(
                f"{service} resolved a different config than agx rendered:\n  "
                + "\n  ".join(problems)
            )
        if auth:
            _require_auth_enforced(cfg)
    except BaseException:
        _compose(cfg, "stop", service)
        raise


def _emit_up(payload: dict[str, Any]) -> None:
    lines = [
        f"honcho: up at {payload['api_url']} (inside the VM; not published)",
        f"  database: honcho/postgres/{payload['cluster']} (schema {payload['schema_revision']})",
        f"  embedding: {payload['embedding']['model']} ({payload['embedding']['dims']} dims)",
        "  images:",
        *(f"    {k}: {v}" for k, v in payload["images"].items()),
    ]
    if payload.get("fresh_install"):
        lines.append("  first start: run `agx honcho backup` once, then keep `agx export-cron` on")
    ui.emit(payload, human="\n".join(lines))


# ---------------------------------------------------------------- down / status / logs


def down(*, config_path: Path = cfg_mod.DEFAULT_CONFIG_PATH) -> dict[str, Any]:
    cfg = cfg_mod.load(config_path)
    _check_supported(cfg)
    with compose.acquire_lock(cfg.paths.host_data_dir):
        recover_pending(cfg)
        state = read_state(cfg)
        if not state:
            raise UserError("Honcho is not installed")
        _need(_compose(cfg, "stop", *compose.HONCHO_SERVICES), "stopping the Honcho stack")
        state["stopped"] = True
        write_state(cfg, state)
    payload = {"running": False, "stopped": True}
    ui.emit(payload, human="honcho: stopped (`agx honcho up` starts it again)")
    return payload


def status(*, config_path: Path = cfg_mod.DEFAULT_CONFIG_PATH, emit: bool = True) -> dict[str, Any]:
    """Read-only: state, containers, backups, pending work. No lock."""
    cfg = cfg_mod.load(config_path)
    state = read_state(cfg)
    if not state and not is_installed(cfg):
        payload: dict[str, Any] = {"installed": False}
        if emit:
            ui.emit(payload, human="honcho: not installed (`agx honcho up`)")
        return payload
    rows = _ps_rows(
        _compose(cfg, "ps", "--all", "--format", "json", *compose.HONCHO_SERVICES).stdout or ""
    )
    containers = {
        str(r.get("Service")): {
            "state": str(r.get("State") or ""),
            "health": str(r.get("Health") or ""),
        }
        for r in rows
        if r.get("Service") in compose.HONCHO_SERVICES
    }
    secrets = read_secrets(cfg) if stack_dir(cfg).exists() else {}
    gens = list_generations(cfg)
    try:
        journal = pending_journal(cfg)
        pending: str | None = journal.op if journal else None
    except UserError as e:
        pending = f"unreadable journal: {e}"
    payload = {
        "installed": True,
        "initialized": bool(state.get("initialized")),
        "stopped": bool(state.get("stopped")),
        "containers": containers,
        "images": state.get("images") or {},
        "cluster": state.get("cluster") or {},
        "retired_clusters": state.get("retired_clusters") or [],
        "abandoned_clusters": state.get("abandoned_clusters") or [],
        "schema_revision": state.get("schema_revision"),
        "embedding": state.get("embedding"),
        "llm_key_stored": bool(secrets.get("llm_key")),
        "last_backup": gens[-1]["gen"] if gens else None,
        "last_backup_at": gens[-1]["created_at"] if gens else None,
        "backups": len(gens),
        "failed_upgrade": state.get("failed_upgrade"),
        "pending_operation": pending,
    }
    if emit:
        lines = [f"honcho: {'stopped' if payload['stopped'] else 'installed'}"]
        for svc in compose.HONCHO_SERVICES:
            c = containers.get(svc) or {"state": "absent", "health": ""}
            lines.append(f"  {svc}: {c['state']}{' (' + c['health'] + ')' if c['health'] else ''}")
        lines.append(f"  schema: {payload['schema_revision'] or '-'}")
        lines.append(
            f"  last backup: {payload['last_backup'] or 'none'} ({payload['backups']} kept)"
        )
        if not payload["llm_key_stored"]:
            lines.append("  no LLM key stored (`agx honcho set-key`)")
        if payload["failed_upgrade"]:
            lines.append(
                f"  UPGRADE FAILED: run `agx honcho restore {payload['failed_upgrade']['generation']}`"
            )
        if payload["pending_operation"]:
            lines.append(f"  interrupted operation pending: {payload['pending_operation']}")
        ui.emit(payload, human="\n".join(lines))
    return payload


def logs(
    *,
    service: str | None = None,
    tail: int = 200,
    config_path: Path = cfg_mod.DEFAULT_CONFIG_PATH,
) -> None:
    cfg = cfg_mod.load(config_path)
    services = [service] if service else list(compose.HONCHO_SERVICES)
    for s in services:
        if s not in compose.HONCHO_SERVICES:
            raise UserError(
                f"not a honcho service: {s!r} (one of {', '.join(compose.HONCHO_SERVICES)})"
            )
    res = _need(
        _compose(cfg, "logs", "--no-color", "--tail", str(tail), *services), "docker compose logs"
    )
    text = ui.sanitize_terminal(redact(res.stdout or ""), keep_sgr=False)
    ui.emit({"logs": text}, human=text.rstrip("\n"))


# ---------------------------------------------------------------- backup generations

BACKUP_OP: Final = "honcho-backup"
_GEN_RE: Final = re.compile(r"^g-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}$")
_COUNT_TABLES: Final = ("workspaces", "peers", "sessions", "messages", "documents")


def backups_dir(cfg: AgentsConfig) -> Path:
    return cfg.paths.host_data_dir / "backups" / "honcho"


def list_generations(cfg: AgentsConfig) -> list[dict[str, Any]]:
    """Committed generations (a manifest exists), oldest first."""
    d = backups_dir(cfg)
    out: list[dict[str, Any]] = []
    if not d.is_dir():
        return out
    for g in d.iterdir():
        if not (g.is_dir() and _GEN_RE.fullmatch(g.name)):
            continue
        man = secretfile.read_private_json(g / "manifest.json")
        if man is not None and man.get("gen") == g.name:
            out.append(man)
    return sorted(out, key=lambda m: str(m.get("created_at")))


def load_generation(cfg: AgentsConfig, gen: str) -> tuple[dict[str, Any], Path]:
    if gen == "latest":
        gens = list_generations(cfg)
        if not gens:
            raise UserError("no Honcho backup generations in backups/honcho/")
        gen = str(gens[-1]["gen"])
    if not _GEN_RE.fullmatch(gen):
        raise UserError(f"not a backup generation name: {gen!r}")
    d = backups_dir(cfg) / gen
    man = secretfile.read_private_json(d / "manifest.json")
    if man is None or man.get("gen") != gen:
        raise UserError(f"backup generation {gen} has no valid manifest")
    dump = d / "honcho.dump"
    if hashlib.sha256(dump.read_bytes()).hexdigest() != man.get("sha256"):
        raise UserError(f"backup generation {gen} does not match its checksum")
    return man, dump


def _new_gen() -> str:
    return f"g-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}-{secrets_mod.token_hex(4)}"


def _db_running(cfg: AgentsConfig) -> bool:
    res = _compose(cfg, "ps", "--format", "json", "honcho-db")
    return _ps_field(res.stdout or "", "honcho-db", "State") == "running"


def _start_db_guarded(cfg: AgentsConfig, state: dict[str, Any]) -> None:
    """The only way agx starts honcho-db outside `up`: storage check first."""
    _check_override(cfg)
    _check_compose_bind(cfg, state)
    if _prepare_storage(cfg, state) != (state.get("cluster") or {}).get("dir"):
        raise UserError("the Honcho cluster directory does not match the state file")
    _need(_compose(cfg, "up", "-d", "--no-deps", "honcho-db"), "starting honcho-db")
    _wait_healthy(cfg, "honcho-db")
    known = (state.get("cluster") or {}).get("system_identifier")
    if known and _system_identifier(cfg) != known:
        _compose(cfg, "stop", "honcho-db")
        raise UserError("honcho-db holds a different cluster than recorded; stopped it")


def _counts(
    cfg: AgentsConfig, database: str = compose.HONCHO_DB_NAME, *, container: str | None = None
) -> dict[str, int]:
    sql = "".join(f"select count(*) from {t};" for t in _COUNT_TABLES)
    psql = ("psql", "-U", compose.HONCHO_DB_USER, "-d", database, "-v", "ON_ERROR_STOP=1", "-qAt")
    if container:
        res = _docker_stdin(cfg, sql.encode(), "exec", "-i", "-u", "postgres", container, *psql)
    else:
        res = _compose_stdin(cfg, sql.encode(), "exec", "-T", "-u", "postgres", "honcho-db", *psql)
    vals = [
        ln.strip() for ln in (_need(res, "counting rows").stdout or "").splitlines() if ln.strip()
    ]
    if len(vals) != len(_COUNT_TABLES):
        raise RuntimeFailure("unexpected row counts from honcho-db")
    return dict(zip(_COUNT_TABLES, (int(v) for v in vals), strict=True))


def _vm_tmp(gen: str) -> str:
    return f"/var/tmp/agx-honcho-{gen}"


# Counts the rows of every table in a plain-SQL rendering of the dump: one
# line per row between ``COPY <schema>.<table> ... FROM stdin;`` and ``\.``
# (COPY text format escapes newlines, so a row is always one line).
_COUNT_AWK: Final = (
    r"!c && /^COPY .* FROM stdin;$/{t=$2; n[t]+=0; c=1; next} "
    r"c && /^\\\.$/{c=0; next} "
    r"c{n[t]++} "
    r'END{for(k in n) print "AGX_COUNT:" k ":" n[k]}'
)


def _parse_dump_counts(stdout: str) -> dict[str, int]:
    """Counts of Honcho's tables in schema ``public`` (what restore's
    ``count(*)`` sees); a same-named table in another schema is ignored."""
    found: dict[str, int] = {}
    for ln in stdout.splitlines():
        m = re.fullmatch(r"AGX_COUNT:public\.([A-Za-z0-9_]+):([0-9]+)", ln.strip())
        if m:
            found[m.group(1)] = int(m.group(2))
    missing = [t for t in _COUNT_TABLES if t not in found]
    if missing:
        raise RuntimeFailure(f"the dump lacks Honcho's tables: {', '.join(missing)}")
    return {t: found[t] for t in _COUNT_TABLES}


def _dump_in_vm(cfg: AgentsConfig, gen: str) -> tuple[str, str, int, dict[str, int]]:
    """pg_dump into a private VM-disk temp file, decode it completely and
    count its rows. Returns (vm dump path, sha256, size, row counts).

    The counts come from the dump itself, so they describe exactly the
    snapshot pg_dump took, also while the api and deriver keep writing."""
    tmp = _vm_tmp(gen)
    base = " ".join(shlex.quote(a) for a in compose_runner._base_argv(cfg))
    dump = shlex.quote(f"{tmp}/honcho.dump")
    pgx = f"{base} exec -T -u postgres honcho-db"
    script = (
        "set -euo pipefail; umask 077; "
        f"mkdir -m 700 {shlex.quote(tmp)}; "
        f"{pgx} pg_dump -Fc -U {compose.HONCHO_DB_USER} -d {compose.HONCHO_DB_NAME} "
        f"< /dev/null > {dump}; "
        f"{pgx} pg_restore -l < {dump} > /dev/null; "
        f"{pgx} pg_restore -f - < {dump} | awk {shlex.quote(_COUNT_AWK)}; "
        f"sync {dump}; "
        f'echo "AGX_SHA:$(sha256sum {dump} | cut -d" " -f1)"; '
        f'echo "AGX_SIZE:$(stat -c %s {dump})"'
    )
    res = _sh(cfg, script)
    if res.returncode != 0:
        _sh(cfg, f"rm -rf {shlex.quote(tmp)}")
        raise RuntimeFailure(
            "pg_dump or its verification failed: "
            + (
                " | ".join(redact((res.stderr or "").strip()).splitlines()[-3:])
                or f"exit {res.returncode}"
            )
        )
    out = res.stdout or ""
    sha = re.search(r"^AGX_SHA:([0-9a-f]{64})$", out, re.M)
    size = re.search(r"^AGX_SIZE:([0-9]+)$", out, re.M)
    if not (sha and size):
        _sh(cfg, f"rm -rf {shlex.quote(tmp)}")
        raise RuntimeFailure("could not read the dump checksum")
    return f"{tmp}/honcho.dump", sha.group(1), int(size.group(1)), _parse_dump_counts(out)


def _scratch_restore(cfg: AgentsConfig, vm_dump: str, want: dict[str, int]) -> None:
    """Restore the dump into a throwaway database of the same cluster and
    compare row counts: proof the generation can actually be restored."""
    scratch = f"agx_verify_{secrets_mod.token_hex(4)}"
    base = " ".join(shlex.quote(a) for a in compose_runner._base_argv(cfg))
    u = compose.HONCHO_DB_USER
    pgx = f"{base} exec -T -u postgres honcho-db"
    script = (
        "set -euo pipefail; "
        f"{pgx} createdb -U {u} {scratch} < /dev/null; "
        f"{pgx} pg_restore -U {u} -d {scratch} --exit-on-error "
        f"--single-transaction < {shlex.quote(vm_dump)}"
    )
    try:
        res = _sh(cfg, script)
        if res.returncode != 0:
            raise RuntimeFailure("the scratch restore of the new backup failed")
        got = _counts(cfg, scratch)
        if got != want:
            raise RuntimeFailure(f"the scratch restore differs from the dump ({got} vs {want})")
    finally:
        _sh(cfg, f"{pgx} dropdb -U {u} --if-exists {scratch} < /dev/null")


def _fsync_file(path: Path) -> None:
    with path.open("rb") as f:
        os.fsync(f.fileno())


def backup(
    *,
    kind: str = "manual",
    config_path: Path = cfg_mod.DEFAULT_CONFIG_PATH,
    emit: bool = True,
) -> dict[str, Any]:
    cfg = cfg_mod.load(config_path)
    _check_supported(cfg)
    with compose.acquire_lock(cfg.paths.host_data_dir):
        recover_pending(cfg)
        _refuse_pending(cfg, allow=UP_OP)  # never next to a half-done destroy
        payload = backup_locked(cfg, kind=kind)
    if emit:
        ui.emit(
            payload,
            human=f"honcho: backup {payload['generation']} ({payload['size']} bytes, verified)",
        )
    return payload


def backup_locked(cfg: AgentsConfig, *, kind: str, scratch: bool = False) -> dict[str, Any]:
    """One verified generation. Caller holds ``.agents.lock``. If the stack is
    down, only the database is started for the dump and stopped again.

    Commit order: dump verified in the VM → copied → checksum → dump fsynced
    → manifest (fsynced) → directory renamed from ``.<gen>.partial`` →
    parent fsynced. Only a directory with a manifest is a generation."""
    if kind not in ("routine", "manual", "pre-upgrade", "pre-destroy"):
        raise UserError(f"unknown backup kind {kind!r}")
    _check_supported(cfg)
    state = read_state(cfg)
    if not state.get("initialized"):
        raise UserError("Honcho has no initialised database to back up")
    _sweep_partials(cfg)
    secrets = read_secrets(cfg)
    gen = _new_gen()
    journal = Journal.begin(
        cfg.paths.host_data_dir,
        BACKUP_OP,
        cfg.vm.name,
        ["dumped", "committed"],
        meta={"gen": gen, "kind": kind},
    )
    started_db = False
    partial = backups_dir(cfg) / f".{gen}.partial"
    staging = compose.host_staging_dir(cfg) / f"honcho-{gen}.dump"
    try:
        if not _db_running(cfg):
            _start_db_guarded(cfg, state)
            started_db = True
        else:
            _check_compose_bind(cfg, state)
            known = (state.get("cluster") or {}).get("system_identifier")
            if known and _system_identifier(cfg) != known:
                raise UserError(
                    "the running honcho-db is not the database this deployment recorded; "
                    "refusing to back it up as such. Run `agx honcho up`."
                )
        report = schema_report(cfg)  # the revision the database has, not the state's
        vm_dump, digest, size, counts = _dump_in_vm(cfg, gen)
        try:
            if scratch:
                _scratch_restore(cfg, vm_dump, counts)
            journal.advance("dumped")
            _need(
                mp.transfer_from_vm(cfg.vm.name, vm_dump, staging), "copying the dump to the host"
            )
        finally:
            _sh(cfg, f"rm -rf {shlex.quote(_vm_tmp(gen))}")
        staging.chmod(0o600)
        if hashlib.sha256(staging.read_bytes()).hexdigest() != digest:
            raise RuntimeFailure("the dump changed in transit (checksum mismatch)")
        secretfile.ensure_private_dir(backups_dir(cfg))  # dumps hold every memory
        secretfile.ensure_private_dir(partial)
        final_dump = partial / "honcho.dump"
        staging.replace(final_dump)
        _fsync_file(final_dump)
        manifest = {
            "gen": gen,
            "kind": kind,
            "created_at": datetime.now(UTC).isoformat(),
            "deployment_id": secrets.get("deployment_id"),
            "images": state.get("images"),
            "cluster": state.get("cluster"),
            "schema_revision": report["revision"],
            "embedding": state.get("embedding"),
            "sha256": digest,
            "size": size,
            "counts": counts,
            "scratch_restored": scratch,
        }
        secretfile.write_private_json(partial / "manifest.json", manifest)
        partial.rename(backups_dir(cfg) / gen)
        secretfile._fsync_dir(backups_dir(cfg))
        journal.advance("committed")
    except BaseException:
        # nothing half-written may look like a generation or block later commands
        staging.unlink(missing_ok=True)
        _remove_tree(partial)
        journal.complete()
        raise
    finally:
        if started_db:
            _compose(cfg, "stop", "honcho-db")
    journal.complete()
    _prune_generations(cfg)
    return {
        "generation": gen,
        "kind": kind,
        "size": size,
        "counts": counts,
        "schema_revision": report["revision"],
        "verified": True,
        "scratch_restored": scratch,
        "path": str(backups_dir(cfg) / gen),
    }


def _protected_generations(cfg: AgentsConfig) -> set[str]:
    """Generations something still points at: a pending journal, a failed
    upgrade's restore point, an upgrade in progress."""
    out = {str(j.meta["gen"]) for j in honcho_journals(cfg) if j.meta.get("gen")}
    state = read_state(cfg)
    for key in ("failed_upgrade", "upgrading"):
        gen = (state.get(key) or {}).get("generation")
        if gen:
            out.add(str(gen))
    return out


def _prune_generations(cfg: AgentsConfig) -> None:
    """Keep the newest ``keep_backups`` routine generations; never touch other
    kinds or a protected generation."""
    keep = cfg.honcho.keep_backups
    protected = _protected_generations(cfg)
    routine = [g for g in list_generations(cfg) if g.get("kind") == "routine"]
    for g in routine[:-keep] if len(routine) > keep else []:
        name = str(g["gen"])
        if name not in protected:
            _remove_tree(backups_dir(cfg) / name)


# ---------------------------------------------------------------- restore

RESTORE_OP: Final = "honcho-restore"


def restore(
    *,
    generation: str,
    yes: bool = False,
    config_path: Path = cfg_mod.DEFAULT_CONFIG_PATH,
) -> dict[str, Any]:
    """Restore a generation into a NEW cluster directory.

    The candidate is restored and verified in a throwaway container
    (``docker run --network none``) while the current stack keeps running
    untouched. Only then: stop the stack, write the state file (the commit
    point), and start everything through ``up``. Interrupted before the
    commit, nothing changed (see :func:`recover_pending`)."""
    cfg = cfg_mod.load(config_path)
    _check_supported(cfg)
    with compose.acquire_lock(cfg.paths.host_data_dir):
        recover_pending(cfg)
        _refuse_pending(cfg, allow=UP_OP)  # a restore supersedes an interrupted up
        _refuse_memory_pending(cfg)
        man, dump = load_generation(cfg, generation)
        state = read_state(cfg)
        _preflight(cfg, state, allow_failed_upgrade=True)
        secrets = read_secrets(cfg)
        if man.get("deployment_id") != secrets.get("deployment_id"):
            raise UserError(
                "this backup belongs to a different Honcho deployment (its signing secret and "
                "database password differ); restore honcho/secrets.json from your host backup first"
            )
        if man.get("embedding") != _embedding_identity(cfg):
            raise UserError(
                "the backup's embedding model differs from [honcho.embedding]; refusing"
            )
        images = {
            r: compose.validate_honcho_pin(r, ref) for r, ref in (man.get("images") or {}).items()
        }
        if set(images) != {"app", "db"} or not isinstance(man.get("counts"), dict):
            raise UserError(f"the manifest of {man['gen']} is incomplete")
        agents = _connected_agents(cfg)
        rewind = (
            f" The memories of {', '.join(agents)} go back to that point too." if agents else ""
        )
        if not yes and not ui.confirm(
            f"Replace Honcho's database with backup {man['gen']} from {man['created_at']}? "
            f"The current database directory is kept (not deleted).{rewind}",
        ):
            raise UserError("aborted")
        new_cluster = new_cluster_dir()
        container = f"agx-honcho-restore-{secrets_mod.token_hex(4)}"
        old = (state.get("cluster") or {}).get("dir")
        journal = Journal.begin(
            cfg.paths.host_data_dir,
            RESTORE_OP,
            cfg.vm.name,
            ["verified", "committed"],
            meta={
                "gen": man["gen"],
                "old_cluster": old,
                "new_cluster": new_cluster,
                "container": container,
            },
        )
        try:
            ident = _restore_candidate(cfg, man, dump, images, new_cluster, container, secrets)
            journal.advance("verified")
            ui.progress("honcho: switching to the restored database ...")
            defined = _defined_services(cfg)
            if defined:  # none after a destroy: compose refuses unknown services
                _need(_compose(cfg, "stop", *defined), "stopping the Honcho stack")
        except BaseException:
            _vm(cfg, "docker", "rm", "-f", container)
            _abandon_cluster(cfg, read_state(cfg), new_cluster)
            journal.complete()
            raise
        retired = list(state.get("retired_clusters") or [])
        if old and old not in retired:
            retired.append(old)
        state.update(
            {
                "images": images,
                "cluster": {"dir": new_cluster, **ident},
                "schema_revision": man["schema_revision"],
                "initialized": True,
                "embedding": _embedding_identity(cfg),
                "retired_clusters": retired,
                "stopped": False,
            }
        )
        state.pop("failed_upgrade", None)
        state.pop("upgrading", None)
        write_state(cfg, state)  # the commit point
        journal.advance("committed")
        _complete_up_journals(cfg)  # superseded: the next up starts from the new state
        journal.complete()
        try:
            payload = up_locked(cfg, lock_held=True)
        except Exception as e:
            raise RuntimeFailure(
                f"restored {man['gen']} into honcho/postgres/{new_cluster}, but starting Honcho "
                f"failed: {e}. Fix the cause and run `agx honcho up`; the previous directory "
                f"{old} is kept."
            ) from e
    result = {"restored": man["gen"], "cluster": new_cluster, "previous_cluster": old, **payload}
    ui.emit(
        result,
        human=f"honcho: restored {man['gen']} into honcho/postgres/{new_cluster}"
        + (f"; the previous directory {old} is kept" if old else ""),
    )
    return result


def _restore_candidate(
    cfg: AgentsConfig,
    man: dict[str, Any],
    dump: Path,
    images: dict[str, str],
    cluster: str,
    container: str,
    secrets: dict[str, Any],
) -> dict[str, str]:
    """Restore ``dump`` into a fresh cluster in a throwaway container, verify
    it (schema revision, vector dims, row counts) and shut it down cleanly.
    Returns the new cluster's identity."""
    if not _share_mounted(cfg):
        raise RuntimeFailure(f"{cfg.paths.vm_agents_root} is not mounted in the VM")
    pg = postgres_dir(cfg)
    secretfile.ensure_private_dir(stack_dir(cfg))
    pg.mkdir(mode=0o700, exist_ok=True)
    _tag_cache_dir(pg)
    (pg / cluster).mkdir(mode=0o700)
    _await_vm_dir(cfg, pg / cluster)
    files = _write_generation(cfg, render_generation(cfg, secrets))
    ui.progress(f"honcho: restoring {man['gen']} into a new database ...")
    _need(
        _vm(
            cfg,
            "docker",
            "run",
            "-d",
            "--name",
            container,
            "--network",
            "none",
            "--label",
            "agx.honcho=restore-candidate",
            "--env-file",
            _vm_path(cfg, stack_dir(cfg) / files["db_env"]),
            "--mount",
            _mount_arg(_vm_path(cfg, pg / cluster), "/var/lib/postgresql/data"),
            images["db"],
        ),
        "starting the restore container",
    )
    _wait_container_ready(cfg, container)
    tmp = _vm_tmp(man["gen"])
    try:
        _need(_sh(cfg, f"umask 077; mkdir -m 700 -p {shlex.quote(tmp)}"), "preparing the restore")
        _need(
            mp.transfer_to_vm(dump, cfg.vm.name, f"{tmp}/honcho.dump"),
            "copying the dump to the VM",
        )
        _need(
            _sh(
                cfg,
                "set -euo pipefail; "
                f"docker exec -i -u postgres {shlex.quote(container)} pg_restore "
                f"-U {compose.HONCHO_DB_USER} -d {compose.HONCHO_DB_NAME} --exit-on-error "
                f"--single-transaction < {shlex.quote(tmp + '/honcho.dump')}",
            ),
            "pg_restore",
        )
    finally:
        _sh(cfg, f"rm -rf {shlex.quote(tmp)}")
    report = schema_report(cfg, container=container)
    dims = cfg.honcho.embedding.dims
    if report["dims"] != [dims, dims] or report["revision"] != man.get("schema_revision"):
        raise RuntimeFailure(f"the restored schema is not as recorded ({report})")
    got = _counts(cfg, container=container)
    if got != man["counts"]:
        raise RuntimeFailure(f"the restored row counts differ from the backup ({got})")
    ident = {
        "system_identifier": _system_identifier(cfg, container=container),
        "pg_major": _pg_major(cfg, container=container),
    }
    _need(_vm(cfg, "docker", "stop", "-t", "120", container), "stopping the restore container")
    _need(_vm(cfg, "docker", "rm", container), "removing the restore container")
    return ident


def _mount_arg(source: str, target: str) -> str:
    """``--mount`` value; Docker parses it as CSV, so a path with a comma or a
    quote must be a quoted field."""

    def field(key: str, value: str) -> str:
        kv = f"{key}={value}"
        return '"' + kv.replace('"', '""') + '"' if any(c in kv for c in ',"') else kv

    return f"type=bind,{field('source', source)},{field('target', target)}"


def _wait_container_ready(cfg: AgentsConfig, container: str) -> None:
    """Postgres in ``container`` accepts TCP connections. TCP, not the socket:
    during first initialisation the image runs a socket-only temporary server
    that ``pg_isready`` would already report as ready."""
    deadline = time.monotonic() + _HEALTH_TIMEOUT_S
    while True:
        res = _vm(
            cfg,
            "docker",
            "exec",
            container,
            "pg_isready",
            "-h",
            "127.0.0.1",
            "-U",
            compose.HONCHO_DB_USER,
            "-d",
            compose.HONCHO_DB_NAME,
        )
        if res.returncode == 0:
            return
        running = _vm(cfg, "docker", "inspect", "-f", "{{.State.Running}}", container)
        if (running.stdout or "").strip() != "true" or time.monotonic() >= deadline:
            logs = _vm(cfg, "docker", "logs", "--tail", "5", container)
            tail = redact((logs.stderr or logs.stdout or "").strip()).splitlines()[-3:]
            raise RuntimeFailure(
                f"the restore database did not come up: {' | '.join(tail) or 'no output'}"
            )
        time.sleep(_HEALTH_INTERVAL_S)


# ---------------------------------------------------------------- upgrade

UPGRADE_OP: Final = "honcho-upgrade"


def upgrade(
    *,
    tag: str | None = None,
    config_path: Path = cfg_mod.DEFAULT_CONFIG_PATH,
) -> dict[str, Any]:
    """Quiesce → verified pre-upgrade dump (+ scratch restore) → migrate with the
    new image → probes → commit. On failure the stack stays stopped and the
    exact `honcho restore <generation>` is reported (no automatic restore in v1).

    The state file carries an ``upgrading`` marker from just before the
    migration until the commit; an interruption anywhere in between (Ctrl-C,
    SIGKILL) ends up as ``failed_upgrade`` (here or in
    :func:`recover_pending`). A failed upgrade may be retried forward (to the
    same or a newer version); the first failure's backup stays the restore
    point."""
    cfg = cfg_mod.load(config_path)
    _check_supported(cfg)
    if tag is not None:
        cfg.honcho.image_tag = cfg_mod.HonchoConfig(image_tag=tag).image_tag
    with compose.acquire_lock(cfg.paths.host_data_dir):
        recover_pending(cfg)
        state = read_state(cfg)
        if not state.get("initialized"):
            raise UserError("Honcho is not initialised; run `agx honcho up`")
        _preflight(cfg, state, allow_failed_upgrade=True)
        _refuse_pending(cfg)
        _refuse_memory_pending(cfg)
        failed = state.get("failed_upgrade")
        old = _validated_images(state)
        if old is None:
            raise UserError("the Honcho state file has no image pins; run `agx honcho up`")
        new_app = _resolve_pin(cfg, "app", f"{compose.HONCHO_IMAGE_BASE}:{cfg.honcho.image_tag}")
        if new_app == old["app"]:
            if failed:
                raise UserError(
                    "this is the version the failed upgrade started from, and the database may "
                    "already be partly migrated past it. Restore the pre-upgrade backup instead: "
                    f"`agx honcho restore {failed['generation']}`"
                )
            payload: dict[str, Any] = {"upgraded": False, "images": old}
            ui.emit(payload, human=f"honcho: already at {cfg.honcho.image_tag}")
            return payload
        new = {"app": new_app, "db": old["db"]}
        journal = Journal.begin(
            cfg.paths.host_data_dir,
            UPGRADE_OP,
            cfg.vm.name,
            ["quiesced", "backed_up", "migrating", "committed"],
            meta={"old_images": old, "new_images": new},
        )
        gen: str | None = None
        committed = False
        try:
            ui.progress("honcho: stopping api and deriver ...")
            _need(_compose(cfg, "stop", "honcho-api", "honcho-deriver"), "stopping api/deriver")
            if not _db_running(cfg):  # also stopped after `down`; migrations need it
                _start_db_guarded(cfg, state)
            journal.advance("quiesced")
            ui.progress("honcho: verified pre-upgrade backup (with a scratch restore) ...")
            gen = backup_locked(cfg, kind="pre-upgrade", scratch=True)["generation"]
            journal.meta["gen"] = gen
            journal.advance("backed_up")
            # the new fragments mount the tokenizer cache; a deployment from before
            # the cache existed must get it before any container of the new image runs
            ensure_tokenizer_cache(cfg, new["app"])
            state = read_state(cfg)
            state["upgrading"] = {"generation": gen, "old_images": old, "new_images": new}
            write_state(cfg, state)
            journal.advance("migrating")
            secrets = read_secrets(cfg)
            files = _write_generation(cfg, render_generation(cfg, secrets))
            doc = compose.read_compose_doc(cfg)
            compose.set_honcho_blocks(
                doc,
                compose.honcho_service_fragments(
                    images=new,
                    cluster_dir=state["cluster"]["dir"],
                    config_file=files["config"],
                    api_env_file=files["api_env"],
                    db_env_file=files["db_env"],
                    pids_limit=cfg.defaults.agent_pids_limit,
                ),
            )
            compose.write_compose_atomically(cfg, doc)
            _check_override(cfg)
            report = _migrate_and_check(cfg, fresh=False)
            state.update(
                {
                    "images": new,
                    "pins_tag": cfg.honcho.image_tag,
                    "schema_revision": report["revision"],
                    "files": files,
                }
            )
            write_state(cfg, state)
            up_journal = _up_journal(cfg)
            payload = _run_up(cfg, read_state(cfg), up_journal, start_api=False)
            _check_in_checker(cfg, new["app"], files)
            state = read_state(cfg)
            state.pop("upgrading", None)
            state.pop("failed_upgrade", None)
            write_state(cfg, state)  # the commit point: nothing reached a client before it
            committed = True
            journal.advance("committed")
        except BaseException as e:
            if committed:  # only the journal bookkeeping failed; the upgrade stands
                journal.complete()
                try:
                    _start_api(cfg, up_journal)
                except Exception as start_err:
                    ui.warn(
                        f"honcho: upgraded, but the api did not start ({start_err}); "
                        "run `agx honcho up`"
                    )
                raise
            stopped = _compose(cfg, "stop", "honcho-api", "honcho-deriver").returncode == 0
            state = read_state(cfg)
            migrating = bool(state.get("upgrading"))
            if not stopped:
                # keep the journals: the next agx honcho command stops them first
                ui.warn("honcho: could not stop api/deriver; the next agx honcho command will")
            else:
                if migrating:
                    _mark_upgrade_failed(cfg, state)
                _complete_up_journals(cfg)
                journal.complete()
            if not isinstance(e, Exception):
                raise
            if migrating:
                restore_gen = (read_state(cfg).get("failed_upgrade") or {}).get(
                    "generation", (state.get("upgrading") or {}).get("generation")
                )
                raise RuntimeFailure(
                    f"Honcho upgrade to {cfg.honcho.image_tag} failed ({e}). The api and deriver "
                    "are stopped; the database may be partly migrated. Restore the verified "
                    f"pre-upgrade backup with `agx honcho restore {restore_gen}`, or retry the "
                    "upgrade once the cause is fixed."
                ) from e
            raise RuntimeFailure(
                f"Honcho upgrade to {cfg.honcho.image_tag} failed before migrating ({e}); the "
                "database is unchanged. The api and deriver are stopped: `agx honcho up` starts "
                "them again."
            ) from e
        journal.complete()
        try:
            _start_api(cfg, up_journal)
        except Exception as e:
            raise RuntimeFailure(
                f"Honcho is upgraded to {cfg.honcho.image_tag}, but its api did not start ({e}). "
                "Fix the cause and run `agx honcho up`."
            ) from e
    cfg_saved = cfg_mod.load(config_path)
    if cfg_saved.honcho.image_tag != cfg.honcho.image_tag:
        cfg_saved.honcho.image_tag = cfg.honcho.image_tag
        cfg_mod.save(cfg_saved, config_path)
    result = {
        "upgraded": True,
        "from": old,
        "to": new,
        "pre_upgrade_backup": gen,
        **payload,
    }
    ui.emit(
        result,
        human=f"honcho: upgraded to {cfg.honcho.image_tag} (pre-upgrade backup {gen})",
    )
    return result


# ---------------------------------------------------------------- destroy

DESTROY_OP: Final = "honcho-destroy"


def destroy(
    *,
    yes: bool = False,
    no_backup: bool = False,
    purge: bool = False,
    force: bool = False,
    config_path: Path = cfg_mod.DEFAULT_CONFIG_PATH,
) -> dict[str, Any]:
    """Remove the stack and its database directories. A verified final backup
    is taken first (also with --yes) unless --no-backup. Secrets and backup
    generations stay unless --purge (backups are never deleted by agx).
    An interrupted destroy resumes with the options it started with."""
    cfg = cfg_mod.load(config_path)
    _check_supported(cfg)
    with compose.acquire_lock(cfg.paths.host_data_dir):
        recover_pending(cfg)
        _refuse_pending(cfg, allow=(DESTROY_OP, UP_OP))
        journal = next((j for j in honcho_journals(cfg) if j.op == DESTROY_OP), None)
        state = read_state(cfg)
        if journal is not None:
            purge = bool(journal.meta.get("purge"))
            no_backup = bool(journal.meta.get("no_backup"))
            ui.progress("honcho: resuming the interrupted destroy ...")
        else:
            clusters = _cluster_dirs(cfg)
            if not state and not is_installed(cfg) and not clusters:
                raise UserError("Honcho is not installed")
            if not state and not no_backup:
                raise UserError(
                    f"{STATE_FILE} is missing, so agx can't identify (or back up) the database in "
                    "honcho/postgres/. Restore the file from your host backup, or pass "
                    "--no-backup to delete it without a backup."
                )
            _check_override(cfg)
            # half-way through an agent's wiring: destroying the server under it
            # would strand the agent's journal
            _refuse_memory_pending(cfg)
            try:
                agents = _connected_agents(cfg)
            except UserError:
                if not force:
                    raise
                agents = []  # --force: an unreadable registry doesn't block the destroy
            if agents and not force:
                raise UserError(
                    f"agents are still connected to Honcho: {', '.join(agents)}. Run `agx memory "
                    "disable <agent>` for each first, or pass --force (their keys stay valid "
                    "while honcho/secrets.json stays, so a later `agx honcho up` lets them write "
                    "again, into empty workspaces)."
                )
            what = "the Honcho stack and its database directories"
            if no_backup:
                what += ", WITHOUT a final backup"
            if purge:
                what += (
                    ", plus honcho/secrets.json. Without that file none of the backups in "
                    "backups/honcho/ can be restored any more (they stay on disk)"
                )
            if not yes and not ui.confirm(f"Destroy {what}?"):
                raise UserError("aborted")
            journal = Journal.begin(
                cfg.paths.host_data_dir,
                DESTROY_OP,
                cfg.vm.name,
                ["backed_up", "removed", "deleted"],
                meta={"purge": purge, "no_backup": no_backup},
            )
        if not journal.is_phase_done("backed_up"):
            if state.get("initialized") and not no_backup:
                # quiesced, or the "final" backup could miss later acknowledged writes
                _need(
                    _compose(cfg, "stop", "honcho-api", "honcho-deriver"),
                    "stopping api/deriver before the final backup",
                )
                journal.meta["gen"] = backup_locked(cfg, kind="pre-destroy", scratch=True)[
                    "generation"
                ]
            journal.advance("backed_up")
        if not journal.is_phase_done("removed"):
            defined = _defined_services(cfg)
            if defined:
                _need(_compose(cfg, "rm", "-f", "-s", *defined), "removing the Honcho containers")
            doc = compose.read_compose_doc(cfg)
            compose.remove_honcho_blocks(doc)
            compose.write_compose_atomically(cfg, doc)
            journal.advance("removed")
        _delete_postgres_dir(cfg)
        for pattern in ("config-*.toml", "api-*.env", "db-*.env"):
            for p in stack_dir(cfg).glob(pattern):
                p.unlink(missing_ok=True)
        shutil.rmtree(tokenizer_dir(cfg), ignore_errors=True)  # public files, host-owned
        _remove_runtime_network(cfg)
        if purge:
            _secrets_path(cfg).unlink(missing_ok=True)
            if stack_dir(cfg).is_dir() and not any(stack_dir(cfg).iterdir()):
                stack_dir(cfg).rmdir()
        _state_path(cfg).unlink(missing_ok=True)
        journal.advance("deleted")
        journal.complete()
        _complete_up_journals(cfg)
        final = journal.meta.get("gen")
    payload = {"destroyed": True, "final_backup": final, "secrets_kept": not purge}
    ui.emit(payload, human="honcho: destroyed" + (f" (final backup {final})" if final else ""))
    return payload


def _cluster_dirs(cfg: AgentsConfig) -> list[str]:
    pg = postgres_dir(cfg)
    return sorted(p.name for p in pg.glob("c-*")) if pg.is_dir() else []


def _remove_runtime_network(cfg: AgentsConfig) -> None:
    """``compose rm`` leaves networks behind: remove the Docker network compose
    created for the internal key (matched by its compose label), unless
    something is still attached to it."""
    res = _vm(
        cfg,
        "docker",
        "network",
        "ls",
        "-q",
        "--filter",
        f"label=com.docker.compose.network={compose.HONCHO_NETWORK}",
    )
    for net_id in (res.stdout or "").split():
        attached = _vm(
            cfg, "docker", "network", "inspect", net_id, "--format", "{{len .Containers}}"
        )
        if (attached.stdout or "").strip() == "0":
            _vm(cfg, "docker", "network", "rm", net_id)
        else:
            ui.warn(f"Docker network {net_id} still has containers attached; left in place")


def _delete_postgres_dir(cfg: AgentsConfig, path: Path | None = None) -> None:
    """VM-side ``sudo rm`` of ``honcho/postgres`` or one cluster in it
    (subuid-owned), with the same safety checks as an agent's data dir."""
    path = path or postgres_dir(cfg)
    target = _vm_path(cfg, path)
    if not _share_mounted(cfg):
        raise RuntimeFailure("the data dir is not mounted in the VM; refusing to delete")
    mounts = _vm(cfg, "findmnt", "-rno", "TARGET")
    nested = [
        ln
        for ln in (mounts.stdout or "").splitlines()
        if ln == target or ln.startswith(target + "/")
    ]
    if nested:
        raise RuntimeFailure(f"mounts are active beneath {target}: {', '.join(nested)}")
    _need(
        _vm(cfg, "sudo", "rm", "-rf", "--one-file-system", "--preserve-root=all", "--", target),
        f"deleting {target}",
    )
    if path.exists():
        raise RuntimeFailure(f"{path} still exists after the delete")


# ---------------------------------------------------------------- lifecycle hooks (vm / rollback)

SNAPSHOT_RECORD: Final = ".honcho-snapshots.json"


def _snapshot_record_path(cfg: AgentsConfig) -> Path:
    return cfg.paths.host_data_dir / SNAPSHOT_RECORD


def record_snapshot(cfg: AgentsConfig, snapshot: str) -> None:
    """Called by ``vm.take_snapshot``: remember which Honcho images and
    cluster a VM snapshot carries (its Docker state holds the containers)."""
    state = read_state(cfg)
    if not state.get("initialized"):
        return
    path = _snapshot_record_path(cfg)
    record = secretfile.read_private_json(path) or {}
    record[snapshot] = {
        "images": state.get("images"),
        "cluster": (state.get("cluster") or {}).get("dir"),
    }
    secretfile.write_private_json(path, record)


def check_snapshot_restore(cfg: AgentsConfig, snapshot: str) -> None:
    """Before a VM snapshot restore stops anything: refuse when the snapshot's
    Docker state could start Honcho containers that don't match the current
    database (other images = possibly another schema, or another cluster)."""
    state = read_state(cfg)
    if not state.get("initialized"):
        return
    failed = state.get("failed_upgrade")
    if failed:
        raise UserError(
            f"refusing to restore VM snapshot {snapshot!r}: the last Honcho upgrade failed and its "
            "database may be partly migrated, so any snapshot could start Honcho on it. Restore "
            f"Honcho first: `agx honcho restore {failed['generation']}`."
        )
    from agx_cli.memory import honcho as memory_honcho

    busy = [
        f"agx honcho {j.op.removeprefix('honcho-')}"
        for j in honcho_journals(cfg)
        if j.op != BACKUP_OP
    ] + [
        f"agx memory {'enable honcho' if j.op == memory_honcho.ENABLE_OP else 'disable'} {j.name}"
        for j in memory_honcho.memory_journals(cfg)
    ]
    if busy:
        raise UserError(
            f"refusing to restore VM snapshot {snapshot!r}: an interrupted `{busy[0]}` is "
            "pending; run it again first."
        )
    rec = (secretfile.read_private_json(_snapshot_record_path(cfg)) or {}).get(snapshot)
    current = {"images": state.get("images"), "cluster": (state.get("cluster") or {}).get("dir")}
    if rec != current:
        why = (
            "it was taken before Honcho was installed or by another tool"
            if rec is None
            else "Honcho's images or database have changed since"
        )
        raise UserError(
            f"refusing to restore VM snapshot {snapshot!r}: {why}, so the restored VM could start "
            "Honcho containers that don't match the current database. Roll the agent back "
            "without it (`agx rollback <name> --no-vm-snapshot`), or `agx honcho destroy` first."
        )


def after_snapshot_restore(cfg: AgentsConfig, *, lock_held: bool) -> None:
    """After a VM snapshot restore: recreate Honcho from the current compose and
    env (the snapshot's containers were created with the env of that time),
    through the normal checks — or keep it stopped after a recorded `down`."""
    state = read_state(cfg)
    if not state.get("initialized"):
        return
    if state.get("stopped"):
        _compose(cfg, "stop", *compose.HONCHO_SERVICES)
        return
    ui.progress("honcho: recreating the stack after the snapshot restore ...")
    try:
        up_locked(cfg, lock_held=lock_held)
    except Exception as e:
        # the VM restore itself succeeded; don't turn it into a failure
        ui.warn(f"honcho did not come back after the snapshot restore ({e}); run `agx honcho up`")


def current_blocks(doc: Any) -> dict[str, Any]:
    """The honcho services + internal network of ``doc`` (empty if none)."""
    services = doc.get("services") or {}
    blocks = {name: services[name] for name in compose.HONCHO_SERVICES if name in services}
    net = (doc.get("networks") or {}).get(compose.HONCHO_NETWORK)
    return {"services": blocks, "network": net}


def merge_blocks(doc: Any, blocks: dict[str, Any]) -> None:
    """Replace whatever honcho state ``doc`` has with ``blocks``."""
    compose.remove_honcho_blocks(doc)
    if blocks["services"]:
        compose.set_honcho_blocks(doc, blocks["services"])


# ---------------------------------------------------------------- doctor


def doctor_rows(cfg: AgentsConfig) -> list[tuple[str, str, str]]:
    """Rows for ``agx doctor``: ``(check, ok|warn, detail)``. All ``warn``, never
    ``fail``: a Honcho problem must not roll back an unrelated agent upgrade
    (upgrade gates on doctor). Opt-in: nothing when Honcho isn't installed.
    Details are field names and counts only, never log text."""
    try:
        state = read_state(cfg)
    except UserError as e:
        return [("honcho_running", "warn", f"state file unreadable: {e}")]
    if not state and not is_installed(cfg):
        return []
    rows: list[tuple[str, str, str]] = []
    failed = state.get("failed_upgrade")
    try:
        journal = pending_journal(cfg)
    except UserError as e:
        return [("honcho_journal", "warn", str(e))]
    if failed:
        rows.append(
            (
                "honcho_journal",
                "warn",
                f"last upgrade failed; run `agx honcho restore {failed['generation']}`",
            )
        )
    elif journal is not None:
        rows.append(
            (
                "honcho_journal",
                "warn",
                f"interrupted {journal.op} since {journal.started_at:%Y-%m-%d %H:%M}Z; re-run it",
            )
        )
    rps = _compose(cfg, "ps", "--all", "--format", "json", *compose.HONCHO_SERVICES)
    rows_ps = {str(r.get("Service")): r for r in _ps_rows(rps.stdout or "")}
    if state.get("stopped"):
        rows.append(("honcho_running", "ok", "stopped with `agx honcho down`"))
    else:
        bad = []
        for svc in compose.HONCHO_SERVICES:
            r = rows_ps.get(svc) or {}
            st, health = str(r.get("State") or "absent"), str(r.get("Health") or "")
            if st != "running" or health not in ("", "healthy"):
                bad.append(f"{svc}={st}{'/' + health if health else ''}")
        if not bad and api_reachable_for_agents(cfg) is False:
            bad.append("honcho-api not reachable as `honcho-api` on the agents' network")
        rows.append(
            (
                "honcho_running",
                "warn" if bad else "ok",
                ("not running: " + ", ".join(bad) + " (`agx honcho up`)") if bad else "running",
            )
        )
        if not bad:
            problems = probe(cfg, "honcho-api")
            rows.append(
                (
                    "honcho_config",
                    "warn" if problems else "ok",
                    f"{len(problems)} difference(s), e.g. {problems[0]}"
                    if problems
                    else "matches [honcho]",
                )
            )
    if state.get("initialized"):
        gens = list_generations(cfg)
        if not gens:
            rows.append(
                (
                    "honcho_backup",
                    "warn",
                    "no backup yet (`agx honcho backup`; keep `agx export-cron` on)",
                )
            )
        else:
            last = datetime.fromisoformat(str(gens[-1]["created_at"]))
            age_h = (datetime.now(UTC) - last).total_seconds() / 3600
            limit = cfg.honcho.backup_max_age_hours
            rows.append(
                (
                    "honcho_backup",
                    "warn" if age_h > limit else "ok",
                    f"newest {gens[-1]['gen']} is {age_h:.0f} h old"
                    + (f" (> {limit} h; is `agx export-cron` installed?)" if age_h > limit else ""),
                )
            )
    return rows
