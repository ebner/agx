"""agx honcho: up / backup / restore / upgrade / destroy against a fake VM.

The fake simulates just enough of the VM: cluster directories (host-side,
like the virtiofs share), the database (system id, vector dims, schema
revision, row counts), image pulls, the probe and the auth check.
"""

from __future__ import annotations

import hashlib
import json
import re
import stat
from pathlib import Path
from typing import Any

import pytest

from agx_cli import compose, honcho_cmd, mp
from agx_cli import config as cfg_mod
from agx_cli.config import AgentsConfig, HostConfig, PathsConfig, VmConfig, VmRuntimeConfig
from agx_cli.errors import RuntimeFailure, UserError
from agx_cli.mp import MpResult

APP_TAG = "ghcr.io/plastic-labs/honcho:v3.8.0"
APP_PIN = "ghcr.io/plastic-labs/honcho@sha256:" + "4" * 64
APP_PIN_NEW = "ghcr.io/plastic-labs/honcho@sha256:" + "5" * 64
DB_PIN = "pgvector/pgvector@sha256:" + "e" * 64
PROBE_OK = (Path(__file__).parent / "fixtures" / "honcho_probe_v3.8.0.txt").read_text()


def _r(stdout: str = "", rc: int = 0, stderr: str = "") -> MpResult:
    return MpResult(stdout=stdout, stderr=stderr, returncode=rc)


SAMPLE_COUNTS = {"workspaces": 1, "peers": 3, "sessions": 2, "messages": 10, "documents": 5}
_TEMP_RE = re.compile(r"agx-honcho-restore-[0-9a-f]{8}")
_CHECK_RE = re.compile(r"agx-honcho-check-[0-9a-f]{8}")
_CLUSTER_SRC_RE = re.compile(r"/postgres/(c-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8})")


class Cluster:
    """One Postgres cluster's contents, as far as agx can see them."""

    def __init__(self, sysid: str) -> None:
        self.sysid = sysid
        self.dims = [1536, 1536]
        self.revision = ""
        self.counts = {t: 0 for t in honcho_cmd._COUNT_TABLES}

    def content(self) -> dict[str, Any]:
        return {"dims": self.dims, "revision": self.revision, "counts": self.counts}

    def load(self, c: dict[str, Any]) -> None:
        self.dims, self.revision, self.counts = list(c["dims"]), c["revision"], dict(c["counts"])


class FakeVM:
    """The VM as agx sees it: cluster directories on the (host-side) share,
    the compose stack, throwaway restore containers and dumps whose bytes
    carry the database contents (so a restore reproduces exactly the dump)."""

    def __init__(self, cfg: AgentsConfig) -> None:
        self.cfg = cfg
        self.running: set[str] = set()
        self.clusters: dict[str, Cluster] = {}
        self.containers: dict[str, str] = {}  # restore container -> cluster
        self.temp_running: set[str] = set()
        self.scratch: dict[str, dict[str, Any]] = {}
        self.dump_bytes = b""
        self.uploaded = b""
        self.target_revision = "rev-380"
        self.probe_out = PROBE_OK
        self.auth = "401"
        self.pulls: list[str] = []
        self.digests = {
            APP_TAG: APP_PIN,
            "pgvector/pgvector:pg15": DB_PIN,
            "ghcr.io/plastic-labs/honcho:v3.9.0": APP_PIN_NEW,
        }
        self.fail_migrate: BaseException | bool = False
        self.fail_restore = False
        self.restore_drops_rows = False
        self.offline_denied = 0
        self.tokenizer_cached = False
        self.tokenizer_fetches = 0
        self.checkers: set[str] = set()
        self.checker_auth: str | None = None  # None = like the real api
        self.checker_probe_out: str | None = None
        self.api_on_agent_net = True
        self.internal_net_ok = True
        self.checker_rm_fails = False
        self.chowned: list[str] = []
        self.calls: list[str] = []
        self._sysid = 7000

    # --- helpers
    def cluster_in_compose(self) -> str:
        doc = compose.load_compose(self.cfg.paths.host_data_dir / "docker-compose.yml")
        src = doc["services"]["honcho-db"]["volumes"][0]["source"]
        return src.rsplit("/", 1)[-1]

    def host_cluster(self, name: str) -> Path:
        return self.cfg.paths.host_data_dir / "honcho" / "postgres" / name

    def db(self, container: str | None = None) -> Cluster:
        if container:
            return self.clusters[self.containers[container]]
        return self.clusters[self.cluster_in_compose()]

    def _init_cluster(self, name: str) -> None:
        self.host_cluster(name).joinpath("PG_VERSION").write_text("15")
        self._sysid += 1
        self.clusters[name] = Cluster(str(self._sysid))

    def _answer(self, text: str, db: Cluster, database: str | None) -> MpResult:
        if "AGX_PROBE" in text:
            return _r(self.probe_out)
        if "AGX_AUTH" in text:
            anon = "200" if self.auth == "open" else self.auth
            return _r(f"AGX_AUTH:{anon}:200\n")
        if "server_version_num" in text:
            return _r("150010\n")
        if "alembic_version" in text:
            return _r(f"{db.revision}\n{db.dims[0]}|{db.dims[1]}\n2\n")
        if "count(*) from workspaces" in text:
            counts = (
                self.scratch[database]["counts"]
                if database and database.startswith("agx_verify_")
                else db.counts
            )
            return _r("\n".join(str(counts[t]) for t in honcho_cmd._COUNT_TABLES) + "\n")
        return _r("1\n")

    @staticmethod
    def _database(args: tuple[str, ...]) -> str | None:
        return args[args.index("-d") + 1] if "-d" in args else None

    # --- primitives
    def vm(self, cfg: AgentsConfig, *argv: str) -> MpResult:
        self.calls.append(" ".join(argv))
        joined = " ".join(argv)
        if argv[:2] == ("docker", "pull"):
            self.pulls.append(argv[2])
            return _r() if argv[2] in self.digests else _r(rc=1, stderr="not found")
        if argv[:3] == ("docker", "image", "inspect"):
            return _r(json.dumps([self.digests[argv[3]]]))
        if argv[:2] == ("docker", "run") and any(a.startswith("import tiktoken") for a in argv):
            if "none" in argv:  # verification without network
                return _r() if self.tokenizer_cached else _r(rc=1, stderr="Temporary failure")
            self.tokenizer_fetches += 1
            self.tokenizer_cached = True
            return _r()
        if argv[:3] == ("docker", "run", "-d") and _CHECK_RE.search(joined):
            self.checkers.add(_CHECK_RE.search(joined).group(0))
            return _r("cid\n")
        if argv[:2] == ("docker", "exec") and _CHECK_RE.search(joined):
            return _r() if _CHECK_RE.search(joined).group(0) in self.checkers else _r(rc=1)
        if argv[:2] == ("docker", "ps") and "label=agx.honcho=checker" in argv:
            return _r("\n".join(sorted(self.checkers)))
        if argv[:2] == ("docker", "inspect") and argv[2] in ("dbid", "apiid"):
            nets: dict[str, Any] = {"agents_agx-honcho-internal": {"Aliases": [argv[2]]}}
            if argv[2] == "dbid" or self.api_on_agent_net:
                nets["agents_default"] = {"Aliases": ["honcho-api"] if argv[2] == "apiid" else []}
            return _r(json.dumps(nets))
        if argv[:2] == ("docker", "run") and "pg_controldata" in argv:  # offline read
            if self.offline_denied:
                self.offline_denied -= 1
                return _r(rc=1, stderr="could not open file: Permission denied")
            name = _CLUSTER_SRC_RE.search(joined).group(1)
            if name not in self.clusters:
                return _r(rc=1, stderr="No such file")
            return _r(f"Database system identifier:           {self.clusters[name].sysid}\n")
        if argv[:2] == ("docker", "run") and "id" in argv:
            return _r("999\n")
        if argv[:3] == ("docker", "run", "-d"):
            c = argv[argv.index("--name") + 1]
            name = _CLUSTER_SRC_RE.search(joined).group(1)
            if not self.host_cluster(name).is_dir():
                return _r(rc=1, stderr="bind source path does not exist")
            if name not in self.clusters:
                self._init_cluster(name)
            self.containers[c] = name
            self.temp_running.add(c)
            return _r("cid\n")
        if argv[:2] == ("docker", "exec") and "pg_isready" in argv:
            return _r() if argv[2] in self.temp_running else _r(rc=1)
        if argv[:2] == ("docker", "exec") and "pg_controldata" in argv:
            c = next(a for a in argv if _TEMP_RE.fullmatch(a))
            return _r(f"Database system identifier:           {self.db(c).sysid}\n")
        if argv[:2] == ("docker", "inspect"):
            return _r("true\n" if argv[-1] in self.temp_running else "false\n")
        if argv[:2] == ("docker", "stop"):
            self.temp_running.discard(argv[-1])
            return _r()
        if argv[:2] == ("docker", "rm") and _CHECK_RE.fullmatch(argv[-1]) and self.checker_rm_fails:
            return _r(rc=1, stderr="Error response from daemon: cannot remove")
        if argv[:2] == ("docker", "rm"):
            self.checkers.discard(argv[-1])
            self.temp_running.discard(argv[-1])
            self.containers.pop(argv[-1], None)
            return _r()
        if argv[0] == "mountpoint":
            return _r()
        if argv[0] == "test":
            return _r()
        if argv[0] == "findmnt":
            return _r("/\n")
        if argv[:3] == ("docker", "network", "ls"):
            return _r("net123\n")
        if (
            argv[:3] == ("docker", "network", "inspect")
            and "--format" in argv
            and "Internal" in argv[-1]
        ):
            return _r(("true" if self.internal_net_ok else "false") + " agx-honcho-internal\n")
        if argv[:3] == ("docker", "network", "inspect"):
            return _r("0\n")
        if argv[:3] == ("docker", "network", "rm"):
            self.network_removed = True
            return _r()
        if argv[:2] == ("sudo", "chown"):
            self.chowned.append(argv[-1])
            return _r()
        if argv[:2] == ("sudo", "rm"):
            import shutil

            target = argv[-1]
            rel = target.replace(str(self.cfg.paths.vm_agents_root) + "/", "")
            shutil.rmtree(self.cfg.paths.host_data_dir / rel, ignore_errors=True)
            for name in list(self.clusters):
                if not self.host_cluster(name).exists():
                    del self.clusters[name]
            return _r()
        return _r()

    def compose(self, cfg: AgentsConfig, *args: str) -> MpResult:
        self.calls.append("compose " + " ".join(args))
        if args[0] == "up":
            svc = args[-1]
            if svc == "honcho-db":
                cluster = self.cluster_in_compose()
                if not self.host_cluster(cluster).is_dir():
                    return _r(rc=1, stderr="bind source path does not exist")
                if cluster not in self.clusters:
                    self._init_cluster(cluster)
            self.running.add(svc)
            return _r()
        if args[0] in ("stop", "rm"):
            named = [a for a in args[1:] if not a.startswith("-")]
            defined = (
                compose.load_compose(self.cfg.paths.host_data_dir / "docker-compose.yml").get(
                    "services"
                )
                or {}
            )
            unknown = [a for a in named if a not in defined]
            if unknown:  # like compose: a service the file doesn't define is an error
                return _r(rc=1, stderr=f"no such service: {unknown[0]}")
            for svc in named:
                self.running.discard(svc)
            return _r()
        if args[0] == "ps" and "-q" in args:
            svc = args[-1]
            ids = {"honcho-db": "dbid", "honcho-api": "apiid"}
            return _r(ids[svc] + "\n" if svc in self.running and svc in ids else "")
        if args[0] == "ps":
            rows = [
                {"Service": s, "State": "running", "Health": "healthy"}
                for s in sorted(self.running)
            ]
            return _r("\n".join(json.dumps(r) for r in rows))
        if args[0] == "logs":
            return _r("api: started\n")
        if args[0] == "exec" and "pg_controldata" in args:
            return _r(f"Database system identifier:           {self.db().sysid}\n")
        if args[0] == "run":
            if "honcho-db" not in self.running:  # `run --no-deps` starts nothing
                return _r(rc=1, stderr="connection refused")
            if "scripts/provision_db.py" in args:
                if isinstance(self.fail_migrate, BaseException):
                    raise self.fail_migrate
                if self.fail_migrate:
                    return _r(rc=1, stderr="migration failed")
                db = self.db()
                if not db.revision:
                    db.counts = dict(SAMPLE_COUNTS)
                db.revision = self.target_revision
                return _r()
            if "scripts/configure_embeddings.py" in args:
                self.db().dims = [1024, 1024]
                return _r()
        return _r()

    def compose_stdin(self, cfg: AgentsConfig, data: bytes, *args: str) -> MpResult:
        return self._answer(data.decode(), self.db(), self._database(args))

    def docker_stdin(self, cfg: AgentsConfig, data: bytes, *args: str) -> MpResult:
        checker = next((a for a in args if _CHECK_RE.fullmatch(a)), None)
        if checker:
            text = data.decode()
            if "AGX_PROBE" in text:
                return _r(self.checker_probe_out or self.probe_out)
            if "AGX_AUTH" in text:
                return _r(self.checker_auth or "AGX_AUTH:401:200\n")
            return _r()
        c = next(a for a in args if _TEMP_RE.fullmatch(a))
        return self._answer(data.decode(), self.db(c), self._database(args))

    def sh(self, cfg: AgentsConfig, script: str) -> MpResult:
        if "PG_VERSION" in script and "echo missing" in script:
            name = _CLUSTER_SRC_RE.search(script).group(1)
            d = self.host_cluster(name)
            if not d.exists():
                return _r("missing\n")
            if name in self.clusters:
                return _r("initialised\n")
            return _r("empty\n" if not any(d.iterdir()) else "partial\n")
        if "sudo cat" in script and "PG_VERSION" in script:
            return _r("15\n")
        if "/etc/subuid" in script or "/etc/subgid" in script:
            return _r("100000\n")
        if "pg_dump" in script:
            content = self.db().content()
            self.dump_bytes = json.dumps(content).encode()
            lines = [f"AGX_COUNT:public.{t}:{n}" for t, n in content["counts"].items()]
            lines += [
                f"AGX_SHA:{hashlib.sha256(self.dump_bytes).hexdigest()}",
                f"AGX_SIZE:{len(self.dump_bytes)}",
            ]
            return _r("\n".join(lines) + "\n")
        if "createdb" in script:
            name = re.search(r"agx_verify_[0-9a-f]+", script).group(0)
            self.scratch[name] = json.loads(self.dump_bytes)
            return _r()
        if "dropdb" in script:
            name = re.search(r"agx_verify_[0-9a-f]+", script).group(0)
            self.scratch.pop(name, None)
            return _r()
        m = _TEMP_RE.search(script)
        if m and "pg_restore" in script:
            if self.fail_restore:
                return _r(rc=1, stderr="pg_restore: error: could not execute query")
            content = json.loads(self.uploaded)
            if self.restore_drops_rows:
                content["counts"] = {**content["counts"], "messages": 0}
            self.db(m.group(0)).load(content)
            return _r()
        return _r()

    def transfer_from_vm(self, vm: str, vm_path: str, host_path: Path) -> MpResult:
        host_path.parent.mkdir(parents=True, exist_ok=True)
        host_path.write_bytes(self.dump_bytes)
        return _r()

    def transfer_to_vm(self, host_path: Path, vm: str, vm_path: str) -> MpResult:
        self.uploaded = host_path.read_bytes()
        return _r()


@pytest.fixture
def cfg(tmp_path: Path) -> AgentsConfig:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    (data_dir / ".env").write_text("HERMES_UID=1000\n", encoding="utf-8")
    return AgentsConfig(
        vm=VmConfig(backend="libvirt"),
        paths=PathsConfig(host_data_dir=str(data_dir)),
        host=HostConfig(uid=1000, gid=1000),
        vm_runtime=VmRuntimeConfig(
            docker_socket_path="/run/user/1000/docker.sock", ubuntu_uid=1000, ubuntu_gid=1000
        ),
    )


@pytest.fixture
def config_path(cfg: AgentsConfig, tmp_path: Path) -> Path:
    p = tmp_path / "config.toml"
    cfg_mod.save(cfg, p)
    return p


@pytest.fixture
def fake(cfg: AgentsConfig, monkeypatch: pytest.MonkeyPatch) -> FakeVM:
    f = FakeVM(cfg)
    monkeypatch.setattr(honcho_cmd, "_vm", f.vm)
    monkeypatch.setattr(honcho_cmd, "_compose", f.compose)
    monkeypatch.setattr(honcho_cmd, "_compose_stdin", f.compose_stdin)
    monkeypatch.setattr(honcho_cmd, "_docker_stdin", f.docker_stdin)
    monkeypatch.setattr(honcho_cmd, "_sh", f.sh)
    monkeypatch.setattr(honcho_cmd, "_HEALTH_INTERVAL_S", 0.0)
    monkeypatch.setattr(mp, "transfer_from_vm", f.transfer_from_vm)
    monkeypatch.setattr(mp, "transfer_to_vm", f.transfer_to_vm)
    monkeypatch.setattr(compose, "require_vm_view", lambda cfg, p: None)
    compose_file = cfg.paths.host_data_dir / "docker-compose.yml"
    monkeypatch.setattr(compose, "read_compose_doc", lambda cfg: compose.load_compose(compose_file))
    monkeypatch.setattr(
        compose,
        "write_compose_atomically",
        lambda cfg, doc: compose_file.write_text(compose.dump_compose(doc)),
    )
    monkeypatch.setattr(
        compose, "read_override_doc", lambda cfg: compose.load_compose(Path("/nonexistent"))
    )
    return f


def _key(config_path: Path) -> None:
    honcho_cmd.set_key(value="sk-or-v1-" + "a" * 32, config_path=config_path)


def _up(config_path: Path) -> dict[str, Any]:
    return honcho_cmd.up(config_path=config_path, emit=False)


# ---------------------------------------------------------------- support matrix


@pytest.mark.parametrize("backend", ["multipass", "bare_metal"])
def test_unsupported_backends_refused(cfg: AgentsConfig, tmp_path: Path, backend: str) -> None:
    cfg.vm.backend = backend
    p = tmp_path / "c.toml"
    cfg_mod.save(cfg, p)
    with pytest.raises(UserError, match="not supported"):
        honcho_cmd.up(config_path=p, emit=False)


def test_data_dir_in_vm_refused(cfg: AgentsConfig, tmp_path: Path) -> None:
    cfg.paths.data_dir_in_vm = True
    p = tmp_path / "c.toml"
    cfg_mod.save(cfg, p)
    with pytest.raises(UserError, match="data-dir-in-vm"):
        honcho_cmd.up(config_path=p, emit=False)


# ---------------------------------------------------------------- up


def test_up_requires_key(config_path: Path, fake: FakeVM) -> None:
    with pytest.raises(UserError, match="set-key"):
        _up(config_path)


def test_fresh_up(cfg: AgentsConfig, config_path: Path, fake: FakeVM) -> None:
    _key(config_path)
    out = _up(config_path)
    assert out["fresh_install"] is True
    state = honcho_cmd.read_state(cfg)
    assert state["initialized"] is True
    assert state["images"] == {"app": APP_PIN, "db": DB_PIN}
    assert state["cluster"]["system_identifier"] == fake.db().sysid
    assert state["embedding"]["dims"] == 1024
    assert fake.db().dims == [1024, 1024]  # configure_embeddings ran on the fresh cluster
    assert state["schema_revision"] == "rev-380"
    sec = honcho_cmd._secrets_path(cfg)
    assert stat.S_IMODE(sec.stat().st_mode) == 0o600
    secrets = json.loads(sec.read_text())
    assert {"jwt_secret", "db_password", "deployment_id", "llm_key"} <= set(secrets)
    # db env has no LLM key or signing secret
    db_env = (honcho_cmd.stack_dir(cfg) / state["files"]["db_env"]).read_text()
    assert "LLM_OPENAI_API_KEY" not in db_env and "AUTH_JWT_SECRET" not in db_env
    api_env = (honcho_cmd.stack_dir(cfg) / state["files"]["api_env"]).read_text()
    assert secrets["llm_key"] in api_env
    doc = compose.load_compose(cfg.paths.host_data_dir / "docker-compose.yml")
    assert set(compose.HONCHO_SERVICES) <= set(doc["services"])
    assert (honcho_cmd.postgres_dir(cfg) / "CACHEDIR.TAG").exists()
    assert honcho_cmd.pending_journal(cfg) is None
    assert fake.running == set(compose.HONCHO_SERVICES)


def test_second_up_reuses_pins_and_secrets(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM
) -> None:
    _key(config_path)
    _up(config_path)
    secrets_before = honcho_cmd.read_secrets(cfg)
    fake.pulls.clear()
    out = _up(config_path)
    assert fake.pulls == []
    assert out["fresh_install"] is False
    assert honcho_cmd.read_secrets(cfg) == secrets_before


def test_up_refuses_missing_cluster_of_initialised_deployment(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM
) -> None:
    _key(config_path)
    _up(config_path)
    import shutil

    cluster = honcho_cmd.read_state(cfg)["cluster"]["dir"]
    shutil.rmtree(honcho_cmd.postgres_dir(cfg) / cluster)
    fake.clusters.pop(cluster)
    with pytest.raises(UserError, match="Refusing to start an empty database"):
        _up(config_path)


def test_up_refuses_foreign_cluster(cfg: AgentsConfig, config_path: Path, fake: FakeVM) -> None:
    _key(config_path)
    _up(config_path)
    cluster = honcho_cmd.read_state(cfg)["cluster"]["dir"]
    fake.clusters[cluster].sysid = "999"
    fake.calls.clear()
    with pytest.raises(UserError, match="different database cluster"):
        _up(config_path)
    # refused from the offline read, before Postgres could start (and recover) it
    assert not any(c.startswith("compose up") for c in fake.calls)


def test_up_stops_api_on_probe_mismatch(cfg: AgentsConfig, config_path: Path, fake: FakeVM) -> None:
    _key(config_path)
    fake.probe_out = PROBE_OK.replace("z-ai/glm-5.3-flash", "openai/gpt-5.4-mini")
    with pytest.raises(RuntimeFailure, match="resolved a different config"):
        _up(config_path)
    assert "honcho-deriver" not in fake.running
    assert not any("honcho-api" in c for c in fake.calls if c.startswith("compose up"))


def test_up_refuses_open_api(cfg: AgentsConfig, config_path: Path, fake: FakeVM) -> None:
    _key(config_path)
    fake.auth = "open"
    with pytest.raises(RuntimeFailure, match="authentication check failed"):
        _up(config_path)
    assert "honcho-api" not in fake.running  # never left reachable


def test_up_refuses_agent_named_honcho(cfg: AgentsConfig, config_path: Path, fake: FakeVM) -> None:
    _key(config_path)
    f = cfg.paths.host_data_dir / "docker-compose.yml"
    f.write_text("services:\n  honcho:\n    image: nousresearch/hermes-agent:v1\n")
    with pytest.raises(UserError, match="agent named 'honcho'"):
        _up(config_path)


def test_up_refuses_override_conflicts(
    config_path: Path, fake: FakeVM, monkeypatch: pytest.MonkeyPatch
) -> None:
    _key(config_path)
    monkeypatch.setattr(
        compose,
        "read_override_doc",
        lambda cfg: {"services": {"honcho-db": {"ports": ["5432:5432"]}}},
    )
    with pytest.raises(UserError, match="override"):
        _up(config_path)


def test_embedding_identity_is_fixed(cfg: AgentsConfig, config_path: Path, fake: FakeVM) -> None:
    _key(config_path)
    _up(config_path)
    c = cfg_mod.load(config_path)
    c.honcho.embedding.model = "perplexity/pplx-embed-v1-4b"
    cfg_mod.save(c, config_path)
    with pytest.raises(UserError, match="embedding model of this Honcho database is fixed"):
        _up(config_path)


def test_set_key_refuses_garbage(config_path: Path, fake: FakeVM) -> None:
    with pytest.raises(UserError):
        honcho_cmd.set_key(value="sk-or-v1 with space", config_path=config_path)


# ---------------------------------------------------------------- backup


def test_backup_generation(cfg: AgentsConfig, config_path: Path, fake: FakeVM) -> None:
    _key(config_path)
    _up(config_path)
    out = honcho_cmd.backup(kind="manual", config_path=config_path, emit=False)
    gens = honcho_cmd.list_generations(cfg)
    assert [g["gen"] for g in gens] == [out["generation"]]
    man, dump = honcho_cmd.load_generation(cfg, "latest")
    assert dump.read_bytes() == fake.dump_bytes
    assert man["counts"] == SAMPLE_COUNTS == out["counts"]
    assert man["schema_revision"] == "rev-380"
    assert man["deployment_id"] == honcho_cmd.read_secrets(cfg)["deployment_id"]
    assert stat.S_IMODE(dump.stat().st_mode) == 0o600
    assert not list(compose.host_staging_dir(cfg).glob("honcho-*.dump"))
    assert honcho_cmd.pending_journal(cfg) is None


def test_backup_of_stopped_stack_starts_only_db_and_stops_it(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM
) -> None:
    _key(config_path)
    _up(config_path)
    honcho_cmd.down(config_path=config_path)
    assert fake.running == set()
    honcho_cmd.backup(config_path=config_path, emit=False)
    assert fake.running == set()
    assert honcho_cmd.read_state(cfg)["stopped"] is True


def test_failed_backup_leaves_nothing(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM, monkeypatch: pytest.MonkeyPatch
) -> None:
    _key(config_path)
    _up(config_path)
    monkeypatch.setattr(
        fake, "transfer_from_vm", lambda vm, p, h: (h.write_bytes(b"truncated"), _r())[1]
    )
    monkeypatch.setattr(mp, "transfer_from_vm", fake.transfer_from_vm)
    with pytest.raises(RuntimeFailure, match="checksum"):
        honcho_cmd.backup(config_path=config_path, emit=False)
    assert honcho_cmd.list_generations(cfg) == []
    d = honcho_cmd.backups_dir(cfg)
    assert not d.exists() or not list(d.iterdir())
    assert honcho_cmd.pending_journal(cfg) is None


def test_prune_keeps_n_routine_and_all_manual(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM
) -> None:
    _key(config_path)
    _up(config_path)
    c = cfg_mod.load(config_path)
    c.honcho.keep_backups = 2
    cfg_mod.save(c, config_path)
    honcho_cmd.backup(kind="manual", config_path=config_path, emit=False)
    for _ in range(4):
        honcho_cmd.backup(kind="routine", config_path=config_path, emit=False)
    kinds = [g["kind"] for g in honcho_cmd.list_generations(cfg)]
    assert kinds.count("routine") == 2
    assert kinds.count("manual") == 1


def test_load_generation_detects_tampering(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM
) -> None:
    _key(config_path)
    _up(config_path)
    gen = honcho_cmd.backup(config_path=config_path, emit=False)["generation"]
    (honcho_cmd.backups_dir(cfg) / gen / "honcho.dump").write_bytes(b"x")
    with pytest.raises(UserError, match="checksum"):
        honcho_cmd.load_generation(cfg, gen)


# ---------------------------------------------------------------- restore


def test_restore_into_new_cluster_keeps_old(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM
) -> None:
    _key(config_path)
    _up(config_path)
    old = honcho_cmd.read_state(cfg)["cluster"]["dir"]
    gen = honcho_cmd.backup(config_path=config_path, emit=False)["generation"]
    fake.db().counts["messages"] += 5  # written after the backup; the restore drops it
    out = honcho_cmd.restore(generation=gen, yes=True, config_path=config_path)
    state = honcho_cmd.read_state(cfg)
    assert state["cluster"]["dir"] == out["cluster"] != old
    assert fake.cluster_in_compose() == out["cluster"]
    assert state["cluster"]["system_identifier"] == fake.clusters[out["cluster"]].sysid
    assert fake.clusters[out["cluster"]].counts == SAMPLE_COUNTS
    assert old in state["retired_clusters"]
    assert (honcho_cmd.postgres_dir(cfg) / old).is_dir()
    assert fake.running == set(compose.HONCHO_SERVICES)
    assert fake.containers == {} and fake.temp_running == set()  # throwaway container gone
    assert honcho_cmd.honcho_journals(cfg) == []


def test_restore_refuses_other_deployment(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM
) -> None:
    _key(config_path)
    _up(config_path)
    gen = honcho_cmd.backup(config_path=config_path, emit=False)["generation"]
    s = honcho_cmd.read_secrets(cfg)
    s["deployment_id"] = "other"
    honcho_cmd.write_secrets(cfg, s)
    with pytest.raises(UserError, match="different Honcho deployment"):
        honcho_cmd.restore(generation=gen, yes=True, config_path=config_path)


# ---------------------------------------------------------------- upgrade


def test_upgrade_same_pin_is_noop(cfg: AgentsConfig, config_path: Path, fake: FakeVM) -> None:
    _key(config_path)
    _up(config_path)
    out = honcho_cmd.upgrade(config_path=config_path)
    assert out["upgraded"] is False
    assert honcho_cmd.list_generations(cfg) == []


def test_upgrade_success(cfg: AgentsConfig, config_path: Path, fake: FakeVM) -> None:
    _key(config_path)
    _up(config_path)
    out = honcho_cmd.upgrade(tag="v3.9.0", config_path=config_path)
    assert out["upgraded"] is True
    state = honcho_cmd.read_state(cfg)
    assert state["images"]["app"] == APP_PIN_NEW
    assert state["images"]["db"] == DB_PIN
    gens = honcho_cmd.list_generations(cfg)
    assert gens[-1]["kind"] == "pre-upgrade" and gens[-1]["scratch_restored"] is True
    assert cfg_mod.load(config_path).honcho.image_tag == "v3.9.0"


def test_upgrade_failure_stops_and_blocks_up(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM
) -> None:
    _key(config_path)
    _up(config_path)
    fake.fail_migrate = True
    with pytest.raises(RuntimeFailure, match="agx honcho restore g-"):
        honcho_cmd.upgrade(tag="v3.9.0", config_path=config_path)
    state = honcho_cmd.read_state(cfg)
    assert state["images"]["app"] == APP_PIN
    assert state["failed_upgrade"]["to"] == APP_PIN_NEW
    assert "honcho-api" not in fake.running and "honcho-deriver" not in fake.running
    fake.fail_migrate = False
    with pytest.raises(UserError, match="upgrade failed"):
        _up(config_path)
    honcho_cmd.restore(
        generation=state["failed_upgrade"]["generation"], yes=True, config_path=config_path
    )
    assert "failed_upgrade" not in honcho_cmd.read_state(cfg)


# ---------------------------------------------------------------- destroy


def test_destroy_backs_up_and_keeps_secrets(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM
) -> None:
    _key(config_path)
    _up(config_path)
    out = honcho_cmd.destroy(yes=True, config_path=config_path)
    assert out["final_backup"] and out["secrets_kept"] is True
    assert not honcho_cmd.postgres_dir(cfg).exists()
    assert honcho_cmd._secrets_path(cfg).exists()
    assert not honcho_cmd._state_path(cfg).exists()
    doc = compose.load_compose(cfg.paths.host_data_dir / "docker-compose.yml")
    assert not set(compose.HONCHO_SERVICES) & set(doc["services"])
    assert "networks" not in doc
    assert honcho_cmd.list_generations(cfg)[-1]["kind"] == "pre-destroy"
    assert getattr(fake, "network_removed", False)
    assert stat.S_IMODE(honcho_cmd.backups_dir(cfg).stat().st_mode) == 0o700


def test_destroy_purge_without_backup(cfg: AgentsConfig, config_path: Path, fake: FakeVM) -> None:
    _key(config_path)
    _up(config_path)
    out = honcho_cmd.destroy(yes=True, no_backup=True, purge=True, config_path=config_path)
    assert out["final_backup"] is None
    assert not honcho_cmd._secrets_path(cfg).exists()
    assert honcho_cmd.list_generations(cfg) == []
    assert not honcho_cmd.stack_dir(cfg).exists()


# ---------------------------------------------------------------- state


def test_status_not_installed(config_path: Path, fake: FakeVM) -> None:
    assert honcho_cmd.status(config_path=config_path, emit=False) == {"installed": False}


def test_corrupt_state_fails_closed(cfg: AgentsConfig, config_path: Path, fake: FakeVM) -> None:
    (cfg.paths.host_data_dir / honcho_cmd.STATE_FILE).write_text("{oops")
    with pytest.raises(UserError, match="not valid JSON"):
        honcho_cmd.read_state(cfg)


# ---------------------------------------------------------------- lifecycle hooks


def test_snapshot_record_and_restore_check(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM
) -> None:
    honcho_cmd.check_snapshot_restore(cfg, "anything")  # not installed: no-op
    _key(config_path)
    _up(config_path)
    with pytest.raises(UserError, match="before Honcho was installed"):
        honcho_cmd.check_snapshot_restore(cfg, "pre-upgrade-coder-1")
    honcho_cmd.record_snapshot(cfg, "pre-upgrade-coder-1")
    honcho_cmd.check_snapshot_restore(cfg, "pre-upgrade-coder-1")
    honcho_cmd.upgrade(tag="v3.9.0", config_path=config_path)
    with pytest.raises(UserError, match="have changed since"):
        honcho_cmd.check_snapshot_restore(cfg, "pre-upgrade-coder-1")


def test_after_snapshot_restore_respects_down(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM
) -> None:
    _key(config_path)
    _up(config_path)
    honcho_cmd.down(config_path=config_path)
    fake.running = set(compose.HONCHO_SERVICES)  # the snapshot's containers came back up
    honcho_cmd.after_snapshot_restore(cfg, lock_held=False)
    assert fake.running == set()


def test_after_snapshot_restore_recreates(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM
) -> None:
    _key(config_path)
    _up(config_path)
    fake.calls.clear()
    honcho_cmd.after_snapshot_restore(cfg, lock_held=False)
    assert any("--force-recreate" in c and "honcho-api" in c for c in fake.calls)


def test_merge_blocks_puts_current_honcho_into_old_compose(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM
) -> None:
    _key(config_path)
    _up(config_path)
    current = compose.load_compose(cfg.paths.host_data_dir / "docker-compose.yml")
    blocks = honcho_cmd.current_blocks(current)
    old = compose._yaml().load("services:\n  coder:\n    image: nousresearch/hermes-agent:v0.21\n")
    honcho_cmd.merge_blocks(old, blocks)
    assert set(old["services"]) == {"coder", *compose.HONCHO_SERVICES}
    assert old["services"]["honcho-api"]["image"] == APP_PIN
    assert old["networks"][compose.HONCHO_NETWORK] == {"internal": True}


def test_rebuild_reattaches_honcho_before_agents_start() -> None:
    from agx_cli import vm

    phases = vm.REBUILD_PHASES
    assert phases.index("honcho_reattached") < phases.index("services_started")


def test_migrate_data_refused_with_honcho(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agx_cli import access_cmd, migrate_cmd

    _key(config_path)
    _up(config_path)
    monkeypatch.setattr(access_cmd, "refuse_if_view_registered", lambda *a, **k: None)
    with pytest.raises(UserError, match="Honcho is installed"):
        migrate_cmd.migrate_data(yes=True, config_path=config_path)


# ---------------------------------------------------------------- doctor


def test_doctor_silent_when_not_installed(cfg: AgentsConfig, fake: FakeVM) -> None:
    assert honcho_cmd.doctor_rows(cfg) == []


def test_doctor_rows_never_fail(cfg: AgentsConfig, config_path: Path, fake: FakeVM) -> None:
    _key(config_path)
    _up(config_path)
    rows = {n: (s, d) for n, s, d in honcho_cmd.doctor_rows(cfg)}
    assert rows["honcho_running"][0] == "ok"
    assert rows["honcho_config"][0] == "ok"
    assert rows["honcho_backup"][0] == "warn"  # no backup yet
    honcho_cmd.backup(config_path=config_path, emit=False)
    fake.running.discard("honcho-deriver")
    fake.probe_out = PROBE_OK.replace('"use_auth": true', '"use_auth": false')
    rows = {n: (s, d) for n, s, d in honcho_cmd.doctor_rows(cfg)}
    assert rows["honcho_backup"][0] == "ok"
    assert rows["honcho_running"][0] == "warn" and "honcho-deriver" in rows["honcho_running"][1]
    assert all(s in ("ok", "warn") for s, _ in rows.values())


def test_doctor_reports_failed_upgrade(cfg: AgentsConfig, config_path: Path, fake: FakeVM) -> None:
    _key(config_path)
    _up(config_path)
    fake.fail_migrate = True
    with pytest.raises(RuntimeFailure):
        honcho_cmd.upgrade(tag="v3.9.0", config_path=config_path)
    rows = {n: (s, d) for n, s, d in honcho_cmd.doctor_rows(cfg)}
    assert rows["honcho_journal"][0] == "warn"
    assert "agx honcho restore g-" in rows["honcho_journal"][1]


def test_doctor_corrupt_state_is_a_warning(cfg: AgentsConfig, fake: FakeVM) -> None:
    (cfg.paths.host_data_dir / honcho_cmd.STATE_FILE).write_text("{x")
    assert honcho_cmd.doctor_rows(cfg)[0][:2] == ("honcho_running", "warn")


# ---------------------------------------------------------------- backup consistency


def test_dump_count_awk_counts_copy_rows(tmp_path: Path) -> None:
    """The awk program counts rows per table in pg_restore's SQL output,
    including empty tables, escaped newlines and a schema prefix."""
    import shutil
    import subprocess

    awk = shutil.which("awk")
    if awk is None:
        pytest.skip("no awk")
    sql = (
        "SET x = 1;\n"
        "COPY public.workspaces (id, name) FROM stdin;\n"
        "1\tw\n"
        "\\.\n"
        "COPY public.messages (id, content) FROM stdin;\n"
        "1\tline one\\nline two\n"
        "2\tsecond\n"
        "3\t\\\\. not an end marker\n"
        "COPY public.peers (id) FROM stdin;\n"  # a row that looks like a header
        "\\.\n"
        "COPY public.peers (id) FROM stdin;\n"
        "\\.\n"
        "COPY public.sessions (id) FROM stdin;\n"
        "9\n"
        "\\.\n"
        "COPY public.documents (id) FROM stdin;\n"
        "\\.\n"
        "COPY audit.messages (id) FROM stdin;\n"  # same name, other schema: not counted
        "1\n"
        "2\n"
        "\\.\n"
        "CREATE INDEX ix ON public.messages (id);\n"
    )
    out = subprocess.run(
        [awk, honcho_cmd._COUNT_AWK], input=sql, capture_output=True, text=True, check=True
    ).stdout
    assert honcho_cmd._parse_dump_counts(out) == {
        "workspaces": 1,
        "peers": 0,
        "sessions": 1,
        "messages": 4,
        "documents": 0,
    }


def test_dump_counts_require_every_table() -> None:
    with pytest.raises(RuntimeFailure, match="lacks Honcho's tables: documents"):
        honcho_cmd._parse_dump_counts(
            "AGX_COUNT:public.workspaces:1\nAGX_COUNT:public.peers:1\n"
            "AGX_COUNT:public.sessions:1\nAGX_COUNT:public.messages:1\n"
            "AGX_COUNT:audit.documents:7\n"
        )


def test_backup_refuses_db_not_mounting_the_recorded_cluster(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM
) -> None:
    _key(config_path)
    _up(config_path)
    honcho_cmd.down(config_path=config_path)
    f = cfg.paths.host_data_dir / "docker-compose.yml"
    cluster = honcho_cmd.read_state(cfg)["cluster"]["dir"]
    f.write_text(f.read_text().replace(cluster, "c-20260101T000000Z-00000000"))
    with pytest.raises(UserError, match="does not mount the database"):
        honcho_cmd.backup(config_path=config_path, emit=False)
    assert "honcho-db" not in fake.running


def test_stale_partials_are_swept(cfg: AgentsConfig, config_path: Path, fake: FakeVM) -> None:
    _key(config_path)
    _up(config_path)
    stale = honcho_cmd.backups_dir(cfg) / ".g-20260101T000000Z-00000000.partial"
    stale.mkdir(parents=True)
    (stale / "honcho.dump").write_bytes(b"half")
    staged = compose.host_staging_dir(cfg) / "honcho-g-20260101T000000Z-00000000.dump"
    staged.parent.mkdir(parents=True, exist_ok=True)
    staged.write_bytes(b"half")
    honcho_cmd.backup(config_path=config_path, emit=False)
    assert not stale.exists() and not staged.exists()


# ---------------------------------------------------------------- restore safety


def test_failed_restore_leaves_the_running_stack_alone(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM
) -> None:
    _key(config_path)
    _up(config_path)
    gen = honcho_cmd.backup(config_path=config_path, emit=False)["generation"]
    before = honcho_cmd.read_state(cfg)
    compose_before = (cfg.paths.host_data_dir / "docker-compose.yml").read_text()
    fake.fail_restore = True
    with pytest.raises(RuntimeFailure, match="pg_restore"):
        honcho_cmd.restore(generation=gen, yes=True, config_path=config_path)
    after = honcho_cmd.read_state(cfg)
    assert after["cluster"] == before["cluster"]
    assert (cfg.paths.host_data_dir / "docker-compose.yml").read_text() == compose_before
    assert fake.running == set(compose.HONCHO_SERVICES)  # never stopped
    assert fake.containers == {}
    assert len(after["abandoned_clusters"]) == 1
    assert honcho_cmd.honcho_journals(cfg) == []


def test_restore_verifies_row_counts(cfg: AgentsConfig, config_path: Path, fake: FakeVM) -> None:
    _key(config_path)
    _up(config_path)
    gen = honcho_cmd.backup(config_path=config_path, emit=False)["generation"]
    before = honcho_cmd.read_state(cfg)["cluster"]
    fake.restore_drops_rows = True
    with pytest.raises(RuntimeFailure, match="row counts differ"):
        honcho_cmd.restore(generation=gen, yes=True, config_path=config_path)
    assert honcho_cmd.read_state(cfg)["cluster"] == before


def test_restore_after_destroy(cfg: AgentsConfig, config_path: Path, fake: FakeVM) -> None:
    """destroy keeps secrets and generations: a restore brings the data back."""
    _key(config_path)
    _up(config_path)
    honcho_cmd.destroy(yes=True, config_path=config_path)
    out = honcho_cmd.restore(generation="latest", yes=True, config_path=config_path)
    state = honcho_cmd.read_state(cfg)
    assert state["initialized"] and state["cluster"]["dir"] == out["cluster"]
    assert fake.clusters[out["cluster"]].counts == SAMPLE_COUNTS
    assert fake.running == set(compose.HONCHO_SERVICES)


# ---------------------------------------------------------------- recovery


def _journal(cfg: AgentsConfig, op: str, phases: list[str], **meta: Any) -> Any:
    from agx_cli.journal import Journal

    return Journal.begin(cfg.paths.host_data_dir, op, cfg.vm.name, phases, meta=meta)


def test_interrupted_restore_is_rolled_back(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM
) -> None:
    _key(config_path)
    _up(config_path)
    old = honcho_cmd.read_state(cfg)["cluster"]["dir"]
    cand = "c-20260101T000000Z-0000abcd"
    (honcho_cmd.postgres_dir(cfg) / cand).mkdir()
    fake.containers["agx-honcho-restore-0000abcd"] = cand
    _journal(
        cfg,
        honcho_cmd.RESTORE_OP,
        ["verified", "committed"],
        gen="g-20260101T000000Z-00000000",
        new_cluster=cand,
        container="agx-honcho-restore-0000abcd",
    )
    _up(config_path)
    state = honcho_cmd.read_state(cfg)
    assert state["cluster"]["dir"] == old
    assert state["abandoned_clusters"] == [cand]
    assert fake.containers == {}
    assert honcho_cmd.honcho_journals(cfg) == []


def test_interrupted_restore_after_its_commit_is_kept(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM
) -> None:
    _key(config_path)
    _up(config_path)
    cur = honcho_cmd.read_state(cfg)["cluster"]["dir"]
    _journal(cfg, honcho_cmd.RESTORE_OP, ["verified", "committed"], new_cluster=cur)
    _up(config_path)
    assert honcho_cmd.read_state(cfg)["cluster"]["dir"] == cur
    assert "abandoned_clusters" not in honcho_cmd.read_state(cfg)


def test_interrupted_upgrade_while_migrating_becomes_failed_upgrade(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM
) -> None:
    _key(config_path)
    _up(config_path)
    state = honcho_cmd.read_state(cfg)
    state["upgrading"] = {
        "generation": "g-20260101T000000Z-00000000",
        "old_images": state["images"],
        "new_images": {**state["images"], "app": APP_PIN_NEW},
    }
    state["images"] = {**state["images"], "app": APP_PIN_NEW}
    honcho_cmd.write_state(cfg, state)
    _journal(cfg, honcho_cmd.UPGRADE_OP, ["quiesced", "backed_up", "migrating", "committed"])
    with pytest.raises(UserError, match="restore g-20260101T000000Z-00000000"):
        _up(config_path)
    state = honcho_cmd.read_state(cfg)
    assert state["images"]["app"] == APP_PIN
    assert state["failed_upgrade"]["to"] == APP_PIN_NEW
    assert "upgrading" not in state
    assert honcho_cmd.honcho_journals(cfg) == []


def test_interrupted_backup_is_discarded(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM
) -> None:
    _key(config_path)
    _up(config_path)
    gen = "g-20260101T000000Z-00000000"
    partial = honcho_cmd.backups_dir(cfg) / f".{gen}.partial"
    partial.mkdir(parents=True)
    (partial / "honcho.dump").write_bytes(b"x")
    _journal(cfg, honcho_cmd.BACKUP_OP, ["dumped", "committed"], gen=gen)
    honcho_cmd.backup(config_path=config_path, emit=False)
    assert not partial.exists()
    assert honcho_cmd.honcho_journals(cfg) == []


def test_corrupt_honcho_journal_fails_closed(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM
) -> None:
    _key(config_path)
    _up(config_path)
    j = cfg.paths.host_data_dir / ".journal" / f"honcho-restore-{cfg.vm.name}-20260101T000000Z.json"
    j.write_text("{oops")
    with pytest.raises(UserError, match="unreadable"):
        _up(config_path)
    rows = {n: (st, d) for n, st, d in honcho_cmd.doctor_rows(cfg)}
    assert rows["honcho_journal"][0] == "warn"


# ---------------------------------------------------------------- upgrade guards


def test_upgrade_refuses_a_changed_embedding_model(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM
) -> None:
    _key(config_path)
    _up(config_path)
    c = cfg_mod.load(config_path)
    c.honcho.embedding.model = "other/embed-1024"  # same dims, other vectors
    cfg_mod.save(c, config_path)
    with pytest.raises(UserError, match="embedding model of this Honcho database is fixed"):
        honcho_cmd.upgrade(tag="v3.9.0", config_path=config_path)
    assert honcho_cmd.list_generations(cfg) == []


def test_upgrade_refuses_override_conflicts(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM, monkeypatch: pytest.MonkeyPatch
) -> None:
    _key(config_path)
    _up(config_path)
    monkeypatch.setattr(
        compose,
        "read_override_doc",
        lambda cfg: {"services": {"honcho-api": {"ports": ["8000:8000"]}}},
    )
    with pytest.raises(UserError, match="override"):
        honcho_cmd.upgrade(tag="v3.9.0", config_path=config_path)


def test_failed_upgrade_can_be_retried_forward(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM
) -> None:
    _key(config_path)
    _up(config_path)
    fake.fail_migrate = True
    with pytest.raises(RuntimeFailure):
        honcho_cmd.upgrade(tag="v3.9.0", config_path=config_path)
    first = honcho_cmd.read_state(cfg)["failed_upgrade"]["generation"]
    with pytest.raises(RuntimeFailure, match=f"restore {first}"):
        honcho_cmd.upgrade(tag="v3.9.0", config_path=config_path)  # first gen stays the point
    fake.fail_migrate = False
    fake.target_revision = "rev-390"
    out = honcho_cmd.upgrade(tag="v3.9.0", config_path=config_path)
    state = honcho_cmd.read_state(cfg)
    assert out["upgraded"] is True and "failed_upgrade" not in state
    assert state["images"]["app"] == APP_PIN_NEW and state["schema_revision"] == "rev-390"
    assert fake.running == set(compose.HONCHO_SERVICES)


def test_failed_upgrade_refuses_going_back_by_tag(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM
) -> None:
    _key(config_path)
    _up(config_path)
    fake.fail_migrate = True
    with pytest.raises(RuntimeFailure):
        honcho_cmd.upgrade(tag="v3.9.0", config_path=config_path)
    with pytest.raises(UserError, match="Restore the pre-upgrade backup"):
        honcho_cmd.upgrade(tag="v3.8.0", config_path=config_path)


def test_ctrl_c_while_migrating_records_the_failure(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM
) -> None:
    _key(config_path)
    _up(config_path)
    fake.fail_migrate = KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        honcho_cmd.upgrade(tag="v3.9.0", config_path=config_path)
    state = honcho_cmd.read_state(cfg)
    assert state["failed_upgrade"]["to"] == APP_PIN_NEW
    assert state["images"]["app"] == APP_PIN
    assert "honcho-api" not in fake.running
    assert honcho_cmd.honcho_journals(cfg) == []


def test_upgrade_failure_before_migrating_changes_nothing(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM, monkeypatch: pytest.MonkeyPatch
) -> None:
    _key(config_path)
    _up(config_path)

    def boom(*a: Any, **k: Any) -> Any:
        raise RuntimeFailure("disk full")

    monkeypatch.setattr(honcho_cmd, "backup_locked", boom)
    with pytest.raises(RuntimeFailure, match="before migrating"):
        honcho_cmd.upgrade(tag="v3.9.0", config_path=config_path)
    state = honcho_cmd.read_state(cfg)
    assert "failed_upgrade" not in state and state["images"]["app"] == APP_PIN
    _up(config_path)  # not blocked


# ---------------------------------------------------------------- destroy safety


def test_destroy_resumes_with_its_original_options(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM
) -> None:
    _key(config_path)
    _up(config_path)
    j = _journal(
        cfg, honcho_cmd.DESTROY_OP, ["backed_up", "removed", "deleted"], purge=True, no_backup=True
    )
    j.advance("backed_up")
    out = honcho_cmd.destroy(yes=True, config_path=config_path)  # no --purge on the retry
    assert out["final_backup"] is None and out["secrets_kept"] is False
    assert not honcho_cmd._state_path(cfg).exists()
    assert honcho_cmd.list_generations(cfg) == []
    assert honcho_cmd.honcho_journals(cfg) == []


def test_destroy_with_lost_state_needs_no_backup(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM
) -> None:
    _key(config_path)
    _up(config_path)
    honcho_cmd._state_path(cfg).unlink()
    with pytest.raises(UserError, match="--no-backup"):
        honcho_cmd.destroy(yes=True, config_path=config_path)
    assert honcho_cmd.postgres_dir(cfg).exists()
    with pytest.raises(UserError, match="is missing although Honcho data exists"):
        _up(config_path)
    honcho_cmd.destroy(yes=True, no_backup=True, config_path=config_path)
    assert not honcho_cmd.postgres_dir(cfg).exists()


# ---------------------------------------------------------------- storage


def test_ownership_is_repaired_once_after_a_rebuild(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM
) -> None:
    _key(config_path)
    _up(config_path)
    fake.offline_denied = 1  # a new VM maps the postgres user to another subuid
    _up(config_path)
    cluster = honcho_cmd.read_state(cfg)["cluster"]["dir"]
    assert fake.chowned == [f"{cfg.paths.vm_agents_root}/honcho/postgres/{cluster}"]
    assert any("sudo chown -R 100998:100998" in c for c in fake.calls)  # base + 999 - 1


# ---------------------------------------------------------------- lifecycle hooks (review fixes)


def test_snapshot_restore_refused_after_a_failed_upgrade(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM
) -> None:
    _key(config_path)
    _up(config_path)
    honcho_cmd.record_snapshot(cfg, "s1")
    fake.fail_migrate = True
    with pytest.raises(RuntimeFailure):
        honcho_cmd.upgrade(tag="v3.9.0", config_path=config_path)
    # the state's images are the old ones again, so only failed_upgrade can tell
    with pytest.raises(UserError, match="last Honcho upgrade failed"):
        honcho_cmd.check_snapshot_restore(cfg, "s1")


def test_snapshot_restore_refused_with_a_pending_operation(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM
) -> None:
    _key(config_path)
    _up(config_path)
    honcho_cmd.record_snapshot(cfg, "s1")
    _journal(cfg, honcho_cmd.DESTROY_OP, ["backed_up", "removed", "deleted"])
    with pytest.raises(UserError, match="agx honcho destroy"):
        honcho_cmd.check_snapshot_restore(cfg, "s1")


def test_after_snapshot_restore_failure_only_warns(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agx_cli import ui

    _key(config_path)
    _up(config_path)
    warnings: list[str] = []
    monkeypatch.setattr(ui, "warn", warnings.append)
    fake.auth = "open"
    honcho_cmd.after_snapshot_restore(cfg, lock_held=False)  # does not raise
    assert any("agx honcho up" in w for w in warnings)


def test_logs_redact_and_propagate_failure(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agx_cli import ui

    emitted: list[Any] = []
    monkeypatch.setattr(ui, "emit", lambda payload, human="": emitted.append(payload))
    monkeypatch.setattr(
        fake,
        "compose",
        lambda cfg, *a: _r("db url postgresql+psycopg://honcho:s3cret@honcho-db:5432/honcho\n"),
    )
    monkeypatch.setattr(honcho_cmd, "_compose", fake.compose)
    honcho_cmd.logs(config_path=config_path)
    assert "s3cret" not in emitted[0]["logs"]
    monkeypatch.setattr(honcho_cmd, "_compose", lambda cfg, *a: _r(rc=1, stderr="no such service"))
    with pytest.raises(RuntimeFailure, match="docker compose logs"):
        honcho_cmd.logs(config_path=config_path)


@pytest.mark.parametrize(
    "url", ["https://user:pw@llm.example.com/v1", "https://llm.example.com/v1?key=sk-x"]
)
def test_endpoint_urls_must_not_carry_credentials(url: str) -> None:
    import pydantic

    with pytest.raises(pydantic.ValidationError):
        cfg_mod.HonchoConfig(llm_base_url=url)
    with pytest.raises(pydantic.ValidationError):
        cfg_mod.HonchoEmbeddingConfig(base_url=url)


def test_upgrade_from_a_stopped_stack(cfg: AgentsConfig, config_path: Path, fake: FakeVM) -> None:
    """Migrations run with `compose run --no-deps`: the database must be up."""
    _key(config_path)
    _up(config_path)
    honcho_cmd.down(config_path=config_path)
    out = honcho_cmd.upgrade(tag="v3.9.0", config_path=config_path)
    assert out["upgraded"] is True
    assert honcho_cmd.read_state(cfg)["images"]["app"] == APP_PIN_NEW


def test_sigkill_inside_the_upgrade_start_still_allows_a_forward_retry(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM
) -> None:
    """Killed while `_run_up` ran for the upgrade: both an upgrade and an up
    journal are left. Recovery must settle both and stop the new api."""
    _key(config_path)
    _up(config_path)
    state = honcho_cmd.read_state(cfg)
    old = dict(state["images"])
    state["upgrading"] = {
        "generation": "g-20260101T000000Z-00000000",
        "old_images": old,
        "new_images": {**old, "app": APP_PIN_NEW},
    }
    honcho_cmd.write_state(cfg, state)
    _journal(cfg, honcho_cmd.UPGRADE_OP, ["quiesced", "backed_up", "migrating", "committed"])
    _journal(cfg, honcho_cmd.UP_OP, honcho_cmd.UP_PHASES)
    out = honcho_cmd.upgrade(tag="v3.9.0", config_path=config_path)
    assert out["upgraded"] is True
    assert "failed_upgrade" not in honcho_cmd.read_state(cfg)
    assert honcho_cmd.honcho_journals(cfg) == []


def test_recovered_failed_upgrade_stops_the_api(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM
) -> None:
    _key(config_path)
    _up(config_path)
    state = honcho_cmd.read_state(cfg)
    state["upgrading"] = {
        "generation": "g-20260101T000000Z-00000000",
        "old_images": state["images"],
        "new_images": {**state["images"], "app": APP_PIN_NEW},
    }
    honcho_cmd.write_state(cfg, state)
    _journal(cfg, honcho_cmd.UPGRADE_OP, ["quiesced", "backed_up", "migrating", "committed"])
    honcho_cmd.backup(config_path=config_path, emit=False)  # any entry point recovers
    assert "honcho-api" not in fake.running and "honcho-deriver" not in fake.running


def test_status_reports_an_unreadable_journal(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM
) -> None:
    _key(config_path)
    _up(config_path)
    j = cfg.paths.host_data_dir / ".journal" / f"honcho-up-{cfg.vm.name}-20260101T000000Z.json"
    j.write_text("{oops")
    out = honcho_cmd.status(config_path=config_path, emit=False)
    assert out["pending_operation"].startswith("unreadable journal")


# ---------------------------------------------------------------- second review round


def test_config_error_never_echoes_a_rejected_url(tmp_path: Path) -> None:
    p = tmp_path / "c.toml"
    p.write_text('[honcho]\nllm_base_url = "https://user:hunter2@llm.example.com/v1"\n')
    with pytest.raises(UserError) as e:
        cfg_mod.load(p)
    assert "hunter2" not in str(e.value) and "llm_base_url" in str(e.value)


def test_redact_quoted_input_value() -> None:
    out = honcho_cmd.redact("input_value='postgres://u:p w@h/db' more")
    assert "p w" not in out and "more" in out


def test_mount_arg_quotes_commas() -> None:
    assert honcho_cmd._mount_arg("/a/b", "/t") == "type=bind,source=/a/b,target=/t"
    assert honcho_cmd._mount_arg('/a,"b', "/t") == 'type=bind,"source=/a,""b",target=/t'


def test_pending_journal_alone_counts_as_installed(cfg: AgentsConfig, fake: FakeVM) -> None:
    """A restore interrupted after a destroy leaves only a journal and a
    candidate directory; migrate-data must still see Honcho."""
    assert not honcho_cmd.is_installed(cfg)
    _journal(cfg, honcho_cmd.RESTORE_OP, ["verified", "committed"])
    assert honcho_cmd.is_installed(cfg)


def test_recovery_keeps_the_journal_when_the_api_cannot_be_stopped(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM, monkeypatch: pytest.MonkeyPatch
) -> None:
    _key(config_path)
    _up(config_path)
    state = honcho_cmd.read_state(cfg)
    state["upgrading"] = {
        "generation": "g-20260101T000000Z-00000000",
        "old_images": state["images"],
        "new_images": {**state["images"], "app": APP_PIN_NEW},
    }
    honcho_cmd.write_state(cfg, state)
    _journal(cfg, honcho_cmd.UPGRADE_OP, ["quiesced", "backed_up", "migrating", "committed"])
    real = fake.compose
    monkeypatch.setattr(
        honcho_cmd,
        "_compose",
        lambda c, *a: _r(rc=1, stderr="daemon gone") if a[0] == "stop" else real(c, *a),
    )
    with pytest.raises(RuntimeFailure, match="stopping api/deriver"):
        honcho_cmd.backup(config_path=config_path, emit=False)
    assert [j.op for j in honcho_cmd.honcho_journals(cfg)] == [honcho_cmd.UPGRADE_OP]
    assert "upgrading" in honcho_cmd.read_state(cfg)


def test_upgrade_committed_but_journal_write_failed_keeps_running(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agx_cli.journal import Journal

    _key(config_path)
    _up(config_path)
    real = Journal.advance

    def advance(self: Journal, phase: str) -> None:
        if self.op == honcho_cmd.UPGRADE_OP and phase == "committed":
            raise OSError("disk full")
        real(self, phase)

    monkeypatch.setattr(Journal, "advance", advance)
    with pytest.raises(OSError):
        honcho_cmd.upgrade(tag="v3.9.0", config_path=config_path)
    state = honcho_cmd.read_state(cfg)
    assert state["images"]["app"] == APP_PIN_NEW and "failed_upgrade" not in state
    assert fake.running == set(compose.HONCHO_SERVICES)
    assert honcho_cmd.honcho_journals(cfg) == []


def test_restore_recovery_keeps_the_journal_when_the_container_stays(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM, monkeypatch: pytest.MonkeyPatch
) -> None:
    _key(config_path)
    _up(config_path)
    _journal(
        cfg,
        honcho_cmd.RESTORE_OP,
        ["verified", "committed"],
        new_cluster="c-20260101T000000Z-0000abcd",
        container="agx-honcho-restore-0000abcd",
    )
    real = fake.vm
    monkeypatch.setattr(
        honcho_cmd,
        "_vm",
        lambda c, *a: (
            _r(rc=1, stderr="cannot connect") if a[:2] == ("docker", "rm") else real(c, *a)
        ),
    )
    with pytest.raises(RuntimeFailure, match="removing the restore container"):
        _up(config_path)
    assert [j.op for j in honcho_cmd.honcho_journals(cfg)] == [honcho_cmd.RESTORE_OP]


def test_destroy_does_not_record_a_refused_removal(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM, monkeypatch: pytest.MonkeyPatch
) -> None:
    _key(config_path)
    _up(config_path)
    real = fake.compose
    monkeypatch.setattr(
        honcho_cmd,
        "_compose",
        lambda c, *a: _r(rc=1, stderr="busy") if a[0] == "rm" else real(c, *a),
    )
    with pytest.raises(RuntimeFailure, match="removing the Honcho containers"):
        honcho_cmd.destroy(yes=True, no_backup=True, config_path=config_path)
    (j,) = honcho_cmd.honcho_journals(cfg)
    assert not j.is_phase_done("removed")
    assert honcho_cmd.postgres_dir(cfg).exists()


def test_backup_refuses_a_running_db_that_is_not_the_recorded_one(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM
) -> None:
    _key(config_path)
    _up(config_path)
    fake.db().sysid = "999"
    with pytest.raises(UserError, match="not the database this deployment recorded"):
        honcho_cmd.backup(config_path=config_path, emit=False)
    assert honcho_cmd.list_generations(cfg) == []


def test_recovery_removes_an_orphaned_migration_container(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Seen on the live VM: the `compose run` migration of a killed upgrade
    kept running inside the VM. Recovery removes such one-off containers."""
    _key(config_path)
    _up(config_path)
    _journal(cfg, honcho_cmd.UPGRADE_OP, ["quiesced", "backed_up", "migrating", "committed"])
    real = fake.vm

    def vm(c: AgentsConfig, *a: str) -> MpResult:
        if a[:3] == ("docker", "ps", "-aq") and "label=agx.honcho=checker" in a:
            return _r("")
        if a[:3] == ("docker", "ps", "-aq"):
            assert "label=com.docker.compose.oneoff=True" in a
            return _r("run1\nother1\n")
        if a[:2] == ("docker", "inspect") and a[-1] in ("run1", "other1"):
            return _r("honcho-api\n" if a[-1] == "run1" else "hermes-coder\n")
        return real(c, *a)

    monkeypatch.setattr(honcho_cmd, "_vm", vm)
    honcho_cmd.backup(config_path=config_path, emit=False)
    assert "docker rm -f run1" in fake.calls
    assert "docker rm -f other1" not in fake.calls


def test_honcho_never_tightens_the_data_dir(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM
) -> None:
    """Regression (2026-12-06): state writes chmodded the data dir to 0700, so
    libvirt-qemu could no longer reach the VM disk and the VM didn't start
    after a host reboot. Honcho's own directories stay private."""
    import os

    os.chmod(cfg.paths.host_data_dir, 0o755)
    _key(config_path)
    _up(config_path)
    honcho_cmd.backup(config_path=config_path, emit=False)
    honcho_cmd.record_snapshot(cfg, "s1")
    assert stat.S_IMODE(cfg.paths.host_data_dir.stat().st_mode) == 0o755
    assert stat.S_IMODE(honcho_cmd.stack_dir(cfg).stat().st_mode) == 0o700
    assert stat.S_IMODE(honcho_cmd.backups_dir(cfg).stat().st_mode) == 0o700


# ---------------------------------------------------------------- P0: upgrade fence, tokenizer cache


def test_upgrade_checks_the_new_api_in_isolation_before_exposing_it(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM
) -> None:
    _key(config_path)
    _up(config_path)
    fake.calls.clear()
    honcho_cmd.upgrade(tag="v3.9.0", config_path=config_path)
    checker_run = next(
        i
        for i, c in enumerate(fake.calls)
        if c.startswith("docker run -d --name agx-honcho-check-")
    )
    api_up = next(
        i
        for i, c in enumerate(fake.calls)
        if c.startswith("compose up") and c.endswith("honcho-api")
    )
    assert checker_run < api_up  # the real api only after the isolated checks
    run = fake.calls[checker_run]
    assert "--network agents_agx-honcho-internal" in run and "agx.honcho=checker" in run
    assert APP_PIN_NEW in run
    assert fake.checkers == set()  # removed again
    assert fake.running == set(compose.HONCHO_SERVICES)


@pytest.mark.parametrize(
    "probe_bad, auth",
    [(True, None), (False, "AGX_AUTH:200:200\n"), (False, "AGX_AUTH:401:401\n")],
)
def test_upgrade_failing_in_the_checker_never_exposes_the_api(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM, probe_bad: bool, auth: str | None
) -> None:
    _key(config_path)
    _up(config_path)
    if probe_bad:
        fake.checker_probe_out = PROBE_OK.replace("z-ai/glm-5.3-flash", "openai/gpt-5.4-mini")
    fake.checker_auth = auth
    fake.calls.clear()
    with pytest.raises(RuntimeFailure, match="agx honcho restore g-"):
        honcho_cmd.upgrade(tag="v3.9.0", config_path=config_path)
    assert not any(c.startswith("compose up") and c.endswith("honcho-api") for c in fake.calls)
    assert "honcho-api" not in fake.running
    assert honcho_cmd.read_state(cfg)["failed_upgrade"]["to"] == APP_PIN_NEW
    assert fake.checkers == set()


def test_auth_verdict_needs_both_controls() -> None:
    assert honcho_cmd.auth_verdict("AGX_AUTH:401:200") is None
    assert honcho_cmd.auth_verdict("AGX_AUTH:403:200") is None
    assert "unauthenticated" in (honcho_cmd.auth_verdict("AGX_AUTH:200:200") or "")
    assert "positive control" in (honcho_cmd.auth_verdict("AGX_AUTH:401:500") or "")
    assert "did not run" in (honcho_cmd.auth_verdict("Traceback ...") or "")


def test_tokenizer_cache_is_fetched_once_and_removed_by_destroy(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM
) -> None:
    _key(config_path)
    _up(config_path)
    _up(config_path)
    assert fake.tokenizer_fetches == 1
    d = honcho_cmd.tokenizer_dir(cfg)
    assert stat.S_IMODE(d.stat().st_mode) == 0o755  # read by the app's subuid
    assert (d / "CACHEDIR.TAG").exists()
    doc = compose.load_compose(cfg.paths.host_data_dir / "docker-compose.yml")
    api = doc["services"]["honcho-api"]
    assert api["environment"]["TIKTOKEN_CACHE_DIR"] == "/tiktoken"
    assert any(v["target"] == "/tiktoken" and v["read_only"] for v in api["volumes"])
    honcho_cmd.destroy(yes=True, no_backup=True, config_path=config_path)
    assert not d.exists()


def test_recovery_removes_a_leftover_checker(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM
) -> None:
    _key(config_path)
    _up(config_path)
    fake.checkers.add("agx-honcho-check-0000abcd")
    _journal(cfg, honcho_cmd.UPGRADE_OP, ["quiesced", "backed_up", "migrating", "committed"])
    honcho_cmd.backup(config_path=config_path, emit=False)
    assert fake.checkers == set()


def test_doctor_warns_when_the_api_is_not_on_the_agents_network(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM
) -> None:
    _key(config_path)
    _up(config_path)
    fake.api_on_agent_net = False
    rows = {n: (st, d) for n, st, d in honcho_cmd.doctor_rows(cfg)}
    assert rows["honcho_running"][0] == "warn" and "agents' network" in rows["honcho_running"][1]


def test_redact_hides_jwts() -> None:
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJ3Ijoid3MifQ.c2lnbmF0dXJl"
    assert "eyJ3Ijoid3MifQ" not in honcho_cmd.redact(f"bearer {jwt} rejected")


# ---------------------------------------------------------------- guards for connected agents


def _connect(cfg: AgentsConfig, agent: str = "coder", status: str = "enabled") -> str:
    from agx_cli.memory import honcho as mh

    ws = "agx-0123456789ab"
    mh._set_entry(cfg, ws, agent=agent, ai_peer=agent, peer_name="alice", status=status)
    return ws


def test_destroy_refuses_while_agents_are_connected(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM
) -> None:
    _key(config_path)
    _up(config_path)
    _connect(cfg)
    with pytest.raises(UserError, match="still connected to Honcho: coder"):
        honcho_cmd.destroy(yes=True, no_backup=True, config_path=config_path)
    assert honcho_cmd.postgres_dir(cfg).exists()
    honcho_cmd.destroy(yes=True, no_backup=True, force=True, config_path=config_path)
    assert not honcho_cmd.postgres_dir(cfg).exists()


def test_restore_and_upgrade_wait_for_a_pending_memory_change(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM
) -> None:
    from agx_cli.memory import honcho as mh

    _key(config_path)
    _up(config_path)
    gen = honcho_cmd.backup(config_path=config_path, emit=False)["generation"]
    _journal(cfg, mh.ENABLE_OP, mh.ENABLE_PHASES)
    with pytest.raises(UserError, match="agx memory enable honcho agents"):
        honcho_cmd.restore(generation=gen, yes=True, config_path=config_path)
    with pytest.raises(UserError, match="agx memory enable honcho"):
        honcho_cmd.upgrade(tag="v3.9.0", config_path=config_path)
    honcho_cmd.record_snapshot(cfg, "s1")
    with pytest.raises(UserError, match="agx memory enable honcho"):
        honcho_cmd.check_snapshot_restore(cfg, "s1")


def test_restore_prompt_names_connected_agents(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agx_cli import ui

    _key(config_path)
    _up(config_path)
    gen = honcho_cmd.backup(config_path=config_path, emit=False)["generation"]
    _connect(cfg)
    prompts: list[str] = []
    monkeypatch.setattr(ui, "confirm", lambda p, default=False: prompts.append(p) or False)
    with pytest.raises(UserError, match="aborted"):
        honcho_cmd.restore(generation=gen, config_path=config_path)
    assert "memories of coder go back" in prompts[0]


def test_checker_refuses_a_network_that_is_not_internal(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM
) -> None:
    _key(config_path)
    _up(config_path)
    fake.internal_net_ok = False
    with pytest.raises(RuntimeFailure, match="not agx's internal Honcho network"):
        honcho_cmd.upgrade(tag="v3.9.0", config_path=config_path)
    assert "honcho-api" not in fake.running


def test_checker_that_cannot_be_removed_blocks_the_commit(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM
) -> None:
    _key(config_path)
    _up(config_path)
    fake.checker_rm_fails = True
    with pytest.raises(RuntimeFailure, match="could not remove the check container"):
        honcho_cmd.upgrade(tag="v3.9.0", config_path=config_path)
    assert "failed_upgrade" in honcho_cmd.read_state(cfg)
    fake.checker_rm_fails = False
    honcho_cmd.backup(config_path=config_path, emit=False)  # any command sweeps it
    assert fake.checkers == set()


def test_checker_runs_loopback_only_with_production_limits(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM
) -> None:
    _key(config_path)
    _up(config_path)
    fake.calls.clear()
    honcho_cmd.upgrade(tag="v3.9.0", config_path=config_path)
    run = next(c for c in fake.calls if c.startswith("docker run -d --name agx-honcho-check-"))
    assert "--host 127.0.0.1" in run and "--memory 1g" in run and "--pids-limit" in run


def test_upgrade_of_a_deployment_without_tokenizer_cache(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM
) -> None:
    """A deployment from before the cache: the upgrade fetches it before the new
    fragments (which mount it) are used."""
    import shutil

    _key(config_path)
    _up(config_path)
    shutil.rmtree(honcho_cmd.tokenizer_dir(cfg))
    fake.tokenizer_cached = False
    fake.calls.clear()
    honcho_cmd.upgrade(tag="v3.9.0", config_path=config_path)
    fetch = next(i for i, c in enumerate(fake.calls) if "import tiktoken" in c and "bridge" in c)
    migrate = next(i for i, c in enumerate(fake.calls) if "provision_db.py" in c)
    assert fetch < migrate


@pytest.mark.parametrize(
    "out, problem",
    [
        ("AGX_AUTH:401:200:200:401", None),
        ("AGX_AUTH:401:200:-:-", None),
        ("AGX_AUTH:401:200:401:401", "refused by its own workspace"),
        ("AGX_AUTH:401:200:200:200", "accepted by another workspace"),
    ],
)
def test_auth_verdict_workspace_key_controls(out: str, problem: str | None) -> None:
    got = honcho_cmd.auth_verdict(out)
    assert (got is None) if problem is None else (problem in (got or ""))


def test_recovery_of_a_committed_upgrade_says_so(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agx_cli import ui

    _key(config_path)
    _up(config_path)
    state = honcho_cmd.read_state(cfg)
    _journal(
        cfg,
        honcho_cmd.UPGRADE_OP,
        ["quiesced", "backed_up", "migrating", "committed"],
        new_images=state["images"],  # committed: the new pins are already recorded
    )
    warnings: list[str] = []
    monkeypatch.setattr(ui, "warn", warnings.append)
    honcho_cmd.backup(config_path=config_path, emit=False)
    assert any("had committed" in w for w in warnings)


def test_destroy_force_survives_a_corrupt_registry(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM
) -> None:
    from agx_cli.memory import honcho as mh

    _key(config_path)
    _up(config_path)
    mh.registry_path(cfg).parent.mkdir(parents=True, exist_ok=True)
    mh.registry_path(cfg).write_text("{oops")
    with pytest.raises(UserError, match="not valid JSON"):
        honcho_cmd.destroy(yes=True, no_backup=True, config_path=config_path)
    honcho_cmd.destroy(yes=True, no_backup=True, force=True, config_path=config_path)


def test_destroy_waits_for_a_pending_memory_change(
    cfg: AgentsConfig, config_path: Path, fake: FakeVM
) -> None:
    """Destroying the server under a half-finished `memory disable --purge`
    used to strand its journal for good."""
    from agx_cli.memory import honcho as mh

    _key(config_path)
    _up(config_path)
    _journal(cfg, mh.DISABLE_OP, mh.DISABLE_PHASES)
    with pytest.raises(UserError, match="agx memory disable"):
        honcho_cmd.destroy(yes=True, no_backup=True, force=True, config_path=config_path)
    assert honcho_cmd.postgres_dir(cfg).exists()
