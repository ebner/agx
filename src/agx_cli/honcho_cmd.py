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
  ``destroy`` write a phase journal (op ``honcho-*``, name = VM name);
  a re-run resumes, and re-checks the live state instead of trusting the
  recorded phase.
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
import re
import secrets as secrets_mod
import shlex
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from agx_cli import compose, compose_runner, honcho_render, mp, secretfile, ui
from agx_cli import config as cfg_mod
from agx_cli.config import AgentsConfig
from agx_cli.errors import RuntimeFailure, UserError
from agx_cli.journal import Journal

STATE_FILE: Final = ".honcho-state.json"
STACK_DIR: Final = "honcho"
POSTGRES_DIR: Final = "postgres"
SECRETS_FILE: Final = "secrets.json"
DB_FLOATING_REF: Final = "pgvector/pgvector:pg15"
API_URL_IN_VM: Final = "http://honcho-api:8000"
STATE_VERSION: Final = 1

UP_OP: Final = "honcho-up"
UP_PHASES: Final = ["pins", "secrets", "rendered", "storage", "db", "schema", "api", "deriver"]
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
    """True when the state file exists or the compose file carries honcho
    services (a lost state file is still an installation)."""
    if _state_path(cfg).exists():
        return True
    try:
        services = compose.read_compose_doc(cfg).get("services") or {}
    except (RuntimeFailure, UserError):
        return False
    return any(s in services for s in compose.HONCHO_SERVICES)


def pending_journal(cfg: AgentsConfig) -> Journal | None:
    for op in _JOURNAL_OPS:
        j = Journal.find_resumable(cfg.paths.host_data_dir, op, cfg.vm.name)
        if j is not None:
            return j
    return None


# ---------------------------------------------------------------- secrets


def read_secrets(cfg: AgentsConfig) -> dict[str, Any]:
    data = secretfile.read_private_json(_secrets_path(cfg))
    return data or {}


def write_secrets(cfg: AgentsConfig, data: dict[str, Any]) -> None:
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


def _sh(cfg: AgentsConfig, script: str) -> mp.MpResult:
    return mp.exec_bash(cfg.vm.name, script, check=False, timeout=3600)


def _need(res: mp.MpResult, what: str) -> mp.MpResult:
    if res.returncode != 0:
        detail = (res.stderr or "").strip().splitlines()[-3:]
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


def _preflight(cfg: AgentsConfig, state: dict[str, Any]) -> None:
    _check_supported(cfg)
    services = compose.read_compose_doc(cfg).get("services") or {}
    if "honcho" in services or (cfg.paths.host_data_dir / "honcho" / ".env").exists():
        raise UserError(
            "an agent named 'honcho' exists; its data dir would collide with the Honcho stack. "
            "Rename it first (`agx rename honcho <new-name>`)."
        )
    conflicts = compose.honcho_override_conflicts(compose.read_override_doc(cfg))
    if conflicts:
        raise UserError(
            "docker-compose.override.yml reaches into the Honcho stack; agx never edits that "
            "file, so remove these entries first:\n  " + "\n  ".join(conflicts)
        )
    failed = state.get("failed_upgrade")
    if failed:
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


def db_sql(cfg: AgentsConfig, sql: str) -> str:
    """Run ``sql`` in honcho-db with the app credentials over TCP. The password
    comes from the container's own env (never argv)."""
    res = _compose_stdin(cfg, sql.encode("utf-8"), "exec", "-T", "honcho-db", "sh", "-c", _PSQL)
    return _need(res, "SQL in honcho-db").stdout or ""


def _system_identifier(cfg: AgentsConfig) -> str:
    res = _need(
        _compose(
            cfg,
            "exec",
            "-T",
            "-u",
            "postgres",
            "honcho-db",
            "pg_controldata",
            "-D",
            "/var/lib/postgresql/data",
        ),
        "pg_controldata",
    )
    m = re.search(r"Database system identifier:\s*(\d+)", res.stdout or "")
    if not m:
        raise RuntimeFailure("could not read the database system identifier")
    return m.group(1)


def _pg_major(cfg: AgentsConfig) -> str:
    return db_sql(cfg, "show server_version_num;").strip()[:2]


def _ensure_extensions(cfg: AgentsConfig) -> None:
    db_sql(
        cfg,
        "create extension if not exists vector; create extension if not exists pg_trgm; "
        "create extension if not exists btree_gin;",
    )


def schema_report(cfg: AgentsConfig) -> dict[str, Any]:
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


_UNAUTH_CHECK: Final = (
    "import urllib.request,urllib.error\n"
    "req=urllib.request.Request('http://127.0.0.1:8000/v3/workspaces',data=b'{\"id\":\"agx-probe\"}',"
    "headers={'Content-Type':'application/json'},method='POST')\n"
    "try:\n urllib.request.urlopen(req,timeout=10);print('AGX_AUTH:open')\n"
    "except urllib.error.HTTPError as e:\n print('AGX_AUTH:%d'%e.code)\n"
)


def _require_auth_enforced(cfg: AgentsConfig) -> None:
    res = _compose_stdin(
        cfg, _UNAUTH_CHECK.encode(), "exec", "-T", "honcho-api", "/app/.venv/bin/python", "-"
    )
    m = re.search(r"AGX_AUTH:(\S+)", res.stdout or "")
    if not m or m.group(1) not in ("401", "403"):
        raise RuntimeFailure(
            "honcho-api accepted (or did not answer) an unauthenticated write; refusing to run "
            "it without authentication"
        )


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
        state = read_state(cfg)
        _preflight(cfg, state)
        other = pending_journal(cfg)
        if other is not None and other.op != UP_OP:
            raise UserError(
                f"an interrupted `{other.op.replace('-', ' ', 1)}` is pending; re-run it first"
            )
        journal = _up_journal(cfg)
        return _run_up(cfg, state, journal)


def _run_up(cfg: AgentsConfig, state: dict[str, Any], journal: Journal) -> dict[str, Any]:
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

    ui.progress("honcho: starting the api ...")
    _need(
        _compose(cfg, "up", "-d", "--force-recreate", "--no-deps", "honcho-api"),
        "starting honcho-api",
    )
    _wait_healthy(cfg, "honcho-api")
    problems = probe(cfg, "honcho-api")
    if problems:
        _compose(cfg, "stop", "honcho-api")
        raise RuntimeFailure(
            "honcho-api resolved a different config than agx rendered:\n  " + "\n  ".join(problems)
        )
    _require_auth_enforced(cfg)
    journal.advance("api")

    ui.progress("honcho: starting the deriver ...")
    _need(
        _compose(cfg, "up", "-d", "--force-recreate", "--no-deps", "honcho-deriver"),
        "starting honcho-deriver",
    )
    _wait_healthy(cfg, "honcho-deriver")
    problems = probe(cfg, "honcho-deriver")
    if problems:
        _compose(cfg, "stop", "honcho-deriver")
        raise RuntimeFailure(
            "honcho-deriver resolved a different config:\n  " + "\n  ".join(problems)
        )
    state["stopped"] = False
    write_state(cfg, state)
    _prune_old_generations(cfg, files)
    journal.advance("deriver")
    journal.complete()
    return {
        "running": True,
        "api_url": API_URL_IN_VM,
        "images": images,
        "cluster": cluster,
        "schema_revision": report["revision"],
        "embedding": state["embedding"],
        "fresh_install": fresh,
    }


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
    journal = pending_journal(cfg)
    payload = {
        "installed": True,
        "initialized": bool(state.get("initialized")),
        "stopped": bool(state.get("stopped")),
        "containers": containers,
        "images": state.get("images") or {},
        "cluster": state.get("cluster") or {},
        "retired_clusters": state.get("retired_clusters") or [],
        "schema_revision": state.get("schema_revision"),
        "embedding": state.get("embedding"),
        "llm_key_stored": bool(secrets.get("llm_key")),
        "last_backup": gens[-1]["gen"] if gens else None,
        "last_backup_at": gens[-1]["created_at"] if gens else None,
        "backups": len(gens),
        "failed_upgrade": state.get("failed_upgrade"),
        "pending_operation": journal.op if journal else None,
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
    res = _compose(cfg, "logs", "--no-color", "--tail", str(tail), *services)
    text = ui.sanitize_terminal(res.stdout or "", keep_sgr=False)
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
    if _prepare_storage(cfg, state) != (state.get("cluster") or {}).get("dir"):
        raise UserError("the Honcho cluster directory does not match the state file")
    _need(_compose(cfg, "up", "-d", "--no-deps", "honcho-db"), "starting honcho-db")
    _wait_healthy(cfg, "honcho-db")
    known = (state.get("cluster") or {}).get("system_identifier")
    if known and _system_identifier(cfg) != known:
        _compose(cfg, "stop", "honcho-db")
        raise UserError("honcho-db holds a different cluster than recorded; stopped it")


def _counts(cfg: AgentsConfig, database: str = compose.HONCHO_DB_NAME) -> dict[str, int]:
    sql = "".join(f"select count(*) from {t};" for t in _COUNT_TABLES)
    res = _compose_stdin(
        cfg,
        sql.encode(),
        "exec",
        "-T",
        "-u",
        "postgres",
        "honcho-db",
        "psql",
        "-U",
        compose.HONCHO_DB_USER,
        "-d",
        database,
        "-v",
        "ON_ERROR_STOP=1",
        "-qAt",
    )
    vals = [
        ln.strip() for ln in (_need(res, "counting rows").stdout or "").splitlines() if ln.strip()
    ]
    if len(vals) != len(_COUNT_TABLES):
        raise RuntimeFailure("unexpected row counts from honcho-db")
    return dict(zip(_COUNT_TABLES, (int(v) for v in vals), strict=True))


def _vm_tmp(gen: str) -> str:
    return f"/var/tmp/agx-honcho-{gen}"


def _dump_in_vm(cfg: AgentsConfig, gen: str) -> tuple[str, str, int]:
    """pg_dump into a private VM-disk temp file and decode it completely.
    Returns (vm dump path, sha256, size)."""
    tmp = _vm_tmp(gen)
    base = " ".join(shlex.quote(a) for a in compose_runner._base_argv(cfg))
    dump = f"{tmp}/honcho.dump"
    script = (
        "set -euo pipefail; umask 077; "
        f"mkdir -m 700 {shlex.quote(tmp)}; "
        f"{base} exec -T -u postgres honcho-db pg_dump -Fc -U {compose.HONCHO_DB_USER} "
        f"-d {compose.HONCHO_DB_NAME} > {shlex.quote(dump)}; "
        f"{base} exec -T -u postgres honcho-db pg_restore -l < {shlex.quote(dump)} > /dev/null; "
        f"{base} exec -T -u postgres honcho-db pg_restore -f /dev/null < {shlex.quote(dump)}; "
        f"sha256sum {shlex.quote(dump)} | cut -d' ' -f1; stat -c %s {shlex.quote(dump)}"
    )
    res = _sh(cfg, script)
    if res.returncode != 0:
        _sh(cfg, f"rm -rf {shlex.quote(tmp)}")
        raise RuntimeFailure(
            "pg_dump or its verification failed: "
            + (" | ".join((res.stderr or "").strip().splitlines()[-3:]) or f"exit {res.returncode}")
        )
    lines = [ln.strip() for ln in (res.stdout or "").splitlines() if ln.strip()]
    if len(lines) < 2 or not re.fullmatch(r"[0-9a-f]{64}", lines[-2]):
        raise RuntimeFailure("could not read the dump checksum")
    return dump, lines[-2], int(lines[-1])


def _scratch_restore(cfg: AgentsConfig, vm_dump: str, want: dict[str, int]) -> None:
    """Restore the dump into a throwaway database of the same cluster and
    compare row counts: proof the generation can actually be restored."""
    scratch = f"agx_verify_{secrets_mod.token_hex(4)}"
    base = " ".join(shlex.quote(a) for a in compose_runner._base_argv(cfg))
    u = compose.HONCHO_DB_USER
    script = (
        "set -euo pipefail; "
        f"{base} exec -T -u postgres honcho-db createdb -U {u} {scratch}; "
        f"{base} exec -T -u postgres honcho-db pg_restore -U {u} -d {scratch} --exit-on-error "
        f"--single-transaction < {shlex.quote(vm_dump)}"
    )
    try:
        res = _sh(cfg, script)
        if res.returncode != 0:
            raise RuntimeFailure("the scratch restore of the new backup failed")
        got = _counts(cfg, scratch)
        if got != want:
            raise RuntimeFailure(f"the scratch restore differs from the database ({got} vs {want})")
    finally:
        _sh(cfg, f"{base} exec -T -u postgres honcho-db dropdb -U {u} --if-exists {scratch}")


def backup(
    *,
    kind: str = "manual",
    config_path: Path = cfg_mod.DEFAULT_CONFIG_PATH,
    emit: bool = True,
) -> dict[str, Any]:
    cfg = cfg_mod.load(config_path)
    with compose.acquire_lock(cfg.paths.host_data_dir):
        payload = backup_locked(cfg, kind=kind)
    if emit:
        ui.emit(
            payload,
            human=f"honcho: backup {payload['generation']} ({payload['size']} bytes, verified)",
        )
    return payload


def backup_locked(cfg: AgentsConfig, *, kind: str, scratch: bool = False) -> dict[str, Any]:
    """One verified generation. Caller holds ``.agents.lock``. If the stack is
    down, only the database is started for the dump and stopped again."""
    if kind not in ("routine", "manual", "pre-upgrade", "pre-destroy"):
        raise UserError(f"unknown backup kind {kind!r}")
    _check_supported(cfg)
    state = read_state(cfg)
    if not state.get("initialized"):
        raise UserError("Honcho has no initialised database to back up")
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
    try:
        if not _db_running(cfg):
            _start_db_guarded(cfg, state)
            started_db = True
        counts = _counts(cfg)
        vm_dump, digest, size = _dump_in_vm(cfg, gen)
        try:
            if scratch:
                _scratch_restore(cfg, vm_dump, counts)
            journal.advance("dumped")
            staging = compose.host_staging_dir(cfg) / f"honcho-{gen}.dump"
            _need(
                mp.transfer_from_vm(cfg.vm.name, vm_dump, staging), "copying the dump to the host"
            )
        finally:
            _sh(cfg, f"rm -rf {shlex.quote(_vm_tmp(gen))}")
        try:
            staging.chmod(0o600)
            if hashlib.sha256(staging.read_bytes()).hexdigest() != digest:
                raise RuntimeFailure("the dump changed in transit (checksum mismatch)")
            secretfile.ensure_private_dir(backups_dir(cfg))  # dumps hold every memory
            secretfile.ensure_private_dir(partial)
            final_dump = partial / "honcho.dump"
            staging.replace(final_dump)
            manifest = {
                "gen": gen,
                "kind": kind,
                "created_at": datetime.now(UTC).isoformat(),
                "deployment_id": secrets.get("deployment_id"),
                "images": state.get("images"),
                "cluster": state.get("cluster"),
                "schema_revision": state.get("schema_revision"),
                "embedding": state.get("embedding"),
                "sha256": digest,
                "size": size,
                "counts": counts,
                "scratch_restored": scratch,
            }
            secretfile.write_private_json(partial / "manifest.json", manifest)
            partial.rename(backups_dir(cfg) / gen)
            secretfile._fsync_dir(backups_dir(cfg))
        finally:
            staging.unlink(missing_ok=True)
        journal.advance("committed")
    except BaseException:
        # nothing half-written may look like a generation or block later commands
        if partial.exists():
            for p in partial.iterdir():
                p.unlink()
            partial.rmdir()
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
        "verified": True,
        "scratch_restored": scratch,
        "path": str(backups_dir(cfg) / gen),
    }


def _prune_generations(cfg: AgentsConfig) -> None:
    """Keep the newest ``keep_backups`` routine generations; never touch other
    kinds or a generation a pending journal names."""
    keep = cfg.honcho.keep_backups
    protected = set()
    j = pending_journal(cfg)
    if j is not None and j.meta.get("gen"):
        protected.add(str(j.meta["gen"]))
    failed = (read_state(cfg).get("failed_upgrade") or {}).get("generation")
    if failed:
        protected.add(str(failed))
    routine = [g for g in list_generations(cfg) if g.get("kind") == "routine"]
    for g in routine[:-keep] if len(routine) > keep else []:
        name = str(g["gen"])
        if name in protected:
            continue
        d = backups_dir(cfg) / name
        for p in d.iterdir():
            p.unlink()
        d.rmdir()


# ---------------------------------------------------------------- restore

RESTORE_OP: Final = "honcho-restore"


def restore(
    *,
    generation: str,
    yes: bool = False,
    config_path: Path = cfg_mod.DEFAULT_CONFIG_PATH,
) -> dict[str, Any]:
    cfg = cfg_mod.load(config_path)
    _check_supported(cfg)
    with compose.acquire_lock(cfg.paths.host_data_dir):
        man, dump = load_generation(cfg, generation)
        state = read_state(cfg)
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
        if set(images) != {"app", "db"}:
            raise UserError("the backup manifest has incomplete image pins")
        if not yes and not ui.confirm(
            f"Replace Honcho's database with backup {man['gen']} from {man['created_at']}? "
            "The current database directory is kept (not deleted).",
        ):
            raise UserError("aborted")
        new_cluster = new_cluster_dir()
        journal = Journal.begin(
            cfg.paths.host_data_dir,
            RESTORE_OP,
            cfg.vm.name,
            ["quiesced", "restored", "committed"],
            meta={
                "gen": man["gen"],
                "old_cluster": (state.get("cluster") or {}).get("dir"),
                "new_cluster": new_cluster,
            },
        )
        ui.progress("honcho: stopping the stack ...")
        _compose(cfg, "stop", *compose.HONCHO_SERVICES)
        _need(_compose(cfg, "rm", "-f", "-s", "honcho-db"), "removing the old honcho-db container")
        journal.advance("quiesced")

        work = {**state, "images": images, "initialized": False, "cluster": {"dir": new_cluster}}
        _prepare_storage(cfg, work)
        files = _write_generation(cfg, render_generation(cfg, secrets))
        doc = compose.read_compose_doc(cfg)
        compose.set_honcho_blocks(
            doc,
            compose.honcho_service_fragments(
                images=images,
                cluster_dir=new_cluster,
                config_file=files["config"],
                api_env_file=files["api_env"],
                db_env_file=files["db_env"],
                pids_limit=cfg.defaults.agent_pids_limit,
            ),
        )
        compose.write_compose_atomically(cfg, doc)
        _need(_compose(cfg, "up", "-d", "--no-deps", "honcho-db"), "starting the new honcho-db")
        _wait_healthy(cfg, "honcho-db")
        tmp = _vm_tmp(man["gen"])
        try:
            _need(
                _sh(cfg, f"umask 077; mkdir -m 700 -p {shlex.quote(tmp)}"), "preparing the restore"
            )
            _need(
                mp.transfer_to_vm(dump, cfg.vm.name, f"{tmp}/honcho.dump"),
                "copying the dump to the VM",
            )
            base = " ".join(shlex.quote(a) for a in compose_runner._base_argv(cfg))
            res = _sh(
                cfg,
                "set -euo pipefail; "
                f"{base} exec -T -u postgres honcho-db pg_restore -U {compose.HONCHO_DB_USER} "
                f"-d {compose.HONCHO_DB_NAME} --exit-on-error --single-transaction "
                f"< {shlex.quote(tmp + '/honcho.dump')}",
            )
            _need(res, "pg_restore")
        finally:
            _sh(cfg, f"rm -rf {shlex.quote(tmp)}")
        report = schema_report(cfg)
        dims = cfg.honcho.embedding.dims
        if report["dims"] != [dims, dims] or report["revision"] != man.get("schema_revision"):
            raise RuntimeFailure(f"the restored schema is not as recorded ({report})")
        if _counts(cfg) != man.get("counts"):
            raise RuntimeFailure("the restored row counts differ from the backup's manifest")
        journal.advance("restored")

        retired = list(state.get("retired_clusters") or [])
        old = (state.get("cluster") or {}).get("dir")
        if old and old not in retired:
            retired.append(old)
        state.update(
            {
                "images": images,
                "cluster": {
                    "dir": new_cluster,
                    "system_identifier": _system_identifier(cfg),
                    "pg_major": _pg_major(cfg),
                },
                "schema_revision": report["revision"],
                "initialized": True,
                "embedding": _embedding_identity(cfg),
                "files": files,
                "retired_clusters": retired,
            }
        )
        state.pop("failed_upgrade", None)
        write_state(cfg, state)
        journal.advance("committed")
        journal.complete()
        # start api + deriver through the normal path (probes, auth check)
        payload = _run_up(
            cfg,
            read_state(cfg),
            _up_journal(cfg),
        )
    result = {"restored": man["gen"], "cluster": new_cluster, "previous_cluster": old, **payload}
    ui.emit(
        result,
        human=f"honcho: restored {man['gen']} into honcho/postgres/{new_cluster}; "
        f"the previous directory {old} is kept",
    )
    return result


# ---------------------------------------------------------------- upgrade

UPGRADE_OP: Final = "honcho-upgrade"


def upgrade(
    *,
    tag: str | None = None,
    config_path: Path = cfg_mod.DEFAULT_CONFIG_PATH,
) -> dict[str, Any]:
    """Quiesce → verified pre-upgrade dump (+ scratch restore) → migrate with the
    new image → probes → commit. On failure the stack stays stopped and the
    exact `honcho restore <generation>` is reported (no automatic restore in v1)."""
    cfg = cfg_mod.load(config_path)
    _check_supported(cfg)
    if tag is not None:
        cfg.honcho.image_tag = cfg_mod.HonchoConfig(image_tag=tag).image_tag
    with compose.acquire_lock(cfg.paths.host_data_dir):
        state = read_state(cfg)
        if not state.get("initialized"):
            raise UserError("Honcho is not initialised; run `agx honcho up`")
        if pending_journal(cfg) is not None:
            raise UserError("an interrupted Honcho operation is pending; finish it first")
        old = _validated_images(state) or {}
        new_app = _resolve_pin(cfg, "app", f"{compose.HONCHO_IMAGE_BASE}:{cfg.honcho.image_tag}")
        if new_app == old.get("app"):
            payload = {"upgraded": False, "images": old}
            ui.emit(payload, human=f"honcho: already at {cfg.honcho.image_tag}")
            return payload
        new = {"app": new_app, "db": old["db"]}
        ui.progress("honcho: stopping api and deriver ...")
        _need(_compose(cfg, "stop", "honcho-api", "honcho-deriver"), "stopping api/deriver")
        if not _db_running(cfg):
            _start_db_guarded(cfg, state)
        ui.progress("honcho: verified pre-upgrade backup (with a scratch restore) ...")
        b = backup_locked(cfg, kind="pre-upgrade", scratch=True)
        journal = Journal.begin(
            cfg.paths.host_data_dir,
            UPGRADE_OP,
            cfg.vm.name,
            ["migrated", "committed"],
            meta={"gen": b["generation"], "old_images": old, "new_images": new},
        )
        try:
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
            report = _migrate_and_check(cfg, fresh=False)
            journal.advance("migrated")
            state.update(
                {
                    "images": new,
                    "pins_tag": cfg.honcho.image_tag,
                    "schema_revision": report["revision"],
                    "files": files,
                }
            )
            write_state(cfg, state)
            payload = _run_up(
                cfg,
                read_state(cfg),
                _up_journal(cfg),
            )
            journal.advance("committed")
        except Exception as e:
            _compose(cfg, "stop", "honcho-api", "honcho-deriver")
            state["images"] = old
            state["failed_upgrade"] = {
                "generation": b["generation"],
                "from": old["app"],
                "to": new_app,
            }
            write_state(cfg, state)
            journal.complete()
            for op in (UP_OP,):
                j = Journal.find_resumable(cfg.paths.host_data_dir, op, cfg.vm.name)
                if j is not None:
                    j.complete()
            raise RuntimeFailure(
                f"Honcho upgrade to {cfg.honcho.image_tag} failed ({e}). The api and deriver are "
                f"stopped; the database may be partly migrated. Restore the verified pre-upgrade "
                f"backup with `agx honcho restore {b['generation']}`."
            ) from e
        journal.complete()
    cfg_saved = cfg_mod.load(config_path)
    if cfg_saved.honcho.image_tag != cfg.honcho.image_tag:
        cfg_saved.honcho.image_tag = cfg.honcho.image_tag
        cfg_mod.save(cfg_saved, config_path)
    result = {
        "upgraded": True,
        "from": old,
        "to": new,
        "pre_upgrade_backup": b["generation"],
        **payload,
    }
    ui.emit(
        result,
        human=f"honcho: upgraded to {cfg.honcho.image_tag} (pre-upgrade backup {b['generation']})",
    )
    return result


# ---------------------------------------------------------------- destroy

DESTROY_OP: Final = "honcho-destroy"


def destroy(
    *,
    yes: bool = False,
    no_backup: bool = False,
    purge: bool = False,
    config_path: Path = cfg_mod.DEFAULT_CONFIG_PATH,
) -> dict[str, Any]:
    """Remove the stack and its database directories. A verified final backup
    is taken first (also with --yes) unless --no-backup. Secrets and backup
    generations stay unless --purge (backups are never deleted by agx)."""
    cfg = cfg_mod.load(config_path)
    _check_supported(cfg)
    with compose.acquire_lock(cfg.paths.host_data_dir):
        state = read_state(cfg)
        if not state and not is_installed(cfg):
            raise UserError("Honcho is not installed")
        conflicts = compose.honcho_override_conflicts(compose.read_override_doc(cfg))
        if conflicts:
            raise UserError(
                "docker-compose.override.yml still reaches into the Honcho stack; remove these "
                "entries first:\n  " + "\n  ".join(conflicts)
            )
        what = "the Honcho stack and its database directories"
        if purge:
            what += ", plus its secrets (backups in backups/honcho/ stay)"
        if not yes and not ui.confirm(f"Destroy {what}?"):
            raise UserError("aborted")
        doc = compose.read_compose_doc(cfg)
        compose.remove_honcho_blocks(doc)
        journal = Journal.begin(
            cfg.paths.host_data_dir,
            DESTROY_OP,
            cfg.vm.name,
            ["backed_up", "removed", "deleted"],
            meta={"purge": purge},
        )
        final = None
        if state.get("initialized") and not no_backup:
            _compose(cfg, "stop", "honcho-api", "honcho-deriver")
            final = backup_locked(cfg, kind="pre-destroy", scratch=True)["generation"]
            journal.meta["gen"] = final
        journal.advance("backed_up")
        _compose(cfg, "rm", "-f", "-s", *compose.HONCHO_SERVICES)
        compose.write_compose_atomically(cfg, doc)
        journal.advance("removed")
        _delete_postgres_dir(cfg)
        for pattern in ("config-*.toml", "api-*.env", "db-*.env"):
            for p in stack_dir(cfg).glob(pattern):
                p.unlink(missing_ok=True)
        _remove_runtime_network(cfg)
        if purge:
            _secrets_path(cfg).unlink(missing_ok=True)
            if stack_dir(cfg).is_dir() and not any(stack_dir(cfg).iterdir()):
                stack_dir(cfg).rmdir()
        _state_path(cfg).unlink(missing_ok=True)
        journal.advance("deleted")
        journal.complete()
    payload = {"destroyed": True, "final_backup": final, "secrets_kept": not purge}
    ui.emit(payload, human="honcho: destroyed" + (f" (final backup {final})" if final else ""))
    return payload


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


def _delete_postgres_dir(cfg: AgentsConfig) -> None:
    """VM-side ``sudo rm`` of ``honcho/postgres`` (subuid-owned clusters),
    with the same safety checks as an agent's data dir."""
    target = _vm_path(cfg, postgres_dir(cfg))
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
    if postgres_dir(cfg).exists():
        raise RuntimeFailure(f"{postgres_dir(cfg)} still exists after the delete")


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
            "Honcho containers that don't match the current database. Restore without the VM "
            "snapshot, or `agx honcho destroy` first."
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
    up_locked(cfg, lock_held=lock_held)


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
    journal = pending_journal(cfg)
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
