"""agx memory enable/disable honcho against a fake agent and a fake Honcho api.

The fake keeps what the real ones would hold: the agent's config.yaml
provider, its honcho.json block, the installed plugin build, and Honcho's
workspaces. Every call is logged, so order can be asserted (the provider
switch must come after the access check).
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any

import pytest

from agx_cli import compose_runner, hermes_config, honcho_cmd, memory
from agx_cli import config as cfg_mod
from agx_cli.config import AgentsConfig, HostConfig, PathsConfig, VmConfig, VmRuntimeConfig
from agx_cli.errors import RuntimeFailure, UserError
from agx_cli.journal import Journal
from agx_cli.memory import honcho as mh
from agx_cli.mp import MpResult

AGENT = "coder"


def _r(stdout: str = "", rc: int = 0) -> MpResult:
    return MpResult(stdout=stdout, stderr="", returncode=rc)


class Fake:
    def __init__(self) -> None:
        self.provider: str | None = None
        self.block: dict[str, Any] | None = None
        self.before: dict[str, Any] | None = None
        self.plugin_sha: str | None = None
        self.plugin_enabled = False
        self.env: list[str] = []
        self.other_plugin = False
        self.malformed = False
        self.workspaces: dict[str, str] = {}  # id -> uid
        self.configs: dict[str, dict[str, Any]] = {}
        self.foreign_status = 401
        self.calls: list[str] = []
        self.restarts = 0

    # --- agent
    def agent(
        self,
        cfg: AgentsConfig,
        agent: str,
        *cmd: str,
        stdin: bytes | None = None,
        root: bool = False,
    ) -> MpResult:
        text = " ".join(cmd)
        if "AGX_INSPECT" in text:
            self.calls.append("inspect")
            out: dict[str, Any] = {
                "provider": self.provider,
                "other_config": False,
                "other_honcho_plugin": self.other_plugin,
                "env": self.env,
                "installer_ok": True,
            }
            if self.malformed:
                out["honcho_json"] = {"malformed": True}
            elif self.block is not None:
                out["honcho_json"] = {"block": True, "workspace": self.block.get("workspace")}
            if self.plugin_sha is not None:
                out["plugin_sha"] = self.plugin_sha
                out["plugin_version"] = "1.3.0"
            return _r("AGX_INSPECT:" + json.dumps(out) + "\n")
        if "hermes plugins install honcho" in text:
            self.calls.append("install " + text.split("--ref ")[1].split()[0])
            self.plugin_sha = mh.PLUGIN_SHA
            return _r()
        if "hermes plugins enable honcho" in text:
            self.calls.append("plugin-enable")
            self.plugin_enabled = True
            return _r()
        if "hermes plugins disable honcho" in text:
            self.calls.append("plugin-disable")
            self.plugin_enabled = False
            return _r()
        if "AGX_VERIFY" in text:
            self.calls.append("verify")
            b = self.block or {}
            out = {
                "base_url": b.get("baseUrl"),
                "workspace": b.get("workspace"),
                "schema": b.get("schemaVersion"),
                "own": 200 if b.get("workspace") in self.workspaces else 404,
                "anonymous": 401,
                "foreign": self.foreign_status,
            }
            return _r("AGX_VERIFY:" + json.dumps(out) + "\n")
        if "AGX_HJ" in text:  # restore/remove mode
            self.calls.append("honcho-json-restore")
            self.block = (
                (self.before or {}).get("block") if (self.before or {}).get("had_block") else None
            )
            self.before = None
            return _r('AGX_HJ:{"ok": true}\n')
        if "hermes memory status" in text:
            self.calls.append("memory-status")
            if self.provider == "honcho" and self.plugin_enabled:
                return _r(
                    "  Provider:  honcho\n\n  Plugin:    installed ✓\n  Status:    available ✓\n"
                )
            return _r("  Provider:  (none — built-in only)\n")
        raise AssertionError(f"unexpected agent command: {text[:80]}")

    def pipe_key(self, cfg: AgentsConfig, agent: str, ws: str, writer_args: str) -> MpResult:
        p = json.loads(writer_args)
        self.calls.append("honcho-json-write")
        if self.before is None:
            self.before = {"had_block": self.block is not None, "block": self.block}
        self.block = {
            "schemaVersion": 2,
            "apiKey": "eyJminted.in.vm",
            "baseUrl": p["base_url"],
            "workspace": p["workspace"],
            "aiPeer": p["ai_peer"],
            "peerName": p["peer_name"],
            "enabled": True,
        }
        return _r('AGX_HJ:{"ok": true}\n')

    # --- honcho api
    def api(self, cfg: AgentsConfig, script: str) -> MpResult:
        if "AGX_WS" in script:
            p = json.loads(
                ast.literal_eval(script.split("P = json.loads(", 1)[1].split(")\n", 1)[0])
            )
            ws = p["workspace"]
            self.calls.append("workspace " + ws)
            if p["must_be_new"] and ws in self.workspaces:
                return _r('AGX_WS:{"error": "exists"}\n')
            self.workspaces.setdefault(ws, "uid-" + ws)
            self.configs[ws] = {
                "custom_instructions": p["instructions"],
                "peer_card": {"custom_instructions": p["card_instructions"]},
            }
            out = {"status": 200, "uid": self.workspaces[ws], "configuration": self.configs[ws]}
            return _r("AGX_WS:" + json.dumps(out) + "\n")
        if "AGX_PROBE" in script:
            ws = ast.literal_eval(script.split("ws = ", 1)[1].split("\n", 1)[0])
            self.workspaces[ws] = "uid-probe"
            return _r('AGX_PROBE:{"status": 201}\n')
        if "AGX_DEL" in script:
            ws = ast.literal_eval(script.split("ws = ", 1)[1].split("\n", 1)[0])
            self.calls.append("delete " + ws)
            self.workspaces.pop(ws, None)
            return _r('AGX_DEL:{"gone": true}\n')
        raise AssertionError("unexpected api script")

    # --- config.yaml
    def read_doc(self, cfg: AgentsConfig, agent: str, profile: str | None = None) -> Any:
        return {"memory": {"provider": self.provider}} if self.provider else {"memory": {}}

    def write_atomically(
        self, cfg: AgentsConfig, agent: str, doc: Any, profile: str | None = None
    ) -> None:
        self.calls.append("provider " + str((doc.get("memory") or {}).get("provider")))
        self.provider = (doc.get("memory") or {}).get("provider")

    def restart(self, cfg: AgentsConfig, *svcs: str) -> MpResult:
        self.calls.append("restart")
        self.restarts += 1
        return _r()


@pytest.fixture
def cfg(tmp_path: Path) -> AgentsConfig:
    data = tmp_path / "data"
    data.mkdir()
    return AgentsConfig(
        vm=VmConfig(backend="libvirt"),
        paths=PathsConfig(host_data_dir=str(data)),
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
def fake(monkeypatch: pytest.MonkeyPatch) -> Fake:
    f = Fake()
    monkeypatch.setattr(mh, "_agent", f.agent)
    monkeypatch.setattr(mh, "_api", f.api)
    monkeypatch.setattr(mh, "_pipe_key", f.pipe_key)
    monkeypatch.setattr(hermes_config, "read_doc", f.read_doc)
    monkeypatch.setattr(hermes_config, "write_atomically", f.write_atomically)
    monkeypatch.setattr(compose_runner, "restart", f.restart)
    monkeypatch.setattr(memory, "_require_hermes", lambda cfg, name: None)
    monkeypatch.setattr(honcho_cmd, "read_state", lambda cfg: {"initialized": True})
    monkeypatch.setattr(honcho_cmd, "honcho_journals", lambda cfg: [])
    monkeypatch.setattr(honcho_cmd, "api_reachable_for_agents", lambda cfg: True)
    monkeypatch.setattr(honcho_cmd, "read_secrets", lambda cfg: {"deployment_id": "d1"})
    return f


@pytest.fixture(autouse=True)
def _assume_yes(monkeypatch: pytest.MonkeyPatch) -> None:
    from agx_cli import ui

    monkeypatch.setattr(ui, "is_yes", lambda: True)


def _enable(config_path: Path, **opts: Any) -> dict[str, Any]:
    return memory.enable("honcho", AGENT, config_path=config_path, **opts)


def _disable(config_path: Path, purge: bool = False) -> None:
    memory.disable(AGENT, purge=purge, config_path=config_path)


# ---------------------------------------------------------------- enable


def test_enable_switches_the_provider_only_after_the_access_check(
    cfg: AgentsConfig, config_path: Path, fake: Fake
) -> None:
    out = _enable(config_path, peer_name="alice")
    ws = out["workspace"]
    assert mh._WS_RE.fullmatch(ws)
    order = [c.split()[0] for c in fake.calls if c.split()[0] != "inspect"]
    assert order.index("install") < order.index("honcho-json-write") < order.index("plugin-enable")
    assert order.index("plugin-enable") < order.index("verify") < order.index("provider")
    assert order.index("provider") < order.index("restart")
    assert f"install {mh.PLUGIN_SHA}" in fake.calls  # pinned with --ref
    assert fake.restarts == 1
    assert fake.provider == "honcho"
    assert fake.block and fake.block["baseUrl"] == "http://honcho-api:8000"
    assert fake.block["peerName"] == "alice" and fake.block["aiPeer"] == AGENT
    assert fake.configs[ws]["custom_instructions"] == mh.LANGUAGE_INSTRUCTIONS
    entry = mh.read_registry(cfg)["workspaces"][ws]
    assert entry["status"] == "enabled" and entry["uid"] == "uid-" + ws
    assert "apiKey" not in json.dumps(mh.read_registry(cfg))  # no key on the host
    assert memory.read_state(cfg, AGENT) == {"plugin": "honcho", "workspace": ws}
    assert mh.memory_journals(cfg) == []
    assert not any(ws.startswith("agx-probe-") for ws in fake.workspaces)  # probe deleted


def test_enable_twice_is_a_no_op(cfg: AgentsConfig, config_path: Path, fake: Fake) -> None:
    ws = _enable(config_path, peer_name="alice")["workspace"]
    fake.calls.clear()
    out = _enable(config_path)  # peer name comes from the registry
    assert out == {"workspace": ws, "status": "enabled", "changed": False}
    assert "restart" not in fake.calls


@pytest.mark.parametrize(
    "peer, match",
    [(None, "--peer-name is required"), ("al ice", "letters, digits"), ("+46701234567", "phone")],
)
def test_peer_name_rules(config_path: Path, fake: Fake, peer: str | None, match: str) -> None:
    with pytest.raises(UserError, match=match):
        _enable(config_path, **({"peer_name": peer} if peer is not None else {}))
    assert fake.calls == []


def test_consent_declined_changes_nothing(
    cfg: AgentsConfig, config_path: Path, fake: Fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agx_cli import ui

    monkeypatch.setattr(ui, "confirm", lambda prompt, default=False: False)
    with pytest.raises(UserError, match="aborted"):
        memory.enable("honcho", AGENT, peer_name="alice", config_path=config_path)
    assert fake.calls == [] and mh.read_registry(cfg)["workspaces"] == {}


def test_other_backend_needs_replace(cfg: AgentsConfig, config_path: Path, fake: Fake) -> None:
    fake.provider = "holographic"
    with pytest.raises(UserError, match="--replace"):
        _enable(config_path, peer_name="alice")
    out = _enable(config_path, peer_name="alice", replace=True)
    assert out["replaced"] == "holographic" and fake.provider == "honcho"


@pytest.mark.parametrize(
    "setup, match",
    [
        (lambda f: setattr(f, "env", ["HONCHO_API_KEY"]), "HONCHO_API_KEY"),
        (lambda f: setattr(f, "other_plugin", True), "hermes-honcho-plugin"),
        (lambda f: setattr(f, "plugin_sha", "0" * 40), "different Honcho plugin build"),
        (lambda f: setattr(f, "malformed", True), "not valid JSON"),
        (lambda f: setattr(f, "block", {"workspace": "mine"}), "not by agx"),
        (lambda f: setattr(f, "provider", "openviking"), "openviking"),
    ],
)
def test_preflight_refusals_change_nothing(
    cfg: AgentsConfig, config_path: Path, fake: Fake, setup: Any, match: str
) -> None:
    setup(fake)
    with pytest.raises(UserError, match=match):
        _enable(config_path, peer_name="alice", replace=True)
    assert [c for c in fake.calls if c != "inspect"] == []
    assert mh.read_registry(cfg)["workspaces"] == {}


def test_enable_refuses_when_honcho_is_not_usable(
    config_path: Path, fake: Fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(honcho_cmd, "api_reachable_for_agents", lambda cfg: False)
    with pytest.raises(UserError, match="not reachable"):
        _enable(config_path, peer_name="alice")
    monkeypatch.setattr(
        honcho_cmd,
        "read_state",
        lambda cfg: {"initialized": True, "failed_upgrade": {"generation": "g"}},
    )
    with pytest.raises(UserError, match="upgrade failed"):
        _enable(config_path, peer_name="alice")


def test_failed_access_check_rolls_back_before_the_switch(
    cfg: AgentsConfig, config_path: Path, fake: Fake
) -> None:
    fake.foreign_status = 200  # the key could read another workspace
    with pytest.raises(RuntimeFailure, match="another workspace answered 200"):
        _enable(config_path, peer_name="alice")
    assert fake.provider is None  # never switched
    assert fake.block is None and not fake.plugin_enabled  # honcho.json restored, plugin off
    ((ws, entry),) = mh.read_registry(cfg)["workspaces"].items()
    assert entry["status"] == "detached"
    assert mh.memory_journals(cfg) == []
    assert "restart" not in fake.calls
    fake.foreign_status = 401
    assert _enable(config_path, peer_name="alice")["workspace"] == ws  # reused next time


def test_an_interrupted_enable_resumes_with_the_same_workspace(
    cfg: AgentsConfig, config_path: Path, fake: Fake
) -> None:
    ws = "agx-0123456789ab"
    mh._set_entry(cfg, ws, agent=AGENT, ai_peer=AGENT, peer_name="alice", status="pending")
    j = Journal.begin(
        cfg.paths.host_data_dir,
        mh.ENABLE_OP,
        AGENT,
        mh.ENABLE_PHASES,
        meta={"peer_name": "alice", "previous_provider": None, "workspace": ws},
    )
    j.advance("reserved")
    with pytest.raises(UserError, match="can't change"):
        _enable(config_path, peer_name="bob")
    assert _enable(config_path, peer_name="alice")["workspace"] == ws


def test_workspace_created_by_someone_else_is_not_adopted(
    cfg: AgentsConfig, config_path: Path, fake: Fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mh.secrets_mod, "token_hex", lambda n: "0123456789ab"[: 2 * n])
    fake.workspaces["agx-0123456789ab"] = "uid-x"
    with pytest.raises(UserError, match="refusing to adopt"):
        _enable(config_path, peer_name="alice")
    assert fake.provider is None


# ---------------------------------------------------------------- disable


def test_disable_returns_to_built_in_memory_provider_first(
    cfg: AgentsConfig, config_path: Path, fake: Fake
) -> None:
    fake.provider = "holographic"
    ws = _enable(config_path, peer_name="alice", replace=True)["workspace"]
    fake.calls.clear()
    _disable(config_path)
    assert fake.calls.index("provider None") < fake.calls.index("honcho-json-restore")
    assert fake.provider is None and fake.block is None and not fake.plugin_enabled
    assert memory.read_state(cfg, AGENT) is None
    assert mh.read_registry(cfg)["workspaces"][ws]["status"] == "detached"
    assert ws in fake.workspaces  # the workspace stays


def test_disable_purge_deletes_the_workspace(
    cfg: AgentsConfig, config_path: Path, fake: Fake
) -> None:
    ws = _enable(config_path, peer_name="alice")["workspace"]
    _disable(config_path, purge=True)
    assert ws not in fake.workspaces
    assert mh.read_registry(cfg)["workspaces"][ws]["status"] == "purged"


def test_other_backends_refused_while_honcho_owns_the_slot(config_path: Path, fake: Fake) -> None:
    _enable(config_path, peer_name="alice")
    with pytest.raises(UserError, match="connected to Honcho"):
        memory.enable("holographic", AGENT, config_path=config_path)


def test_honcho_only_options_are_refused_elsewhere(config_path: Path, fake: Fake) -> None:
    with pytest.raises(UserError, match="Honcho only"):
        memory.enable("holographic", AGENT, peer_name="alice", config_path=config_path)


# ---------------------------------------------------------------- state files


def test_registry_and_memory_state_fail_closed(cfg: AgentsConfig) -> None:
    mh.registry_path(cfg).parent.mkdir(parents=True)
    mh.registry_path(cfg).write_text("{oops")
    with pytest.raises(UserError, match="not valid JSON"):
        mh.read_registry(cfg)
    memory.state_path(cfg, AGENT).write_text("{oops")
    with pytest.raises(UserError, match="not valid JSON"):
        memory.read_state(cfg, AGENT)


def test_honcho_registry_is_not_an_agent_record(
    cfg: AgentsConfig, config_path: Path, fake: Fake
) -> None:
    _enable(config_path, peer_name="alice")
    names = [p.name for p in (cfg.paths.host_data_dir / ".memory-state").glob("*.json")]
    assert names == [f"{AGENT}.json"]
