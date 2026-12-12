"""hermes_deps: optional Hermes extras agx installs explicitly (Firecrawl SDK)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from agx_cli import hermes_deps, ops
from agx_cli.config import AgentsConfig, PathsConfig, VmRuntimeConfig
from agx_cli.errors import RuntimeFailure
from agx_cli.mp import MpResult


def _res(stdout: str = "", rc: int = 0, stderr: str = "") -> MpResult:
    return MpResult(stdout=stdout, stderr=stderr, returncode=rc)


def _probe(wired: bool, in_image: bool = False, selected: bool = False) -> MpResult:
    return _res(json.dumps({"wired": wired, "in_image": in_image, "selected": selected}) + "\n")


@pytest.fixture
def cfg(tmp_path: Path) -> AgentsConfig:
    return AgentsConfig(
        paths=PathsConfig(host_data_dir=str(tmp_path / "data")),
        vm_runtime=VmRuntimeConfig(
            docker_socket_path="/run/user/1000/docker.sock", ubuntu_uid=1000, ubuntu_gid=1000
        ),
    )


def test_probe_reads_selected_extras_and_wiring(tmp_path: Path) -> None:
    gen = tmp_path / "data" / "installs" / "abc"
    gen.mkdir(parents=True)
    (gen / "facts.json").write_text(
        json.dumps({"packages": {"venv": {"extras": ["all", "firecrawl"]}}}), encoding="utf-8"
    )
    script = hermes_deps._PROBE.replace("/opt/data", str(tmp_path / "data"))
    env = {k: v for k, v in os.environ.items() if k != "FIRECRAWL_API_URL"}
    env["FIRECRAWL_API_URL"] = "http://firecrawl-api:3002"
    out = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, env=env, check=True
    ).stdout
    probe = json.loads(out)
    assert probe["wired"] is True and probe["selected"] is True


def test_probe_without_installs_or_wiring(tmp_path: Path) -> None:
    script = hermes_deps._PROBE.replace("/opt/data", str(tmp_path))
    env = {k: v for k, v in os.environ.items() if k != "FIRECRAWL_API_URL"}
    out = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, env=env, check=True
    ).stdout
    probe = json.loads(out)
    assert probe["wired"] is False and probe["selected"] is False


def test_ensure_installs_restarts_and_waits(cfg: AgentsConfig, mocker) -> None:
    calls: list[tuple[str, ...]] = []

    def fake_exec(_vm: str, *argv: str, **_kw: Any) -> MpResult:
        calls.append(argv)
        return _probe(wired=True) if "python3" in argv else _res("installed\n")

    mocker.patch("agx_cli.mp.exec_in_vm", side_effect=fake_exec)
    restart = mocker.patch("agx_cli.compose_runner.restart", return_value=_res())
    wait = mocker.patch("agx_cli.ops.wait_for_hermes_gateway", return_value="gateway answering")
    assert hermes_deps.ensure_firecrawl_sdk(cfg, "coder", "hermes-coder") is True
    install = calls[1]
    assert install[-5:] == ("hermes", "pm", "install", "--extra", "firecrawl")
    assert "--user" in install  # the runtime user, never root
    restart.assert_called_once()
    wait.assert_called_once()


@pytest.mark.parametrize(
    "probe",
    [
        _probe(wired=False),
        _probe(wired=True, selected=True),
        _probe(wired=True, in_image=True),
        _res("", rc=1, stderr='service "hermes-coder" is not running'),
    ],
)
def test_ensure_is_a_no_op_when_not_needed(cfg: AgentsConfig, mocker, probe: MpResult) -> None:
    spy = mocker.patch("agx_cli.mp.exec_in_vm", return_value=probe)
    restart = mocker.patch("agx_cli.compose_runner.restart")
    assert hermes_deps.ensure_firecrawl_sdk(cfg, "coder", "hermes-coder") is False
    assert spy.call_count == 1
    restart.assert_not_called()


def test_ensure_raises_when_the_install_fails(cfg: AgentsConfig, mocker) -> None:
    mocker.patch(
        "agx_cli.mp.exec_in_vm",
        side_effect=[_probe(wired=True), _res("", rc=1, stderr="no network\nInstallError: boom")],
    )
    restart = mocker.patch("agx_cli.compose_runner.restart")
    with pytest.raises(RuntimeFailure, match="InstallError: boom"):
        hermes_deps.ensure_firecrawl_sdk(cfg, "coder", "hermes-coder")
    restart.assert_not_called()


def _doctor_row(cfg: AgentsConfig, mocker, probe: MpResult) -> list[tuple[str, str, str]]:
    mocker.patch("agx_cli.mp.exec_in_vm", return_value=probe)
    report = ops.DoctorReport()
    ops._check_firecrawl_sdk(cfg, "hermes-coder", "coder", report)
    return [(c.name, c.status, c.detail) for c in report.checks]


def test_doctor_firecrawl_sdk(cfg: AgentsConfig, mocker) -> None:
    assert _doctor_row(cfg, mocker, _probe(wired=False)) == []
    assert _doctor_row(cfg, mocker, _probe(wired=True, selected=True)) == [
        ("coder.firecrawl_sdk", "ok", "installed")
    ]
    [(_, status, detail)] = _doctor_row(cfg, mocker, _probe(wired=True))
    assert status == "warn"
    assert "`agx reseat coder`" in detail
    assert "hermes pm install --extra firecrawl" in detail


def test_create_and_reseat_only_warn_when_the_install_fails(cfg: AgentsConfig, mocker) -> None:
    from agx_cli import agents_cmd, hermes_config

    mocker.patch("agx_cli.ops.wait_for_hermes_gateway", return_value="gateway answering")
    mocker.patch.object(hermes_config, "apply_web_defaults", return_value=[])
    mocker.patch(
        "agx_cli.hermes_deps.ensure_firecrawl_sdk", side_effect=RuntimeFailure("no network")
    )
    warn = mocker.patch("agx_cli.ui.warn")
    agents_cmd.apply_hermes_config_defaults(cfg, "coder", "hermes-coder")
    assert "Firecrawl SDK" in warn.call_args.args[0]


def test_firecrawl_up_installs_into_wired_agents(cfg: AgentsConfig, mocker) -> None:
    from agx_cli import firecrawl_cmd

    cfg.paths.host_data_dir.mkdir(parents=True)
    results = {"coder": True, "personal": RuntimeFailure("no network")}

    def fake_ensure(_cfg: AgentsConfig, name: str, _svc: str) -> bool:
        r = results[name]
        if isinstance(r, Exception):
            raise r
        return r

    mocker.patch("agx_cli.hermes_deps.ensure_firecrawl_sdk", side_effect=fake_ensure)
    warn = mocker.patch("agx_cli.ui.warn")
    assert firecrawl_cmd._ensure_sdk_in_wired_hermes_agents(cfg, ["coder", "personal"]) == ["coder"]
    assert "'personal'" in warn.call_args.args[0]
