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
DUMP_BYTES = b"PGDMP-fake-custom-format-archive"


def _r(stdout: str = "", rc: int = 0, stderr: str = "") -> MpResult:
    return MpResult(stdout=stdout, stderr=stderr, returncode=rc)


class FakeVM:
    def __init__(self, cfg: AgentsConfig) -> None:
        self.cfg = cfg
        self.running: set[str] = set()
        self.initialised: dict[str, str] = {}  # cluster -> system identifier
        self.dims = [1536, 1536]
        self.revision = "rev-380"
        self.counts = {"workspaces": 1, "peers": 3, "sessions": 2, "messages": 10, "documents": 5}
        self.probe_out = PROBE_OK
        self.auth = "401"
        self.pulls: list[str] = []
        self.digests = {
            APP_TAG: APP_PIN,
            "pgvector/pgvector:pg15": DB_PIN,
            "ghcr.io/plastic-labs/honcho:v3.9.0": APP_PIN_NEW,
        }
        self.fail_migrate = False
        self.calls: list[str] = []
        self._sysid = 7000

    # --- helpers
    def cluster_in_compose(self) -> str:
        doc = compose.load_compose(self.cfg.paths.host_data_dir / "docker-compose.yml")
        src = doc["services"]["honcho-db"]["volumes"][0]["source"]
        return src.rsplit("/", 1)[-1]

    def host_cluster(self, name: str) -> Path:
        return self.cfg.paths.host_data_dir / "honcho" / "postgres" / name

    # --- primitives
    def vm(self, cfg: AgentsConfig, *argv: str) -> MpResult:
        self.calls.append(" ".join(argv))
        if argv[:2] == ("docker", "pull"):
            self.pulls.append(argv[2])
            return _r() if argv[2] in self.digests else _r(rc=1, stderr="not found")
        if argv[:3] == ("docker", "image", "inspect"):
            return _r(json.dumps([self.digests[argv[3]]]))
        if argv[0] == "mountpoint":
            return _r()
        if argv[0] == "test":
            return _r()
        if argv[0] == "findmnt":
            return _r("/\n")
        if argv[:3] == ("docker", "network", "ls"):
            return _r("net123\n")
        if argv[:3] == ("docker", "network", "inspect"):
            return _r("0\n")
        if argv[:3] == ("docker", "network", "rm"):
            self.network_removed = True
            return _r()
        if argv[:2] == ("sudo", "rm"):
            import shutil

            target = argv[-1]
            rel = target.replace(str(self.cfg.paths.vm_agents_root) + "/", "")
            shutil.rmtree(self.cfg.paths.host_data_dir / rel, ignore_errors=True)
            return _r()
        return _r()

    def compose(self, cfg: AgentsConfig, *args: str) -> MpResult:
        self.calls.append("compose " + " ".join(args))
        if args[0] == "up":
            svc = args[-1]
            if svc == "honcho-db":
                cluster = self.cluster_in_compose()
                d = self.host_cluster(cluster)
                if not d.is_dir():
                    return _r(rc=1, stderr="bind source path does not exist")
                if cluster not in self.initialised:
                    (d / "PG_VERSION").write_text("15")
                    self._sysid += 1
                    self.initialised[cluster] = str(self._sysid)
            self.running.add(svc)
            return _r()
        if args[0] == "stop":
            for s in args[1:]:
                self.running.discard(s)
            return _r()
        if args[0] == "rm":
            for s in args:
                self.running.discard(s)
            return _r()
        if args[0] == "ps":
            rows = [
                {"Service": s, "State": "running", "Health": "healthy"}
                for s in sorted(self.running)
            ]
            return _r("\n".join(json.dumps(r) for r in rows))
        if args[0] == "exec" and "pg_controldata" in args:
            return _r(
                f"Database system identifier:           {self.initialised[self.cluster_in_compose()]}\n"
            )
        if args[0] == "run":
            if "scripts/provision_db.py" in args:
                return _r(rc=1, stderr="migration failed") if self.fail_migrate else _r()
            if "scripts/configure_embeddings.py" in args:
                self.dims = [1024, 1024]
                return _r()
        return _r()

    def compose_stdin(self, cfg: AgentsConfig, data: bytes, *args: str) -> MpResult:
        text = data.decode()
        if "AGX_PROBE" in text:
            return _r(self.probe_out)
        if "AGX_AUTH" in text:
            return _r(f"AGX_AUTH:{self.auth}\n")
        if "server_version_num" in text:
            return _r("150010\n")
        if "alembic_version" in text:
            return _r(f"{self.revision}\n{self.dims[0]}|{self.dims[1]}\n2\n")
        if "count(*) from workspaces" in text:
            return _r("\n".join(str(self.counts[t]) for t in honcho_cmd._COUNT_TABLES) + "\n")
        return _r("1\n")

    def sh(self, cfg: AgentsConfig, script: str) -> MpResult:
        if "PG_VERSION" in script and "echo missing" in script:
            name = re.search(r"/postgres/(c-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8})", script).group(1)
            d = self.host_cluster(name)
            if not d.exists():
                return _r("missing\n")
            if name in self.initialised:
                return _r("initialised\n")
            return _r("empty\n" if not any(d.iterdir()) else "partial\n")
        if "pg_dump" in script:
            digest = hashlib.sha256(DUMP_BYTES).hexdigest()
            return _r(f"{digest}\n{len(DUMP_BYTES)}\n")
        if (
            "pg_restore -U" in script
            and "--single-transaction" in script
            and "createdb" not in script
        ):
            return _r()
        return _r()

    def transfer_from_vm(self, vm: str, vm_path: str, host_path: Path) -> MpResult:
        host_path.parent.mkdir(parents=True, exist_ok=True)
        host_path.write_bytes(DUMP_BYTES)
        return _r()

    def transfer_to_vm(self, host_path: Path, vm: str, vm_path: str) -> MpResult:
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
    assert state["cluster"]["system_identifier"] in fake.initialised.values()
    assert state["embedding"]["dims"] == 1024
    assert fake.dims == [1024, 1024]  # configure_embeddings ran on the fresh cluster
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
    fake.initialised.pop(cluster)
    with pytest.raises(UserError, match="Refusing to start an empty database"):
        _up(config_path)


def test_up_refuses_foreign_cluster(cfg: AgentsConfig, config_path: Path, fake: FakeVM) -> None:
    _key(config_path)
    _up(config_path)
    cluster = honcho_cmd.read_state(cfg)["cluster"]["dir"]
    fake.initialised[cluster] = "999"
    with pytest.raises(UserError, match="different database cluster"):
        _up(config_path)
    assert "honcho-db" not in fake.running


def test_up_stops_api_on_probe_mismatch(cfg: AgentsConfig, config_path: Path, fake: FakeVM) -> None:
    _key(config_path)
    fake.probe_out = PROBE_OK.replace("z-ai/glm-5.3-flash", "openai/gpt-5.4-mini")
    with pytest.raises(RuntimeFailure, match="resolved a different config"):
        _up(config_path)
    assert "honcho-api" not in fake.running


def test_up_refuses_open_api(cfg: AgentsConfig, config_path: Path, fake: FakeVM) -> None:
    _key(config_path)
    fake.auth = "open"
    with pytest.raises(RuntimeFailure, match="unauthenticated"):
        _up(config_path)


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
    assert dump.read_bytes() == DUMP_BYTES
    assert man["counts"] == fake.counts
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
    fake.counts = dict(fake.counts)  # restore reproduces the manifest's counts
    out = honcho_cmd.restore(generation=gen, yes=True, config_path=config_path)
    state = honcho_cmd.read_state(cfg)
    assert state["cluster"]["dir"] == out["cluster"] != old
    assert old in state["retired_clusters"]
    assert (honcho_cmd.postgres_dir(cfg) / old).is_dir()
    assert fake.running == set(compose.HONCHO_SERVICES)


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
