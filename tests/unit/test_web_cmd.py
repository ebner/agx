"""web_cmd: `agx web` flows with the VM, Cloudflare and the agent faked."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from agx_cli import compose, secretfile, web_cmd
from agx_cli import config as cfg_mod
from agx_cli.config import (
    AgentsConfig,
    HostConfig,
    PathsConfig,
    VmConfig,
    VmRuntimeConfig,
    WebConfig,
)
from agx_cli.errors import RuntimeFailure, UserError
from agx_cli.journal import Journal
from agx_cli.mp import MpResult


def _ok(stdout: str = "") -> MpResult:
    return MpResult(stdout=stdout, stderr="", returncode=0)


@pytest.fixture
def cfg(tmp_path: Path) -> AgentsConfig:
    data = tmp_path / "data"
    (data / ".journal").mkdir(parents=True)
    (data / "coder").mkdir()
    (data / "docker-compose.yml").write_text(
        "services:\n  hermes-coder:\n    image: nousresearch/hermes-agent:v1.0.2\n",
        encoding="utf-8",
    )
    return AgentsConfig(
        vm=VmConfig(backend="libvirt"),
        paths=PathsConfig(host_data_dir=str(data)),
        host=HostConfig(uid=1000, gid=1000),
        vm_runtime=VmRuntimeConfig(
            docker_socket_path="/run/user/1000/docker.sock", ubuntu_uid=1000, ubuntu_gid=1000
        ),
        web=WebConfig(domain="agents.example.com"),
    )


@pytest.fixture
def config_path(cfg: AgentsConfig, tmp_path: Path) -> Path:
    p = tmp_path / "config.toml"
    cfg_mod.save(cfg, p)
    return p


def _installed(cfg: AgentsConfig, **extra: Any) -> dict[str, Any]:
    state = {
        "installed": True,
        "deployment": "abc123",
        "domain": "agents.example.com",
        "subnet": "172.31.250.0/24",
        "zone_id": "z1",
        "images": {"caddy": "caddy@sha256:" + "a" * 64, "lego": "goacme/lego@sha256:" + "b" * 64},
        "agents": {},
        **extra,
    }
    secretfile.ensure_private_dir(web_cmd.web_dir(cfg))
    secretfile.write_private_json(web_cmd._state_path(cfg), state)
    return state


# ---------------------------------------------------------------- support / pending


def test_only_libvirt_with_a_host_data_dir(cfg: AgentsConfig) -> None:
    web_cmd._check_supported(cfg)
    cfg.vm.backend = "multipass"
    with pytest.raises(UserError, match="libvirt"):
        web_cmd._check_supported(cfg)
    cfg.vm.backend = "libvirt"
    cfg.paths.data_dir_in_vm = True
    with pytest.raises(UserError, match="libvirt"):
        web_cmd._check_supported(cfg)


def test_another_pending_web_operation_blocks(cfg: AgentsConfig) -> None:
    Journal.begin(cfg.paths.host_data_dir, web_cmd.EXPOSE_OP, "coder", web_cmd.EXPOSE_PHASES)
    with pytest.raises(UserError, match="agx web expose coder"):
        web_cmd._refuse_other_pending(cfg, web_cmd.UP_OP, cfg.vm.name)
    mine = web_cmd._refuse_other_pending(cfg, web_cmd.EXPOSE_OP, "coder")
    assert mine is not None and mine.op == web_cmd.EXPOSE_OP


def test_a_corrupt_web_journal_is_an_error(cfg: AgentsConfig) -> None:
    (cfg.paths.host_data_dir / ".journal" / "web-up-agents-x.json").write_text(
        "{nope", encoding="utf-8"
    )
    with pytest.raises(RuntimeFailure, match="unreadable web journal"):
        web_cmd._refuse_other_pending(cfg, web_cmd.UP_OP, cfg.vm.name)


# ---------------------------------------------------------------- compose blocks / rollback


def test_blocks_roundtrip_through_a_rollback_compose() -> None:
    today = compose._yaml().load("services: {}\n")
    compose.set_web_blocks(
        today,
        compose.web_proxy_fragment(
            image="caddy@sha256:" + "a" * 64, tls_port=18443, proxy_ip="172.31.250.2"
        ),
        compose.web_networks(subnet="172.31.250.0/24", ip_range="172.31.250.128/25"),
    )
    old = compose._yaml().load("services:\n  hermes-coder:\n    image: x\n")  # archive predates web
    web_cmd.merge_blocks(old, web_cmd.current_blocks(today))
    assert compose.WEB_PROXY_SERVICE in old["services"]
    assert set(old["networks"]) == {compose.WEB_NETWORK, compose.WEB_EDGE_NETWORK}
    # and a web-less today removes an archived proxy
    web_cmd.merge_blocks(old, web_cmd.current_blocks(compose._yaml().load("services: {}\n")))
    assert compose.WEB_PROXY_SERVICE not in old["services"] and "networks" not in old


def test_a_foreign_service_under_the_proxy_name_is_refused() -> None:
    doc = compose._yaml().load("services:\n  agx-web-proxy:\n    image: nginx\n")
    with pytest.raises(UserError, match="didn't write"):
        compose.set_web_blocks(doc, {"container_name": compose.WEB_PROXY_SERVICE}, {})


def test_remove_treats_agx_web_networks_as_the_toolkits_own(cfg: AgentsConfig) -> None:
    from agx_cli import mounts_cmd

    _installed(
        cfg,
        agents={
            "coder": {"service": "hermes-coder", "type": "hermes", "port": 9119, "routed": True}
        },
    )
    secretfile.write_private_json(
        web_cmd._manifest_path(cfg, "coder"), {"networks": ["default", "agx-web"]}
    )
    override = compose.override_path(cfg)
    override.write_text(
        "services:\n  hermes-coder:\n    networks: [default, agx-web]\n", encoding="utf-8"
    )
    assert mounts_cmd.user_override_entries(cfg, "coder", "hermes-coder") == []
    override.write_text(
        "services:\n  hermes-coder:\n    networks: [default, agx-web, lan]\n", encoding="utf-8"
    )
    assert mounts_cmd.user_override_entries(cfg, "coder", "hermes-coder") == ["networks"]


def test_remove_has_a_web_phase_before_the_container_stops() -> None:
    from agx_cli.agents_cmd import REMOVE_PHASES

    assert REMOVE_PHASES.index("web_unexposed") < REMOVE_PHASES.index("container_stopped")


# ---------------------------------------------------------------- snapshots


def test_snapshot_restore_refuses_to_bring_back_withdrawn_exposure(cfg: AgentsConfig) -> None:
    routed = {"coder": {"service": "hermes-coder", "type": "hermes", "port": 9119, "routed": True}}
    _installed(cfg, agents=routed, serve={"tcp": 443})
    web_cmd.record_snapshot(cfg, "pre-upgrade-coder-1")
    web_cmd.check_snapshot_restore(cfg, "pre-upgrade-coder-1")  # unchanged: fine
    _installed(cfg, agents={}, serve={"tcp": 443})
    with pytest.raises(UserError, match="withdrawn since"):
        web_cmd.check_snapshot_restore(cfg, "pre-upgrade-coder-1")
    with pytest.raises(UserError, match="before agx web was set up"):
        web_cmd.check_snapshot_restore(cfg, "some-older-snapshot")


def test_snapshot_checks_are_silent_without_web(cfg: AgentsConfig) -> None:
    web_cmd.record_snapshot(cfg, "s1")
    web_cmd.check_snapshot_restore(cfg, "s1")
    web_cmd.check_snapshot_restore(cfg, "anything")


# ---------------------------------------------------------------- admission


def test_hermes_admission_needs_proven_sign_in() -> None:
    good = {"status": 200, "auth_required": True, "providers": ["basic"], "anonymous_config": 401}
    assert web_cmd._admission_ok("hermes", good) is None
    assert "doesn't require sign-in" in str(
        web_cmd._admission_ok("hermes", {**good, "auth_required": False})
    )
    assert "doesn't require sign-in" in str(
        web_cmd._admission_ok("hermes", {**good, "providers": []})
    )
    assert "answered 200" in str(web_cmd._admission_ok("hermes", {**good, "anonymous_config": 200}))
    assert "didn't answer" in str(web_cmd._admission_ok("hermes", {"status": 0}))


def test_openclaw_admission() -> None:
    assert web_cmd._admission_ok("openclaw", {"health": 200, "anonymous_config": 401}) is None
    assert "trustedProxies" in str(web_cmd._admission_ok("openclaw", {"anonymous_config": 403}))
    assert "answered 200" in str(web_cmd._admission_ok("openclaw", {"anonymous_config": 200}))


def test_openclaw_config_problems_become_commands(
    cfg: AgentsConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    values: dict[str, Any] = {
        "gateway.auth.mode": "token",
        "gateway.trustedProxies": ["172.31.250.2"],
        "gateway.controlUi.allowedOrigins": ["https://personal.agents.example.com"],
    }
    monkeypatch.setattr(web_cmd, "_openclaw_get", lambda _c, _s, key: values.get(key))
    args = ("openclaw-personal", "personal.agents.example.com", "172.31.250.2")
    assert web_cmd.openclaw_problems(cfg, *args) == []
    values.update(
        {
            "gateway.auth.mode": "none",
            "gateway.trustedProxies": ["0.0.0.0/0"],
            "gateway.controlUi.allowedOrigins": ["*"],
            "gateway.allowRealIpFallback": True,
        }
    )
    problems = web_cmd.openclaw_problems(cfg, *args)
    assert any("gateway.auth.mode token" in p for p in problems)
    assert any("trustedProxies '[\"172.31.250.2\"]'" in p for p in problems)
    assert any("allowedOrigins" in p for p in problems)
    assert any("allowRealIpFallback false" in p for p in problems)


def test_publications_outside_loopback_are_found(
    cfg: AgentsConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        web_cmd,
        "_effective_service",
        lambda _c, _s: {
            "ports": [
                {"target": 8642, "published": "8643", "host_ip": "127.0.0.1"},
                {"target": 9119, "published": "9119"},
            ]
        },
    )
    monkeypatch.setattr(
        web_cmd,
        "_vm",
        lambda _c, *a: _ok(json.dumps({"9119/tcp": [{"HostIp": "", "HostPort": "9119"}]})),
    )
    found = web_cmd._non_loopback_publications(cfg, "hermes-coder", 9119)
    assert found == ["compose: 0.0.0.0:9119->9119", "running container: 0.0.0.0:9119->9119"]


# ---------------------------------------------------------------- expose / unexpose


class NoShadowDns:
    """A DNS provider with no records for any exact agent hostname."""

    name = "Cloudflare"
    lego_code = "cloudflare"

    def shadowing_records(self, zone: str, *, host: str) -> list[dict[str, Any]]:
        return []


class Agent:
    """The agent's config.yaml + override file, in memory."""

    def __init__(self) -> None:
        self.doc = compose._yaml().load("model: x\ndashboard:\n  theme: dark\n")
        self.override = compose._yaml().load("services: {}\n")
        self.recreated = 0
        self.routes: list[dict[str, str]] = []


@pytest.fixture
def agent(cfg: AgentsConfig, monkeypatch: pytest.MonkeyPatch) -> Agent:
    from agx_cli import hermes_config, ops

    a = Agent()
    monkeypatch.setattr(web_cmd, "_container_running", lambda _c, _s: True)
    monkeypatch.setattr(web_cmd, "_non_loopback_publications", lambda _c, _s, _p: [])
    monkeypatch.setattr(web_cmd, "_dns", lambda _c: NoShadowDns())
    monkeypatch.setattr(hermes_config, "read_doc", lambda _c, _n, profile=None: a.doc)
    monkeypatch.setattr(hermes_config, "write_atomically", lambda _c, _n, doc, profile=None: None)
    monkeypatch.setattr(compose, "read_override_doc", lambda _c: a.override)
    monkeypatch.setattr(compose, "write_override_validated", lambda _c, doc: None)
    monkeypatch.setattr(
        "agx_cli.compose_runner.up", lambda _c, *s: setattr(a, "recreated", a.recreated + 1)
    )
    monkeypatch.setattr(ops, "wait_for_hermes_gateway", lambda *_a, **_k: "gateway answering")
    monkeypatch.setattr(
        web_cmd,
        "_write_caddyfile",
        lambda _c, state, reload: a.routes.append(web_cmd._routes(_c, state)),
    )
    monkeypatch.setattr(web_cmd, "_verify_route", lambda *_a: None)
    monkeypatch.setattr(web_cmd, "_proxy_running", lambda _c: True)
    return a


GOOD_PROBE = {"status": 200, "auth_required": True, "providers": ["basic"], "anonymous_config": 401}


def test_expose_then_unexpose(
    cfg: AgentsConfig, agent: Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    _installed(cfg)
    monkeypatch.setattr(web_cmd, "_probe_agent", lambda *_a: GOOD_PROBE)
    out = web_cmd._expose_locked(cfg, "coder")
    assert out["url"] == "https://coder.agents.example.com"
    assert agent.doc["webapp"]["public_url"] == "https://coder.agents.example.com"
    assert list(agent.doc["dashboard"]["trusted_proxies"]) == ["172.31.250.2"]
    assert agent.doc["dashboard"]["theme"] == "dark"
    assert list(agent.override["services"]["hermes-coder"]["networks"]) == ["default", "agx-web"]
    assert agent.routes[-1] == {"coder.agents.example.com": "hermes-coder:9119"}
    entry = web_cmd.read_state(cfg)["agents"]["coder"]
    assert entry["routed"] is True and entry["previous"]["webapp.public_url"] is None
    assert not list((cfg.paths.host_data_dir / ".journal").glob("web-*.json"))

    web_cmd._unexpose_locked(cfg, "coder", recreate=True, journal=None)
    assert "webapp" not in agent.doc and "trusted_proxies" not in agent.doc["dashboard"]
    assert agent.doc["dashboard"]["theme"] == "dark"
    assert "hermes-coder" not in agent.override["services"]
    assert agent.routes[-1] == {}
    assert web_cmd.read_state(cfg)["agents"] == {}
    assert not web_cmd._manifest_path(cfg, "coder").exists()


def test_no_route_without_proven_sign_in(
    cfg: AgentsConfig, agent: Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    _installed(cfg)
    monkeypatch.setattr(web_cmd, "_probe_agent", lambda *_a: {**GOOD_PROBE, "auth_required": False})
    with pytest.raises(UserError, match="doesn't require sign-in"):
        web_cmd._expose_locked(cfg, "coder")
    assert agent.routes == []
    assert web_cmd.read_state(cfg)["agents"]["coder"]["routed"] is False
    # re-running resumes the same expose (journal kept)
    monkeypatch.setattr(web_cmd, "_probe_agent", lambda *_a: GOOD_PROBE)
    web_cmd._expose_locked(cfg, "coder")
    assert agent.recreated == 1  # not recreated again on resume
    assert web_cmd.read_state(cfg)["agents"]["coder"]["routed"] is True


def test_a_failed_route_check_withdraws_the_route(
    cfg: AgentsConfig, agent: Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    _installed(cfg)
    monkeypatch.setattr(web_cmd, "_probe_agent", lambda *_a: GOOD_PROBE)

    def bad(*_a: Any) -> None:
        raise RuntimeFailure("the route answers 200")

    monkeypatch.setattr(web_cmd, "_verify_route", bad)
    with pytest.raises(RuntimeFailure):
        web_cmd._expose_locked(cfg, "coder")
    assert agent.routes[-1] == {}
    assert web_cmd.read_state(cfg)["agents"]["coder"]["routed"] is False


def test_expose_refuses_a_ui_published_outside_loopback(
    cfg: AgentsConfig, agent: Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    _installed(cfg)
    monkeypatch.setattr(
        web_cmd, "_non_loopback_publications", lambda *_a: ["compose: 0.0.0.0:9119->9119"]
    )
    with pytest.raises(UserError, match="bypass the HTTPS proxy"):
        web_cmd._expose_locked(cfg, "coder")
    assert agent.doc.get("webapp") is None


def test_expose_refuses_hand_written_networking(cfg: AgentsConfig, agent: Agent) -> None:
    _installed(cfg)
    agent.override = compose._yaml().load("services:\n  hermes-coder:\n    networks: [lan]\n")
    with pytest.raises(UserError, match="sets networking"):
        web_cmd._expose_locked(cfg, "coder")


def test_expose_needs_web_up(cfg: AgentsConfig, agent: Agent) -> None:
    with pytest.raises(UserError, match="isn't up"):
        web_cmd._expose_locked(cfg, "coder")
    _installed(cfg, stopped=True)
    with pytest.raises(UserError, match="isn't up"):
        web_cmd._expose_locked(cfg, "coder")


def test_unexpose_leaves_settings_the_user_changed(
    cfg: AgentsConfig, agent: Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    _installed(cfg)
    monkeypatch.setattr(web_cmd, "_probe_agent", lambda *_a: GOOD_PROBE)
    web_cmd._expose_locked(cfg, "coder")
    agent.doc["webapp"]["public_url"] = "https://mine.example.org"
    warn: list[str] = []
    monkeypatch.setattr("agx_cli.ui.warn", warn.append)
    web_cmd._unexpose_locked(cfg, "coder", recreate=True, journal=None)
    assert agent.doc["webapp"]["public_url"] == "https://mine.example.org"
    assert any("webapp.public_url was changed" in w for w in warn)


# ---------------------------------------------------------------- up / renew


def test_up_runs_every_phase_and_resumes(
    cfg: AgentsConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    done: list[str] = []
    secretfile.ensure_private_dir(web_cmd.web_dir(cfg))
    monkeypatch.setattr(web_cmd, "_preflight", lambda _c, _s: None)
    monkeypatch.setattr(
        web_cmd,
        "_resolve_pins",
        lambda _c, _s, upgrade: (
            done.append("pins")
            or {"caddy": "caddy@sha256:" + "a" * 64, "lego": "goacme/lego@sha256:" + "b" * 64}
        ),
    )
    monkeypatch.setattr(web_cmd, "_sync_dns", lambda _c, _s: done.append("dns"))
    monkeypatch.setattr(
        web_cmd, "_obtain_cert", lambda _c, _s, random_sleep: done.append("cert") or True
    )
    monkeypatch.setattr(web_cmd, "_write_caddyfile", lambda _c, _s, reload: done.append("config"))
    monkeypatch.setattr(
        compose, "read_compose_doc", lambda _c: compose._yaml().load("services: {}\n")
    )
    monkeypatch.setattr(compose, "write_compose_atomically", lambda _c, doc: done.append("compose"))
    monkeypatch.setattr("agx_cli.compose_runner.up", lambda _c, *s: done.append("started"))
    monkeypatch.setattr(web_cmd, "_proxy_running", lambda _c: True)
    calls = {"serve": 0}

    def serve(_c: Any, _s: Any) -> None:
        calls["serve"] += 1
        if calls["serve"] == 1:
            raise RuntimeFailure("tailscale serve failed")
        done.append("serve")

    monkeypatch.setattr(web_cmd, "_ensure_serve", serve)
    monkeypatch.setattr(web_cmd, "_install_cron", lambda: done.append("cron"))
    monkeypatch.setattr(web_cmd, "_verify_proxy", lambda _c, _s: done.append("verified"))
    with pytest.raises(RuntimeFailure):
        web_cmd.up_locked(cfg, lock_held=True)
    assert done == ["pins", "dns", "cert", "config", "compose", "started"]
    done.clear()
    payload = web_cmd.up_locked(cfg, lock_held=True)
    assert done == ["serve", "cron", "verified"]  # resumed, nothing redone
    assert payload["installed"] is True
    state = web_cmd.read_state(cfg)
    assert state["subnet"] == "172.31.250.0/24" and state["deployment"]


def test_up_refuses_a_changed_subnet(cfg: AgentsConfig, monkeypatch: pytest.MonkeyPatch) -> None:
    _installed(cfg)
    secretfile.write_private_json(web_cmd._secrets_path(cfg), {"cloudflare_token": "cf-x"})
    monkeypatch.setattr(web_cmd, "_tailnet_ipv4", lambda _c: "100.64.0.5")
    cfg.web.subnet = "172.31.251.0/24"
    with pytest.raises(UserError, match="subnet changed"):
        web_cmd._preflight(cfg, web_cmd.read_state(cfg))


def test_renew_reloads_when_the_served_certificate_is_not_the_installed_one(
    cfg: AgentsConfig, config_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _installed(cfg, dns={"content": "100.64.0.5"}, cert={"serial": "AB01"})
    calls: list[tuple[str, ...]] = []
    served = {"serial": "AB01"}
    monkeypatch.setattr(web_cmd, "_tailnet_ipv4", lambda _c: "100.64.0.5")
    monkeypatch.setattr(web_cmd, "_proxy_running", lambda _c: True)
    monkeypatch.setattr(web_cmd, "_served_serial", lambda _c, _h: served["serial"])
    monkeypatch.setattr(web_cmd, "_vm", lambda _c, *a: calls.append(a) or _ok())
    monkeypatch.setattr(web_cmd, "_verify_proxy", lambda _c, _s: None)
    monkeypatch.setattr(web_cmd, "_obtain_cert", lambda _c, _s, random_sleep, force: False)
    assert web_cmd.renew(config_path=config_path)["reloaded"] is False
    assert calls == []
    # a renewal whose reload failed earlier: lego reports nothing new now, but
    # the proxy still serves the old certificate, so this run reloads it
    served["serial"] = "0LD"
    assert web_cmd.renew(config_path=config_path)["reloaded"] is True
    assert calls and calls[0][-6:-3] == ("reload", "--force", "--config")


def test_renew_force_reaches_lego(
    cfg: AgentsConfig, config_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _installed(cfg, dns={"content": "100.64.0.5"})
    seen: list[bool] = []
    monkeypatch.setattr(web_cmd, "_tailnet_ipv4", lambda _c: "100.64.0.5")
    monkeypatch.setattr(web_cmd, "_proxy_running", lambda _c: False)
    monkeypatch.setattr(
        web_cmd, "_obtain_cert", lambda _c, _s, random_sleep, force: seen.append(force) or False
    )
    web_cmd.renew(force=True, config_path=config_path)
    assert seen == [True]


def test_renew_repoints_dns_after_an_ip_change(
    cfg: AgentsConfig, config_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _installed(cfg, dns={"content": "100.64.0.5"})
    synced: list[bool] = []
    monkeypatch.setattr(web_cmd, "_tailnet_ipv4", lambda _c: "100.64.0.9")
    monkeypatch.setattr(web_cmd, "_sync_dns", lambda _c, _s: synced.append(True))
    monkeypatch.setattr(web_cmd, "_proxy_running", lambda _c: False)
    monkeypatch.setattr(web_cmd, "_obtain_cert", lambda _c, _s, random_sleep, force: False)
    web_cmd.renew(config_path=config_path)
    assert synced == [True]


def test_renew_retries_a_dns_update_that_did_not_complete(
    cfg: AgentsConfig, config_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # the intent (new IP) was recorded, then Cloudflare failed
    _installed(cfg, dns={"content": "100.64.0.9", "pending": True})
    synced: list[bool] = []
    monkeypatch.setattr(web_cmd, "_tailnet_ipv4", lambda _c: "100.64.0.9")
    monkeypatch.setattr(web_cmd, "_sync_dns", lambda _c, _s: synced.append(True))
    monkeypatch.setattr(web_cmd, "_proxy_running", lambda _c: False)
    monkeypatch.setattr(web_cmd, "_obtain_cert", lambda _c, _s, random_sleep, force: False)
    web_cmd.renew(config_path=config_path)
    assert synced == [True]


def test_renew_from_cron_is_quiet_when_not_set_up(cfg: AgentsConfig, config_path: Path) -> None:
    assert web_cmd.renew(cron=True, config_path=config_path) == {"installed": False}


# ---------------------------------------------------------------- guards / doctor


def test_tailscale_down_is_refused_while_web_is_up(cfg: AgentsConfig) -> None:
    web_cmd.refuse_while_up(cfg, "x")  # not set up: fine
    _installed(cfg)
    with pytest.raises(UserError, match="agx web down"):
        web_cmd.refuse_while_up(cfg, "disconnecting")
    _installed(cfg, stopped=True)
    web_cmd.refuse_while_up(cfg, "x")


def test_rename_is_refused_while_exposed(cfg: AgentsConfig) -> None:
    _installed(cfg, agents={"coder": {"service": "hermes-coder", "routed": True}})
    with pytest.raises(UserError, match="unexpose coder"):
        web_cmd.refuse_if_exposed(cfg, "coder", "rename")


def test_doctor_rows(cfg: AgentsConfig) -> None:
    assert web_cmd.doctor_rows(cfg) == []
    _installed(cfg, stopped=True)
    assert web_cmd.doctor_rows(cfg) == [("web_proxy", "ok", "stopped with `agx web down`")]


def test_set_token_stores_it_private(
    cfg: AgentsConfig, config_path: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("agx_cli.cloudflare.Cloudflare.zone_id", lambda self, d: "z1")
    f = tmp_path / "tok"
    f.write_text("cf-abcdef0123456789\n", encoding="utf-8")
    web_cmd.set_token(token_file=f, config_path=config_path)
    path = web_cmd._secrets_path(cfg)
    assert (path.stat().st_mode & 0o777) == 0o600
    assert json.loads(path.read_text())["cloudflare_token"] == "cf-abcdef0123456789"


# ---------------------------------------------------------------- regressions from the live run (2026-12-14)


def test_routes_use_the_domain_the_deployment_was_set_up_with(cfg: AgentsConfig) -> None:
    cfg.web.domain = ""  # e.g. `agx remove` with a config that lost [web]
    state = {
        "domain": "agents.example.com",
        "agents": {"coder": {"service": "hermes-coder", "port": 9119, "routed": True}},
    }
    assert web_cmd._routes(cfg, state) == {"coder.agents.example.com": "hermes-coder:9119"}


def test_serve_config_is_read_from_serve_status(
    cfg: AgentsConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, ...]] = []

    def vm(_c: Any, *argv: str) -> MpResult:
        calls.append(argv)
        return _ok('{"TCP": {"443": {"TCPForward": "127.0.0.1:18443"}}}')

    monkeypatch.setattr(web_cmd, "_vm", vm)
    assert web_cmd._node_tcp443(cfg) == "127.0.0.1:18443"
    # `get-config --all` lists only Tailscale Services (no node entries)
    assert calls == [("sudo", "tailscale", "serve", "status", "--json")]


def test_networks_are_removed_per_network_within_this_project(
    cfg: AgentsConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    scripts: list[str] = []
    monkeypatch.setattr(web_cmd, "_sh", lambda _c, script: scripts.append(script) or _ok())
    web_cmd._remove_networks(cfg)
    # one query per network (two network filters would AND to nothing), each
    # scoped to this compose project (another project may have an agx-web too)
    assert len(scripts) == 2
    project = web_cmd.compose_project(cfg)
    assert project == "agents"
    for script, net in zip(scripts, ("agx-web", "agx-web-edge"), strict=True):
        assert f"label=com.docker.compose.project={project} " in script
        assert f"label=com.docker.compose.network={net})" in script


def test_remove_resumes_an_interrupted_unexpose(
    cfg: AgentsConfig, agent: Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    _installed(cfg)
    monkeypatch.setattr(web_cmd, "_probe_agent", lambda *_a: GOOD_PROBE)
    web_cmd._expose_locked(cfg, "coder")
    pending = Journal.begin(
        cfg.paths.host_data_dir, web_cmd.UNEXPOSE_OP, "coder", web_cmd.UNEXPOSE_PHASES
    )
    pending.advance("unrouted")
    web_cmd.unexpose_for_remove(cfg, "coder")
    assert web_cmd.read_state(cfg)["agents"] == {}
    assert not list((cfg.paths.host_data_dir / ".journal").glob("web-*.json"))
    assert agent.doc["webapp"]["enabled"] is True  # the agent's own settings go with it


def test_lego_failure_shows_legos_own_message(
    cfg: AgentsConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = _installed(cfg)
    out = MpResult(
        stdout='level=ERROR msg=Error error="cloudflare: failed to find zone"\n',
        stderr="WARNING: IPv4 forwarding is disabled. Networking will not work.\n",
        returncode=1,
    )
    monkeypatch.setattr(web_cmd, "_run_lego", lambda *_a, **_k: out)
    with pytest.raises(RuntimeFailure, match="failed to find zone") as e:
        web_cmd._obtain_cert(cfg, state, random_sleep=False)
    assert "IPv4 forwarding" not in str(e.value)
    assert web_cmd.read_state(cfg)["last_renew"]["ok"] is False


def test_openclaw_config_get_parses_multiline_json(
    cfg: AgentsConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    outputs = {
        "gateway.trustedProxies": _ok(
            '[openclaw] log directory unavailable; records dropped\n[\n  "172.31.250.2"\n]\n'
        ),
        "gateway.auth.mode": _ok('"token"\n'),
        "gateway.allowRealIpFallback": MpResult(
            stdout='{\n  "ok": false,\n  "error": {"type": "cli_error", "message": "unset"}\n}\n',
            stderr="",
            returncode=1,
        ),
    }
    monkeypatch.setattr("agx_cli.mp.exec_in_vm", lambda _vm, *argv, check=False: outputs[argv[-2]])
    assert web_cmd._openclaw_get(cfg, "openclaw-personal", "gateway.trustedProxies") == [
        "172.31.250.2"
    ]
    assert web_cmd._openclaw_get(cfg, "openclaw-personal", "gateway.auth.mode") == "token"
    assert web_cmd._openclaw_get(cfg, "openclaw-personal", "gateway.allowRealIpFallback") is None


# ---------------------------------------------------------------- review fixes (2026-12-14)


def test_unexpose_backs_out_an_interrupted_expose(
    cfg: AgentsConfig, config_path: Path, agent: Agent
) -> None:
    _installed(cfg)
    Journal.begin(cfg.paths.host_data_dir, web_cmd.EXPOSE_OP, "coder", web_cmd.EXPOSE_PHASES)
    agent.override["services"]["hermes-coder"] = {"networks": ["default", "agx-web"]}
    web_cmd.unexpose(name="coder", config_path=config_path)
    assert not list((cfg.paths.host_data_dir / ".journal").glob("web-*.json"))


def test_unexpose_still_refuses_another_agents_pending_expose(
    cfg: AgentsConfig, config_path: Path, agent: Agent
) -> None:
    _installed(cfg, agents={"coder": {"service": "hermes-coder", "routed": True}})
    Journal.begin(cfg.paths.host_data_dir, web_cmd.EXPOSE_OP, "coder2", web_cmd.EXPOSE_PHASES)
    with pytest.raises(UserError, match="agx web expose coder2"):
        web_cmd.unexpose(name="coder", config_path=config_path)


def test_an_unfinished_unrouted_phase_rewrites_the_proxy_config(
    cfg: AgentsConfig, agent: Agent
) -> None:
    # an earlier run recorded routed=False, then its reload failed
    _installed(cfg, agents={"coder": {"service": "hermes-coder", "routed": False}})
    journal = Journal.begin(
        cfg.paths.host_data_dir, web_cmd.UNEXPOSE_OP, "coder", web_cmd.UNEXPOSE_PHASES
    )
    web_cmd._unexpose_locked(cfg, "coder", recreate=False, journal=journal, touch_agent=False)
    assert agent.routes == [{}]


def test_destroy_resumes_an_interrupted_unexpose(
    cfg: AgentsConfig, config_path: Path, agent: Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    _installed(cfg)
    monkeypatch.setattr(web_cmd, "_probe_agent", lambda *_a: GOOD_PROBE)
    web_cmd._expose_locked(cfg, "coder")
    pending = Journal.begin(
        cfg.paths.host_data_dir, web_cmd.UNEXPOSE_OP, "coder", web_cmd.UNEXPOSE_PHASES
    )
    pending.advance("unrouted")
    for fn in ("_remove_serve", "_remove_networks", "_remove_cron"):
        monkeypatch.setattr(web_cmd, fn, lambda *_a: None)
    monkeypatch.setattr("agx_cli.compose_runner.rm", lambda *_a: None)
    monkeypatch.setattr(web_cmd.ui, "confirm", lambda *_a, **_k: True)
    web_cmd.destroy(purge=False, config_path=config_path)
    assert not list((cfg.paths.host_data_dir / ".journal").glob("web-*.json"))
    assert "networks" not in (agent.override["services"].get("hermes-coder") or {})


def test_destroy_purge_keeps_the_snapshot_ledger(
    cfg: AgentsConfig, config_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _installed(cfg)
    ledger = web_cmd._snapshot_record_path(cfg)
    secretfile.write_private_json(ledger, {"snap1": {"exposed": ["coder"]}})
    secretfile.write_private_json(web_cmd._secrets_path(cfg), {"cloudflare_token": "x"})
    for fn in ("_remove_serve", "_remove_networks", "_remove_cron"):
        monkeypatch.setattr(web_cmd, fn, lambda *_a: None)
    monkeypatch.setattr(web_cmd.ui, "confirm", lambda *_a, **_k: True)
    web_cmd.destroy(purge=True, config_path=config_path)
    assert ledger.is_file()
    assert not web_cmd._secrets_path(cfg).exists()


def test_up_refuses_override_settings_for_the_proxy(
    cfg: AgentsConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    override = compose._yaml().load(
        "services:\n  agx-web-proxy:\n    ports: ['0.0.0.0:443:8443']\n"
    )
    monkeypatch.setattr(compose, "read_override_doc", lambda _c: override)
    with pytest.raises(UserError, match=r"services\.agx-web-proxy"):
        web_cmd._refuse_override_conflicts(cfg)


def test_a_network_mapping_in_the_override_is_the_users(cfg: AgentsConfig) -> None:
    managed = ["default", "agx-web"]
    assert web_cmd.owns_networks(["default", "agx-web"], managed)
    mapping = {"default": None, "agx-web": {"aliases": ["mine"]}}
    assert not web_cmd.owns_networks(mapping, managed)
    found = compose.web_override_conflicts(
        {"services": {"hermes-coder": {"networks": mapping}}}, {"hermes-coder": managed}
    )
    assert found == ["services.hermes-coder: joins the web networks"]


def test_install_cert_waits_for_both_files_in_the_vm(
    cfg: AgentsConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    import inspect

    body = inspect.getsource(web_cmd._install_cert)
    assert 'require_vm_view(cfg, certs / "wildcard.crt")' in body
    assert 'require_vm_view(cfg, certs / "wildcard.key")' in body


def test_the_admission_probe_runs_as_the_runtime_user(
    cfg: AgentsConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(web_cmd, "_agent_web_ip", lambda _c, _s: "172.31.250.200")
    monkeypatch.setattr(
        web_cmd, "_vm", lambda _c, *a: calls.append(a) or _ok(json.dumps(GOOD_PROBE))
    )
    web_cmd._probe_agent(cfg, "hermes", "hermes-coder", 9119)
    argv = calls[0]
    assert argv[0] == "docker" and argv[1] == "compose" and "exec" in argv
    assert "--user" in argv or "-u" in argv
    assert "PATH" not in " ".join(argv)  # the image PATH of the runtime user, not root's


def test_openclaw_config_read_failure_is_not_unset(
    cfg: AgentsConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = MpResult(stdout="", stderr="Error: container is restarting", returncode=1)
    monkeypatch.setattr("agx_cli.mp.exec_in_vm", lambda _vm, *argv, check=False: out)
    with pytest.raises(RuntimeFailure, match="is restarting"):
        web_cmd._openclaw_get(cfg, "openclaw-personal", "gateway.auth.mode")


def test_snapshot_guard_survives_destroy_purge(
    cfg: AgentsConfig, config_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _installed(cfg, agents={"coder": {"service": "hermes-coder", "routed": True}})
    web_cmd.record_snapshot(cfg, "snap1")
    monkeypatch.setattr(
        web_cmd,
        "_unexpose_locked",
        lambda c, n, **_k: web_cmd.write_state(c, {**web_cmd.read_state(c), "agents": {}}),
    )
    for fn in ("_remove_serve", "_remove_networks", "_remove_cron"):
        monkeypatch.setattr(web_cmd, fn, lambda *_a: None)
    monkeypatch.setattr(web_cmd.ui, "confirm", lambda *_a, **_k: True)
    web_cmd.destroy(purge=True, config_path=config_path)
    with pytest.raises(UserError, match="snap1"):
        web_cmd.check_snapshot_restore(cfg, "snap1")


def test_served_serial_unreadable_is_not_a_mismatch(
    cfg: AgentsConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = _installed(cfg, cert={"serial": "AB01"})
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(web_cmd, "_proxy_running", lambda _c: True)
    monkeypatch.setattr(web_cmd, "_served_serial", lambda _c, _h: None)
    monkeypatch.setattr(web_cmd, "_vm", lambda _c, *a: calls.append(a) or _ok())
    assert web_cmd._ensure_served(cfg, state) is False
    assert calls == []


def test_expose_records_previous_values_before_changing_the_agent(
    cfg: AgentsConfig, agent: Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agx_cli import hermes_config

    _installed(cfg)
    monkeypatch.setattr(web_cmd, "_probe_agent", lambda *_a: GOOD_PROBE)

    def crash(*_a: Any, **_k: Any) -> None:
        raise RuntimeFailure("killed mid-write")

    monkeypatch.setattr(hermes_config, "write_atomically", crash)
    with pytest.raises(RuntimeFailure):
        web_cmd._expose_locked(cfg, "coder")
    entry = web_cmd.read_state(cfg)["agents"]["coder"]
    assert entry["previous"]["webapp.public_url"] is None  # unexpose can restore from this


# ---------------------------------------------------------------- DNS providers


def test_set_domain_chooses_hetzner_and_set_token_stores_its_token(
    cfg: AgentsConfig, config_path: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[str] = []
    monkeypatch.setattr(
        "agx_cli.hetzner_dns.Hetzner.zone", lambda self, d: seen.append(d) or "agents.example.com"
    )
    web_cmd.set_domain("agents.example.com", dns_provider="hetzner", config_path=config_path)
    assert cfg_mod.load(config_path).web.dns_provider == "hetzner"
    tok = tmp_path / "tok"
    tok.write_text("hz-abcdef0123456789\n", encoding="utf-8")
    web_cmd.set_token(token_file=tok, config_path=config_path)
    assert seen == ["agents.example.com"]  # the token was checked against the zone first
    data = json.loads(web_cmd._secrets_path(cfg).read_text())
    assert data["hetzner_token"] == "hz-abcdef0123456789"


def test_the_recorded_provider_wins_and_a_switch_is_refused(
    cfg: AgentsConfig, config_path: Path, tmp_path: Path
) -> None:
    _installed(cfg, dns_provider="cloudflare")
    with pytest.raises(UserError, match="destroy"):
        web_cmd.set_domain("agents.example.com", dns_provider="hetzner", config_path=config_path)
    cfg.web.dns_provider = "hetzner"
    with pytest.raises(UserError, match="dns_provider changed"):
        web_cmd._preflight(cfg, web_cmd.read_state(cfg))
    tok = tmp_path / "tok"
    tok.write_text("hz-abcdef0123456789\n", encoding="utf-8")
    cfg_mod.save(cfg, config_path)
    with pytest.raises(UserError, match="set up with cloudflare"):
        web_cmd.set_token(token_file=tok, config_path=config_path)


def test_lego_runs_with_the_providers_code_and_env(
    cfg: AgentsConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = _installed(cfg, dns_provider="hetzner")
    secretfile.write_private_json(web_cmd._secrets_path(cfg), {"hetzner_token": "hz-x"})
    seen: dict[str, Any] = {}

    def vm(_c: Any, *argv: str) -> MpResult:
        env = (web_cmd.web_dir(cfg) / "run" / "lego.env").read_text()
        seen["argv"], seen["env"] = argv, env
        return _ok()

    monkeypatch.setattr(web_cmd, "_vm", vm)
    monkeypatch.setattr(compose, "require_vm_view", lambda _c, _p: None)
    web_cmd._run_lego(cfg, state, random_sleep=False)
    argv = list(seen["argv"])
    assert argv[argv.index("--dns") + 1] == "hetzner"
    assert "HETZNER_API_TOKEN=hz-x" in seen["env"] and "CF_" not in seen["env"]
    assert not (web_cmd.web_dir(cfg) / "run" / "lego.env").exists()  # removed after the run


# ---------------------------------------------------------------- user-kept records (acme alias)

ALIAS = "_acme-challenge.agents-alias.example.net"


def _digs(answers: dict[tuple[str, str], str]) -> Any:
    def vm(_c: Any, *argv: str) -> MpResult:
        if argv[:2] != ("dig", "+short"):
            return _ok()  # the other doctor probes: nothing to report
        rtype, name = argv[2], argv[3]
        if name.startswith("agx-probe-"):
            name = "*." + name.split(".", 1)[1]
        return _ok(answers.get((rtype, name), ""))

    return vm


def test_alias_mode_checks_the_users_records_and_writes_none(
    cfg: AgentsConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg.web.acme_alias = ALIAS
    state = _installed(cfg, acme_alias=ALIAS)
    monkeypatch.setattr(web_cmd, "_tailnet_ipv4", lambda _c: "100.64.0.5")
    monkeypatch.setattr(web_cmd, "_dns", lambda _c: pytest.fail("no DNS API in alias mode"))
    monkeypatch.setattr(web_cmd, "_vm", _digs({}))
    with pytest.raises(UserError) as e:
        web_cmd._sync_dns(cfg, state)
    msg = str(e.value)
    assert "*.agents.example.com  A  100.64.0.5" in msg
    assert f"_acme-challenge.agents.example.com  CNAME  {ALIAS}" in msg

    monkeypatch.setattr(
        web_cmd,
        "_vm",
        _digs(
            {
                ("A", "*.agents.example.com"): "100.64.0.5\n",
                ("CNAME", "_acme-challenge.agents.example.com"): ALIAS + ".\n",
            }
        ),
    )
    web_cmd._sync_dns(cfg, state)
    assert web_cmd.read_state(cfg)["dns"] == {
        "name": "*.agents.example.com",
        "content": "100.64.0.5",
        "manual": True,
    }


def test_alias_mode_token_is_checked_against_the_aliass_zone(
    cfg: AgentsConfig, config_path: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[str] = []
    monkeypatch.setattr(
        "agx_cli.cloudflare.Cloudflare.zone_id", lambda self, d: seen.append(d) or "z9"
    )
    web_cmd.set_domain("agents.example.com", acme_alias=ALIAS, config_path=config_path)
    tok = tmp_path / "tok"
    tok.write_text("cf-abcdef0123456789\n", encoding="utf-8")
    web_cmd.set_token(token_file=tok, config_path=config_path)
    assert seen == [ALIAS]


def test_alias_mode_doctor_names_the_record_to_update(
    cfg: AgentsConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    _installed(
        cfg,
        acme_alias=ALIAS,
        dns={"name": "*.agents.example.com", "content": "100.64.0.5", "manual": True},
    )
    monkeypatch.setattr(web_cmd, "_tailnet_ipv4", lambda _c: "100.64.0.9")
    monkeypatch.setattr(web_cmd, "_vm", _digs({("A", "*.agents.example.com"): "100.64.0.5\n"}))
    monkeypatch.setattr(web_cmd, "_node_tcp443", lambda _c: None)
    rows = {r[0]: r for r in web_cmd.doctor_rows(cfg)}
    assert rows["web_dns"][1] == "warn"
    assert "update that A record" in rows["web_dns"][2] and "100.64.0.9" in rows["web_dns"][2]


def test_alias_mode_renew_never_writes_dns(
    cfg: AgentsConfig, config_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _installed(cfg, acme_alias=ALIAS, dns={"content": "100.64.0.5", "manual": True})
    monkeypatch.setattr(web_cmd, "_tailnet_ipv4", lambda _c: "100.64.0.9")
    monkeypatch.setattr(web_cmd, "_sync_dns", lambda *_a: pytest.fail("no DNS sync"))
    monkeypatch.setattr(web_cmd, "_proxy_running", lambda _c: False)
    monkeypatch.setattr(web_cmd, "_obtain_cert", lambda _c, _s, random_sleep, force: False)
    web_cmd.renew(config_path=config_path)


def test_acme_alias_must_be_a_dns_name() -> None:
    assert WebConfig(acme_alias="_ACME-challenge.Example.NET.").acme_alias == (
        "_acme-challenge.example.net"
    )
    with pytest.raises(ValueError, match="acme_alias"):
        WebConfig(acme_alias="not a name")
