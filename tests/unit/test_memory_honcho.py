"""agx memory enable/disable honcho against a fake agent and a fake Honcho api.

The fake keeps what the real ones would hold: the agent's config.yaml
provider, its honcho.json block, the installed plugin build, and Honcho's
workspaces. Every call is logged, so order can be asserted (the provider
switch must come after the access check).
"""

from __future__ import annotations

import ast
import json
import re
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
        self.created = 0
        self.running = True

    def defuse(self, p: dict[str, Any]) -> MpResult:
        self.calls.append("defuse")
        b = self.block
        ws = b.get("workspace") if b else None
        if (
            b is not None
            and ws
            and re.fullmatch(r"agx-[0-9a-f]{12}", str(ws))
            and ws != p.get("keep")
            and "apiKey" in b
        ):
            del b["apiKey"]
            return _r("AGX_DEFUSE:" + json.dumps({"changed": True, "workspace": ws}) + "\n")
        return _r('AGX_DEFUSE:{"changed": false}\n')

    def run_as_root(self, cfg: AgentsConfig, svc: str, *cmd: str) -> MpResult:
        # a one-off container: works whether or not the agent runs
        assert "AGX_DEFUSE" in " ".join(cmd)
        return self.defuse(json.loads(cmd[-1]))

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
        if not self.running:
            return MpResult(stdout="", stderr="service is not running", returncode=1)
        if "AGX_DEFUSE" in text:
            return self.defuse(json.loads(cmd[-1]))
        if "AGX_INSPECT" in text:
            self.calls.append("inspect")
            out: dict[str, Any] = {
                "provider": self.provider,
                "other_config": False,
                "other_honcho_plugin": self.other_plugin,
                "env": self.env,
                "installer_ok": True,
                "plugin_enabled": self.plugin_enabled,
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
        if "AGX_URL" in text:
            b = self.block or {}
            return _r(
                "AGX_URL:"
                + json.dumps({"base_url": b.get("baseUrl"), "schema": b.get("schemaVersion")})
                + "\n"
            )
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
        if "AGX_HJ" in text and json.loads(cmd[-1]).get("mode") == "strip":
            self.calls.append("honcho-json-strip")
            p = json.loads(cmd[-1])
            ws = (self.block or {}).get("workspace")
            if ws and re.fullmatch(r"agx-[0-9a-f]{12}", ws) and ws != p.get("keep"):
                self.block = None
            self.before = None
            return _r('AGX_HJ:{"ok": true}\n')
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
            if (
                p.get("expect_uid")
                and ws in self.workspaces
                and self.workspaces[ws] != p["expect_uid"]
            ):
                return _r('AGX_WS:{"error": "replaced"}\n')
            if ws not in self.workspaces:
                self.created += 1
                self.workspaces[ws] = (
                    f"uid-{ws}" if self.created == 1 else f"uid-{ws}-{self.created}"
                )
            self.configs[ws] = {
                "custom_instructions": p["instructions"],
                "peer_card": {"custom_instructions": p["card_instructions"]},
            }
            out = {"status": 200, "uid": self.workspaces[ws], "configuration": self.configs[ws]}
            return _r("AGX_WS:" + json.dumps(out) + "\n")
        if "AGX_LIST" in script:
            bare = [
                w
                for w in self.workspaces
                if not (self.configs.get(w) or {}).get("custom_instructions")
            ]
            return _r(
                "AGX_BARE:" + json.dumps(bare) + "\nAGX_LIST:" + json.dumps(self.workspaces) + "\n"
            )
        if "AGX_PROBE" in script:
            ws = ast.literal_eval(script.split("ws = ", 1)[1].split("\n", 1)[0])
            existed = ws in self.workspaces
            self.workspaces.setdefault(ws, "uid-" + ws)
            out = {"status": 200 if existed else 201, "uid": self.workspaces[ws]}
            return _r("AGX_PROBE:" + json.dumps(out) + "\n")
        if "AGX_DEL" in script:
            p = json.loads(
                ast.literal_eval(script.split("P = json.loads(", 1)[1].split(")\n", 1)[0])
            )
            ws = p["workspace"]
            self.calls.append("delete " + ws)
            if ws in self.workspaces and not p.get("uid"):
                return _r('AGX_DEL:{"error": "no uid"}\n')
            if ws in self.workspaces and self.workspaces[ws] != p["uid"]:
                return _r('AGX_DEL:{"error": "replaced"}\n')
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
    monkeypatch.setattr(compose_runner, "run_as_root", f.run_as_root)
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
    monkeypatch.setattr(mh, "_STATUS_WAIT_S", 0.0)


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


# ---------------------------------------------------------------- review fixes (C1 code review)


def _journal(
    cfg: AgentsConfig, op: str, phases: list[str], done: list[str], **meta: Any
) -> Journal:
    j = Journal.begin(cfg.paths.host_data_dir, op, AGENT, phases, meta=meta)
    for ph in done:
        j.advance(ph)
    return j


def test_a_landed_switch_is_finished_forward_never_rolled_back(
    cfg: AgentsConfig, config_path: Path, fake: Fake
) -> None:
    """Killed after the config.yaml write but before its journal entry."""
    ws = "agx-0123456789ab"
    fake.workspaces[ws] = "uid-1"
    fake.block = {"schemaVersion": 2, "workspace": ws, "baseUrl": mh.BASE_URL}
    fake.plugin_sha, fake.plugin_enabled, fake.provider = mh.PLUGIN_SHA, True, "honcho"
    mh._set_entry(
        cfg, ws, agent=AGENT, ai_peer=AGENT, peer_name="alice", status="pending", uid="uid-1"
    )
    _journal(
        cfg,
        mh.ENABLE_OP,
        mh.ENABLE_PHASES,
        ["reserved", "workspace", "installed", "configured", "verified"],
        peer_name="alice",
        workspace=ws,
    )
    fake.calls.clear()
    out = _enable(config_path)
    assert out["status"] == "enabled"
    assert "honcho-json-restore" not in fake.calls and "verify" not in fake.calls
    assert fake.block["workspace"] == ws and fake.provider == "honcho"


def test_rollback_skips_when_the_switch_already_happened(
    cfg: AgentsConfig, config_path: Path, fake: Fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    def write_then_die(cfg: AgentsConfig, agent: str, doc: Any, profile: str | None = None) -> None:
        fake.provider = (doc.get("memory") or {}).get("provider")
        raise KeyboardInterrupt  # killed right after the rename

    monkeypatch.setattr(hermes_config, "write_atomically", write_then_die)
    with pytest.raises(KeyboardInterrupt):
        _enable(config_path, peer_name="alice")
    assert fake.block is not None and fake.plugin_enabled  # nothing undone
    (j,) = mh.memory_journals(cfg)
    assert j.is_phase_done("selected")
    monkeypatch.setattr(hermes_config, "write_atomically", fake.write_atomically)
    assert _enable(config_path)["status"] == "enabled"


def test_a_lost_create_reply_does_not_strand_the_retry(
    cfg: AgentsConfig, config_path: Path, fake: Fake
) -> None:
    ws = "agx-0123456789ab"
    fake.workspaces[ws] = "uid-1"  # created, but the answer never arrived
    mh._set_entry(
        cfg,
        ws,
        agent=AGENT,
        ai_peer=AGENT,
        peer_name="alice",
        status="pending",
        create_started=True,
    )
    _journal(cfg, mh.ENABLE_OP, mh.ENABLE_PHASES, ["reserved"], peer_name="alice", workspace=ws)
    assert _enable(config_path)["workspace"] == ws


def test_a_re_created_workspace_is_never_touched(
    cfg: AgentsConfig, config_path: Path, fake: Fake
) -> None:
    ws = _enable(config_path, peer_name="alice")["workspace"]
    fake.workspaces[ws] = "uid-someone-else"  # deleted and re-created under the same name
    fake.provider = None  # drifted, so enable repairs
    with pytest.raises(UserError, match="re-created"):
        _enable(config_path)
    assert fake.configs[ws]  # untouched by the refused run
    fake.provider = "honcho"
    with pytest.raises(UserError, match="re-created by someone else"):
        _disable(config_path, purge=True)
    assert ws in fake.workspaces


def test_resumed_disable_needs_the_same_purge_flag(
    cfg: AgentsConfig, config_path: Path, fake: Fake
) -> None:
    _enable(config_path, peer_name="alice")
    _journal(cfg, mh.DISABLE_OP, mh.DISABLE_PHASES, [], workspace=None, purge=True)
    with pytest.raises(UserError, match="started with --purge"):
        _disable(config_path)


def test_failed_rollback_keeps_the_journal(
    cfg: AgentsConfig, config_path: Path, fake: Fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake.foreign_status = 200
    real = fake.agent

    def agent(cfg: AgentsConfig, a: str, *cmd: str, **k: Any) -> MpResult:
        if "hermes plugins disable honcho" in " ".join(cmd):
            return _r(rc=1)  # plugin stays enabled
        return real(cfg, a, *cmd, **k)

    monkeypatch.setattr(mh, "_agent", agent)
    with pytest.raises(RuntimeFailure, match="another workspace"):
        _enable(config_path, peer_name="alice")
    assert [j.op for j in mh.memory_journals(cfg)] == [mh.ENABLE_OP]


def test_default_host_is_refused(
    config_path: Path, fake: Fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = fake.agent

    def agent(cfg: AgentsConfig, a: str, *cmd: str, **k: Any) -> MpResult:
        res = real(cfg, a, *cmd, **k)
        if "AGX_INSPECT" in " ".join(cmd):
            info = json.loads(res.stdout.split("AGX_INSPECT:", 1)[1])
            info["honcho_json"] = {"block": False, "workspace": None, "default_host": "hermes_work"}
            return _r("AGX_INSPECT:" + json.dumps(info) + "\n")
        return res

    monkeypatch.setattr(mh, "_agent", agent)
    with pytest.raises(UserError, match="defaultHost"):
        _enable(config_path, peer_name="alice")


def test_registry_rejects_unknown_status(cfg: AgentsConfig) -> None:
    mh.write_registry(
        cfg, {"version": 1, "workspaces": {"agx-0123456789ab": {"status": "enabeld"}}}
    )
    with pytest.raises(UserError, match="unknown status"):
        mh.read_registry(cfg)


def test_disable_a_hand_selected_honcho(cfg: AgentsConfig, config_path: Path, fake: Fake) -> None:
    fake.provider, fake.plugin_sha, fake.plugin_enabled = "honcho", "x", True
    fake.block = {"workspace": "theirs"}
    _disable(config_path)
    assert fake.provider is None and not fake.plugin_enabled
    assert fake.block == {"workspace": "theirs"}  # their honcho.json is not agx's to remove


def test_probe_name_that_already_exists_is_not_deleted(
    cfg: AgentsConfig, config_path: Path, fake: Fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mh.secrets_mod, "token_hex", lambda n: "a" * (2 * n))
    fake.workspaces["agx-probe-aaaaaaaaaaaa"] = "uid-foreign"
    with pytest.raises(RuntimeFailure, match="fresh probe workspace"):
        _enable(config_path, peer_name="alice")
    assert fake.workspaces["agx-probe-aaaaaaaaaaaa"] == "uid-foreign"


# ---------------------------------------------------------------- Plan-agent review fixes


def test_remove_needs_an_explicit_memory_choice(
    cfg: AgentsConfig, config_path: Path, fake: Fake
) -> None:
    from agx_cli import agents_cmd

    _enable(config_path, peer_name="alice")
    choose = lambda **k: agents_cmd.honcho_memory_choice(cfg, AGENT, **k)  # noqa: E731
    base = {"keep_data": False, "purge_memory": False, "keep_memory": False}
    with pytest.raises(UserError, match=r"--purge-memory .* or --keep-memory"):
        choose(**base, interactive=False)  # --yes alone never deletes
    assert choose(**{**base, "purge_memory": True}, interactive=False) == "purge"
    assert choose(**{**base, "keep_memory": True}, interactive=False) == "keep"
    assert choose(**{**base, "keep_data": True}, interactive=False) == "keep"
    with pytest.raises(UserError, match="exclude each other"):
        choose(**{**base, "purge_memory": True, "keep_memory": True}, interactive=False)
    _disable(config_path)  # keeps the workspace, detached: still asked (#H2)
    with pytest.raises(UserError, match="disconnected Honcho workspace"):
        choose(**base, interactive=False)
    _disable(config_path, purge=True)
    assert choose(**base, interactive=False) is None  # nothing left: no question


def test_disable_is_the_way_out_of_a_stuck_enable(
    cfg: AgentsConfig, config_path: Path, fake: Fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Honcho is down (enable can't finish); disable needs no Honcho."""
    ws = "agx-0123456789ab"
    fake.workspaces[ws] = "uid-1"
    fake.block = {"schemaVersion": 2, "workspace": ws, "baseUrl": mh.BASE_URL}
    fake.plugin_sha, fake.plugin_enabled, fake.provider = mh.PLUGIN_SHA, True, "honcho"
    mh._set_entry(
        cfg, ws, agent=AGENT, ai_peer=AGENT, peer_name="alice", status="pending", uid="uid-1"
    )
    _journal(
        cfg,
        mh.ENABLE_OP,
        mh.ENABLE_PHASES,
        ["reserved", "workspace", "installed", "configured", "verified", "selected"],
        peer_name="alice",
        workspace=ws,
    )

    def down(cfg: AgentsConfig, script: str) -> MpResult:
        raise AssertionError("disable must not need Honcho")

    monkeypatch.setattr(mh, "_api", down)
    _disable(config_path)
    assert fake.provider is None and fake.block is None and not fake.plugin_enabled
    assert mh.memory_journals(cfg) == []
    assert mh.read_registry(cfg)["workspaces"][ws]["status"] == "detached"


def test_a_detached_workspace_can_be_purged(
    cfg: AgentsConfig, config_path: Path, fake: Fake
) -> None:
    ws = _enable(config_path, peer_name="alice")["workspace"]
    _disable(config_path)
    _disable(config_path, purge=True)
    assert ws not in fake.workspaces
    assert mh.read_registry(cfg)["workspaces"][ws]["status"] == "purged"


# ---------------------------------------------------------------- the in-container scripts, run for real


def _run_writer(home: Path, mode: str, key: str = "", **p: Any) -> dict[str, Any]:
    import subprocess
    import sys

    params = {
        "mode": mode,
        "home": str(home),
        "workspace": "agx-0123456789ab",
        "base_url": mh.BASE_URL,
        "ai_peer": AGENT,
        "peer_name": "alice",
        **p,
    }
    res = subprocess.run(
        [sys.executable, "-I", "-c", mh.HONCHO_JSON_WRITER, json.dumps(params)],
        input=key + "\n",
        capture_output=True,
        text=True,
        check=True,
    )
    assert "eyJ" not in res.stdout + res.stderr  # never echoes the key
    return json.loads(res.stdout.split("AGX_HJ:", 1)[1])


KEY = "eyJhbGciOiJIUzI1NiJ9.eyJ3IjoiYWd4In0.c2ln"


def test_writer_writes_restores_and_replays_safely(tmp_path: Path) -> None:
    import stat

    hj = tmp_path / "honcho.json"
    user = {"hosts": {"hermes": {"workspace": "theirs"}, "other": {"x": 1}}, "logging": True}
    # restore never touches a block agx didn't write
    hj.write_text(json.dumps(user))
    assert _run_writer(tmp_path, "restore") == {"ok": True}
    assert json.loads(hj.read_text()) == user
    # fresh file: written 0600 with a before-image
    hj.unlink()
    (tmp_path / "honcho.json.agx.deadbeef").write_text("stale with key")
    assert _run_writer(tmp_path, "write", KEY) == {"ok": True}
    assert not (tmp_path / "honcho.json.agx.deadbeef").exists()  # stale temp swept
    d = json.loads(hj.read_text())
    assert d["hosts"]["hermes"]["apiKey"] == KEY and d["hosts"]["hermes"]["schemaVersion"] == 2
    assert stat.S_IMODE(hj.stat().st_mode) == 0o600
    # restore drops agx's block; a replay of restore is a no-op
    assert _run_writer(tmp_path, "restore") == {"ok": True}
    assert json.loads(hj.read_text())["hosts"] == {}
    assert _run_writer(tmp_path, "restore") == {"ok": True}
    # an existing user file keeps every other key; restore brings its block back
    hj.write_text(json.dumps({"hosts": {"other": {"x": 1}}, "logging": True}))
    assert _run_writer(tmp_path, "write", KEY) == {"ok": True}
    d = json.loads(hj.read_text())
    assert d["logging"] is True and d["hosts"]["other"] == {"x": 1}
    assert _run_writer(tmp_path, "restore") == {"ok": True}
    assert json.loads(hj.read_text()) == {"hosts": {"other": {"x": 1}}, "logging": True}


@pytest.mark.parametrize("key", ["", "not-a-jwt", "eyJonly.two"])
def test_writer_refuses_anything_but_a_jwt(tmp_path: Path, key: str) -> None:
    assert _run_writer(tmp_path, "write", key) == {"error": "no key"}
    assert not (tmp_path / "honcho.json").exists()


def test_writer_refuses_malformed_json(tmp_path: Path) -> None:
    (tmp_path / "honcho.json").write_text("{oops")
    assert _run_writer(tmp_path, "write", KEY) == {"error": "malformed"}
    assert (tmp_path / "honcho.json").read_text() == "{oops"


def test_verifier_never_follows_a_redirect_with_the_key(tmp_path: Path) -> None:
    """A redirecting server must not receive (or forward) the bearer token."""
    import http.server
    import subprocess
    import sys
    import threading

    seen: list[str | None] = []

    class Target(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen.append(self.headers.get("Authorization"))
            self.send_response(200)
            self.end_headers()

        do_POST = do_GET

        def log_message(self, *a: Any) -> None:
            pass

    target = http.server.HTTPServer(("127.0.0.1", 0), Target)

    class Redirector(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{target.server_port}/x")
            self.end_headers()

        def log_message(self, *a: Any) -> None:
            pass

    redirector = http.server.HTTPServer(("127.0.0.1", 0), Redirector)
    for srv in (target, redirector):
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        block = {
            "baseUrl": f"http://127.0.0.1:{redirector.server_port}",
            "workspace": "agx-0123456789ab",
            "apiKey": KEY,
            "schemaVersion": 2,
        }
        (tmp_path / "honcho.json").write_text(json.dumps({"hosts": {"hermes": block}}))
        res = subprocess.run(
            [
                sys.executable,
                "-I",
                "-c",
                mh.AGENT_VERIFY,
                json.dumps({"probe": "agx-probe-000000000000", "home": str(tmp_path)}),
            ],
            capture_output=True,
            text=True,
            check=True,
            env={"NO_PROXY": "*"},
        )
        out = json.loads(res.stdout.split("AGX_VERIFY:", 1)[1])
        assert (
            out["own"] == 302 and seen == []
        )  # answered by the redirect itself, nothing forwarded
        assert KEY not in res.stdout
    finally:
        target.shutdown()
        redirector.shutdown()


def test_key_pipeline_is_valid_bash(cfg: AgentsConfig, monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    from agx_cli import mp as mp_mod

    scripts: list[str] = []
    monkeypatch.setattr(mp_mod, "exec_bash", lambda vm, script, **k: scripts.append(script) or _r())
    monkeypatch.setattr(
        mh.compose_runner, "_base_argv", lambda cfg: ["docker", "compose", "-f", "/x/c.yml"]
    )
    mh._pipe_key(cfg, AGENT, "agx-0123456789ab", json.dumps({"mode": "write", "workspace": "it's"}))
    subprocess.run(["bash", "-n", "-c", scripts[0]], check=True)
    assert not re.search(r"eyJ[A-Za-z0-9_-]{5,}\.", scripts[0])  # no token in the command
    assert "| docker compose" in scripts[0]


# ---------------------------------------------------------------- C2: lifecycle


def test_reconcile_leaves_a_consistent_agent_alone(
    cfg: AgentsConfig, config_path: Path, fake: Fake
) -> None:
    _enable(config_path, peer_name="alice")
    fake.calls.clear()
    assert mh.reconcile(cfg, AGENT) is None
    assert "restart" not in fake.calls


def test_reconcile_removes_settings_agx_does_not_know(
    cfg: AgentsConfig, config_path: Path, fake: Fake
) -> None:
    """An imported archive of another agent: its workspace and key."""
    fake.block = {"schemaVersion": 2, "workspace": "agx-ffffffffffff", "apiKey": "eyJx.y.z"}
    fake.provider, fake.plugin_enabled = "honcho", True
    msg = mh.reconcile(cfg, AGENT)
    assert msg and "didn't write for it" in msg
    assert fake.provider is None and fake.block is None and not fake.plugin_enabled


def test_reconcile_marks_a_lost_wiring_disconnected(
    cfg: AgentsConfig, config_path: Path, fake: Fake
) -> None:
    """A rollback to files from before the enable."""
    ws = _enable(config_path, peer_name="alice")["workspace"]
    fake.provider, fake.block = None, None
    msg = mh.reconcile(cfg, AGENT)
    assert msg and "enable honcho" in msg
    assert mh.read_registry(cfg)["workspaces"][ws]["status"] == "detached"
    assert memory.read_state(cfg, AGENT) is None
    assert _enable(config_path)["workspace"] == ws  # reconnects to the same workspace


def test_reconcile_never_touches_a_hand_made_setup(cfg: AgentsConfig, fake: Fake) -> None:
    fake.block = {"workspace": "my-own", "apiKey": "k"}
    fake.provider, fake.plugin_enabled = "honcho", True
    assert mh.reconcile(cfg, AGENT) is None
    assert fake.provider == "honcho" and fake.block == {"workspace": "my-own", "apiKey": "k"}


def test_rename_hands_the_workspace_over(cfg: AgentsConfig, config_path: Path, fake: Fake) -> None:
    ws = _enable(config_path, peer_name="alice")["workspace"]
    mh.rename_agent(cfg, AGENT, "coder2")
    e = mh.read_registry(cfg)["workspaces"][ws]
    assert e["agent"] == "coder2" and e["ai_peer"] == AGENT  # the AI peer keeps its identity
    assert mh.live_entry(cfg, "coder2") and mh.live_entry(cfg, AGENT) is None


@pytest.mark.parametrize(
    "choice, keep_data, status, gone",
    [
        ("purge", False, "purged", True),
        ("keep", False, "removed", False),
        ("keep", True, "detached", False),
    ],
)
def test_release_on_remove(
    cfg: AgentsConfig,
    config_path: Path,
    fake: Fake,
    choice: str,
    keep_data: bool,
    status: str,
    gone: bool,
) -> None:
    ws = _enable(config_path, peer_name="alice")["workspace"]
    mh.release_on_remove(cfg, AGENT, choice, ws, keep_data=keep_data)
    assert mh.read_registry(cfg)["workspaces"][ws]["status"] == status
    assert (ws not in fake.workspaces) is gone


def test_ensure_workspaces_recreates_a_lost_one(
    cfg: AgentsConfig, config_path: Path, fake: Fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agx_cli import ui

    ws = _enable(config_path, peer_name="alice")["workspace"]
    del fake.workspaces[ws]  # a restore of a backup from before the enable
    warnings: list[str] = []
    monkeypatch.setattr(ui, "warn", warnings.append)
    notes = mh.ensure_workspaces(cfg)
    assert (
        ws in fake.workspaces
        and fake.configs[ws]["custom_instructions"] == mh.LANGUAGE_INSTRUCTIONS
    )
    assert notes and warnings and "gone" in warnings[0]
    assert mh.read_registry(cfg)["workspaces"][ws]["uid"] == fake.workspaces[ws]
    assert mh.ensure_workspaces(cfg) == []  # present and unchanged: silent


def test_workspaces_list_purge_forget(cfg: AgentsConfig, config_path: Path, fake: Fake) -> None:
    ws = _enable(config_path, peer_name="alice")["workspace"]
    rows = mh.workspaces_list(cfg)
    assert rows[0]["workspace"] == ws and rows[0]["in_honcho"] == "present"
    with pytest.raises(UserError, match="connected agent"):
        mh.workspaces_purge(cfg, ws)
    mh.release_on_remove(cfg, AGENT, "keep", ws, keep_data=False)
    with pytest.raises(UserError, match="still holds the data"):
        mh.workspaces_forget(cfg, ws)
    mh.workspaces_purge(cfg, ws)
    assert ws not in fake.workspaces
    mh.workspaces_forget(cfg, ws)
    assert ws not in mh.read_registry(cfg)["workspaces"]
    with pytest.raises(UserError, match="not an agx workspace"):
        mh.workspaces_purge(cfg, "../etc")


def test_doctor_rows(cfg: AgentsConfig, config_path: Path, fake: Fake) -> None:
    _enable(config_path, peer_name="alice")
    (row,) = mh.doctor_rows(cfg)
    assert row[0] == f"{AGENT}.honcho_memory" and row[1] == "ok"
    fake.provider = None  # drifted (e.g. a hand edit)
    (row,) = mh.doctor_rows(cfg)
    assert row[1] == "warn" and "memory.provider" in row[2] and "repairs it" in row[2]
    assert "alice" not in row[2]  # no peer names in doctor output (it is mailed)


# ---------------------------------------------------------------- C2 Codex review fixes


def test_an_interrupted_purge_is_finished_not_skipped(
    cfg: AgentsConfig, config_path: Path, fake: Fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _enable(config_path, peer_name="alice")["workspace"]
    real = fake.api

    def failing(cfg: AgentsConfig, script: str) -> MpResult:
        if "AGX_DEL" in script:
            return _r('AGX_DEL:{"error": "delete 500"}\n')
        return real(cfg, script)

    monkeypatch.setattr(mh, "_api", failing)
    with pytest.raises(RuntimeFailure):
        mh.release_on_remove(cfg, AGENT, "purge", ws, keep_data=False)
    assert mh.read_registry(cfg)["workspaces"][ws]["status"] == "purge-pending"
    monkeypatch.setattr(mh, "_api", real)
    mh.release_on_remove(cfg, AGENT, "purge", ws, keep_data=False)  # the remove's retry
    assert ws not in fake.workspaces
    assert mh.read_registry(cfg)["workspaces"][ws]["status"] == "purged"


def test_remove_only_purges_the_approved_workspace(
    cfg: AgentsConfig, config_path: Path, fake: Fake
) -> None:
    ws = _enable(config_path, peer_name="alice")["workspace"]
    mh.release_on_remove(cfg, AGENT, "purge", "agx-ffffffffffff", keep_data=False)
    assert ws in fake.workspaces  # approved another workspace: this one is only released
    assert mh.read_registry(cfg)["workspaces"][ws]["status"] == "removed"


def test_a_workspace_without_recorded_identity_is_never_deleted(
    cfg: AgentsConfig, config_path: Path, fake: Fake
) -> None:
    ws = "agx-0123456789ab"
    fake.workspaces[ws] = "uid-x"
    mh._set_entry(cfg, ws, agent=AGENT, status="removed")  # no uid recorded
    with pytest.raises(UserError, match="never recorded the identity"):
        mh.workspaces_purge(cfg, ws)
    assert ws in fake.workspaces


def test_rename_into_a_name_with_an_old_detached_workspace(
    cfg: AgentsConfig, config_path: Path, fake: Fake
) -> None:
    ws = _enable(config_path, peer_name="alice")["workspace"]
    mh._set_entry(cfg, "agx-aaaaaaaaaaaa", agent="coder2", status="detached")
    mh.rename_agent(cfg, AGENT, "coder2")
    assert mh.live_entry(cfg, "coder2")[0] == ws  # type: ignore[index]
    assert mh.read_registry(cfg)["workspaces"]["agx-aaaaaaaaaaaa"]["status"] == "removed"


def test_reconcile_leaves_a_hand_made_setup_running(
    cfg: AgentsConfig, config_path: Path, fake: Fake
) -> None:
    ws = _enable(config_path, peer_name="alice")["workspace"]
    fake.block = {"workspace": "my-own", "apiKey": "k", "baseUrl": "http://h"}
    fake.calls.clear()
    assert mh.reconcile(cfg, AGENT) is None
    assert fake.provider == "honcho" and fake.plugin_enabled and "restart" not in fake.calls
    assert mh.read_registry(cfg)["workspaces"][ws]["status"] == "detached"


def test_reconcile_keeps_another_selected_backend(cfg: AgentsConfig, fake: Fake) -> None:
    fake.block = {"workspace": "agx-ffffffffffff", "apiKey": "eyJx.y.z"}
    fake.provider, fake.plugin_enabled = "holographic", True
    msg = mh.reconcile(cfg, AGENT)
    assert msg and fake.provider == "holographic" and fake.block is None and not fake.plugin_enabled


def test_reconcile_leaves_malformed_json_alone(
    cfg: AgentsConfig, config_path: Path, fake: Fake
) -> None:
    _enable(config_path, peer_name="alice")
    fake.malformed = True
    msg = mh.reconcile(cfg, AGENT)
    assert msg and "not valid JSON" in msg and fake.provider == "honcho"


def test_ensure_workspaces_never_overwrites_or_adopts(
    cfg: AgentsConfig, config_path: Path, fake: Fake
) -> None:
    ws = _enable(config_path, peer_name="alice")["workspace"]
    fake.configs[ws] = {"custom_instructions": "my own"}
    assert mh.ensure_workspaces(cfg) == []
    assert fake.configs[ws] == {"custom_instructions": "my own"}  # untouched
    fake.workspaces[ws] = "uid-someone-else"
    notes = mh.ensure_workspaces(cfg)
    assert notes and "another identity" in notes[0]
    assert mh.read_registry(cfg)["workspaces"][ws]["uid"] != "uid-someone-else"


def test_forget_checks_honcho_even_for_purged(
    cfg: AgentsConfig, config_path: Path, fake: Fake
) -> None:
    ws = _enable(config_path, peer_name="alice")["workspace"]
    uid = fake.workspaces[ws]
    _disable(config_path, purge=True)
    fake.workspaces[ws] = uid  # a restore brought it back
    with pytest.raises(UserError, match="still holds the data"):
        mh.workspaces_forget(cfg, ws)


def test_doctor_never_sends_the_key_elsewhere(
    cfg: AgentsConfig, config_path: Path, fake: Fake
) -> None:
    _enable(config_path, peer_name="alice")
    assert fake.block is not None
    fake.block["baseUrl"] = "http://evil.example.com"
    fake.calls.clear()
    (row,) = mh.doctor_rows(cfg)
    assert row[1] == "warn" and "somewhere other" in row[2]
    assert "verify" not in fake.calls


def test_doctor_rows_follow_the_target(cfg: AgentsConfig, config_path: Path, fake: Fake) -> None:
    _enable(config_path, peer_name="alice")
    assert mh.doctor_rows(cfg, target="someone-else") == []


def test_redaction_covers_opaque_bearer_tokens() -> None:
    from agx_cli import ui

    out = ui.redact_secrets("Authorization: Bearer abcd1234efgh5678 failed; api_key=zzzzzzzz9")
    assert "abcd1234efgh5678" not in out and "zzzzzzzz9" not in out


# ---------------------------------------------------------------- C2 Plan-agent review fixes


def test_remove_purges_a_disconnected_workspace_on_request(
    cfg: AgentsConfig, config_path: Path, fake: Fake
) -> None:
    ws = _enable(config_path, peer_name="alice")["workspace"]
    _disable(config_path)  # detached, still under the name
    mh.release_on_remove(cfg, AGENT, "purge", ws, keep_data=False)
    assert ws not in fake.workspaces
    assert mh.read_registry(cfg)["workspaces"][ws]["status"] == "purged"


def test_reconcile_names_a_known_disconnected_workspace(
    cfg: AgentsConfig, config_path: Path, fake: Fake
) -> None:
    ws = _enable(config_path, peer_name="alice")["workspace"]
    saved = dict(fake.block or {})
    _disable(config_path)
    fake.block = saved  # e.g. create --reuse-data of a remove --keep-data
    msg = mh.reconcile(cfg, AGENT)
    assert msg and "old Honcho settings" in msg and ws in msg


def test_doctor_rows_when_honcho_is_stopped(
    cfg: AgentsConfig, config_path: Path, fake: Fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable(config_path, peer_name="alice")
    state = dict(mh.honcho_cmd.read_state(cfg), stopped=True)
    monkeypatch.setattr(mh.honcho_cmd, "read_state", lambda cfg: state)
    fake.calls.clear()
    (row,) = mh.doctor_rows(cfg)
    assert row[1] == "warn" and "not running" in row[2] and not fake.calls


def test_best_effort_is_silent_for_agents_without_honcho(
    cfg: AgentsConfig, fake: Fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    warned: list[str] = []
    monkeypatch.setattr(mh.ui, "warn", warned.append)

    def broken(*a: object, **k: object) -> dict[str, object]:
        raise RuntimeFailure("container restarting")

    monkeypatch.setattr(mh, "inspect_agent", broken)
    mh.reconcile_best_effort(cfg, AGENT)
    assert warned == []


def test_rollback_import_and_reuse_refuse_a_pending_memory_change(
    cfg: AgentsConfig, config_path: Path, fake: Fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agx_cli import export_cmd, upgrades

    monkeypatch.setattr(mh, "memory_journals", lambda cfg, agent: [object()])
    with pytest.raises(UserError, match="unfinished"):
        upgrades.rollback(AGENT, config_path=config_path)
    with pytest.raises(UserError, match="unfinished"):
        export_cmd.import_archive(AGENT, config_path, config_path=config_path)


def test_redaction_leaves_agent_names_alone() -> None:
    from agx_cli import ui

    assert ui.redact_secrets("hermes-sk-research-assistant") == "hermes-sk-research-assistant"
    assert "abcdefghijklmnopqrstuvwxyz" not in ui.redact_secrets(
        "key sk-abcdefghijklmnopqrstuvwxyz"
    )


# ---------------------------------------------------------------- pre-start key removal


def _run_defuse(home: Path, keep: str | None) -> dict[str, Any]:
    import subprocess
    import sys

    out = subprocess.run(
        [sys.executable, "-I", "-c", mh.DEFUSE, json.dumps({"home": str(home), "keep": keep})],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return dict(json.loads(out.split("AGX_DEFUSE:", 1)[1]))


def test_defuse_script_removes_only_a_stray_agx_key(tmp_path: Path) -> None:
    hj = tmp_path / "honcho.json"
    block = {"workspace": "agx-0123456789ab", "apiKey": "eyJa.b.c", "baseUrl": mh.BASE_URL}
    hj.write_text(json.dumps({"hosts": {"hermes": block}, "other": 1}))
    (tmp_path / "honcho.json.agx.deadbeef").write_text("{}")  # a killed write
    assert _run_defuse(tmp_path, "agx-0123456789ab") == {"changed": False}  # its own
    assert json.loads(hj.read_text())["hosts"]["hermes"]["apiKey"] == "eyJa.b.c"
    assert not (tmp_path / "honcho.json.agx.deadbeef").exists()
    assert _run_defuse(tmp_path, None)["changed"] is True
    d = json.loads(hj.read_text())
    assert "apiKey" not in d["hosts"]["hermes"]  # the key is gone ...
    assert (
        d["hosts"]["hermes"]["workspace"] == "agx-0123456789ab" and d["other"] == 1
    )  # ... not the rest
    assert hj.stat().st_mode & 0o777 == 0o600


def test_defuse_script_leaves_hand_made_missing_and_malformed_alone(tmp_path: Path) -> None:
    assert _run_defuse(tmp_path, None) == {"changed": False}
    hj = tmp_path / "honcho.json"
    hj.write_text(json.dumps({"hosts": {"hermes": {"workspace": "mine", "apiKey": "k"}}}))
    assert _run_defuse(tmp_path, None) == {"changed": False}
    hj.write_text("{not json")
    assert _run_defuse(tmp_path, None) == {"changed": False, "malformed": True}
    assert hj.read_text() == "{not json"


def test_a_foreign_key_never_reaches_the_start(
    cfg: AgentsConfig, config_path: Path, fake: Fake
) -> None:
    """Another agent's files (no registry entry for this one): the key goes
    before the start, the reconcile after it deselects Honcho."""
    _enable(config_path, peer_name="alice")  # the registry now has an entry
    other_ws = "agx-ffffffffffff"
    reg = mh.read_registry(cfg)
    reg["workspaces"][other_ws] = reg["workspaces"].pop(next(iter(reg["workspaces"])))
    reg["workspaces"][other_ws]["agent"] = "coder2"
    mh.write_registry(cfg, reg)
    memory.clear_state(cfg, AGENT)
    fake.block = {"workspace": other_ws, "apiKey": "eyJa.b.c", "baseUrl": mh.BASE_URL}
    fake.provider = "honcho"
    fake.running = False
    mh.defuse_before_start(cfg, AGENT)
    assert "apiKey" not in fake.block
    fake.running = True  # the start
    assert mh.reconcile(cfg, AGENT)
    assert fake.provider is None and fake.block is None and not fake.plugin_enabled


def test_defuse_keeps_the_agents_own_key(cfg: AgentsConfig, config_path: Path, fake: Fake) -> None:
    _enable(config_path, peer_name="alice")
    assert fake.block is not None
    key = fake.block.get("apiKey")
    mh.defuse_before_start(cfg, AGENT)
    assert fake.block.get("apiKey") == key


def test_defuse_is_skipped_without_honcho_workspaces(cfg: AgentsConfig, fake: Fake) -> None:
    fake.block = {"workspace": "agx-ffffffffffff", "apiKey": "eyJa.b.c"}
    mh.defuse_before_start(cfg, AGENT)
    assert "defuse" not in fake.calls


def test_defuse_fails_closed(
    cfg: AgentsConfig, config_path: Path, fake: Fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable(config_path, peer_name="alice")
    monkeypatch.setattr(compose_runner, "run_as_root", lambda *a, **k: _r("", 1))
    with pytest.raises(RuntimeFailure, match="did not start it"):
        mh.defuse_before_start(cfg, AGENT)


def test_reconcile_names_a_deleted_workspace(
    cfg: AgentsConfig, config_path: Path, fake: Fake
) -> None:
    ws = _enable(config_path, peer_name="alice")["workspace"]
    saved = dict(fake.block or {})
    _disable(config_path, purge=True)
    fake.block, fake.provider = saved, "honcho"  # an import of an export made while connected
    msg = mh.reconcile(cfg, AGENT)
    assert msg and "no longer has" in msg and "purged" in msg and ws in msg
    assert fake.provider is None and fake.block is None


def test_ensure_workspaces_takes_back_a_bare_recreation(
    cfg: AgentsConfig, config_path: Path, fake: Fake
) -> None:
    """After a restore the agent's plugin re-created its workspace (same id,
    new uid, no instructions) before agx's repair ran."""
    ws = _enable(config_path, peer_name="alice")["workspace"]
    fake.workspaces[ws] = "uid-recreated"
    fake.configs[ws] = {}
    notes = mh.ensure_workspaces(cfg)
    assert notes and "already re-created it" in notes[0]
    assert fake.configs[ws]["custom_instructions"] == mh.LANGUAGE_INSTRUCTIONS
    assert mh.read_registry(cfg)["workspaces"][ws]["uid"] == "uid-recreated"


def test_doctor_rows_ask_for_a_fixed_hostname(
    cfg: AgentsConfig, config_path: Path, fake: Fake
) -> None:
    """Plugin 1.3.0 files sessions under a scope named after the hostname;
    Docker's default (the container id) changes on every recreate."""
    _enable(config_path, peer_name="alice")
    compose_file = cfg.paths.host_data_dir / "docker-compose.yml"
    compose_file.write_text(f"services:\n  hermes-{AGENT}:\n    image: x\n")
    (row,) = mh.doctor_rows(cfg)
    assert row[1] == "warn" and f"agx reseat {AGENT}" in row[2]
    compose_file.write_text(
        f"services:\n  hermes-{AGENT}:\n    image: x\n    hostname: hermes-{AGENT}\n"
    )
    (row,) = mh.doctor_rows(cfg)
    assert row[1] == "ok"


def test_hermes_fragment_has_a_fixed_hostname(cfg: AgentsConfig) -> None:
    from agx_cli import compose

    frag = compose.hermes_service_fragment(name="coder", cfg=cfg, port=8642, image_tag="v0.23.6")
    assert frag["hostname"] == "hermes-coder"


def test_purge_finishes_when_honcho_was_destroyed(
    cfg: AgentsConfig, config_path: Path, fake: Fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The workspace went with the database: a resumed `disable --purge`
    records it purged instead of waiting forever for honcho-api."""
    ws = _enable(config_path, peer_name="alice")["workspace"]
    monkeypatch.setattr(mh.honcho_cmd, "read_state", lambda cfg: {})
    monkeypatch.setattr(mh.honcho_cmd, "is_installed", lambda cfg: False)
    fake.calls.clear()
    _disable(config_path, purge=True)
    assert not any(c.startswith("delete") for c in fake.calls)
    assert mh.read_registry(cfg)["workspaces"][ws]["status"] == "purged"
