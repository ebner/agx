"""ops.py: day-2 wrappers + doctor checks."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from agx_cli import compose, ops
from agx_cli import config as cfg_mod
from agx_cli.agents_cmd import create
from agx_cli.config import AgentsConfig, DefaultsConfig, HostConfig, PathsConfig, VmRuntimeConfig
from agx_cli.errors import HealthCheckFailure, UserError
from agx_cli.journal import Journal
from agx_cli.mp import MpResult


def _ok(stdout: str = "") -> MpResult:
    return MpResult(stdout=stdout, stderr="", returncode=0)


def _fail(stderr: str = "boom") -> MpResult:
    return MpResult(stdout="", stderr=stderr, returncode=1)


@pytest.fixture
def cfg(tmp_path: Path) -> AgentsConfig:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    (data_dir / ".env").write_text("HERMES_UID=1000\nHERMES_GID=1000\n", encoding="utf-8")
    return AgentsConfig(
        paths=PathsConfig(host_data_dir=str(data_dir)),
        host=HostConfig(uid=1000, gid=1000),
        vm_runtime=VmRuntimeConfig(
            docker_socket_path="/run/user/1000/docker.sock",
            ubuntu_uid=1000,
            ubuntu_gid=1000,
        ),
        defaults=DefaultsConfig(
            hermes_image_tag="v1.0.0",
            openclaw_image_tag="0.1.0",
        ),
    )


@pytest.fixture
def saved_config(cfg: AgentsConfig, tmp_path: Path) -> Path:
    p = tmp_path / "config.toml"
    cfg_mod.save(cfg, p)
    return p


@pytest.fixture
def with_coder(cfg: AgentsConfig, saved_config: Path, mocker) -> Path:
    """Seed a compose with one Hermes agent named 'coder' and stub runners."""
    from tests.conftest import install_vm_fs_simulation

    install_vm_fs_simulation(mocker, cfg)
    mocker.patch("agx_cli.compose_runner.up", return_value=_ok())
    create(name="coder", agent_type="hermes", config_path=saved_config)
    return saved_config


# ---------- start / stop / restart ----------


def test_start_calls_compose_runner_start(with_coder: Path, mocker) -> None:
    spy = mocker.patch("agx_cli.compose_runner.start", return_value=_ok())
    ops.start("coder", config_path=with_coder)
    args, _ = spy.call_args
    assert args[1] == "hermes-coder"


def test_stop_calls_compose_runner_stop(with_coder: Path, mocker) -> None:
    spy = mocker.patch("agx_cli.compose_runner.stop", return_value=_ok())
    ops.stop("coder", config_path=with_coder)
    args, _ = spy.call_args
    assert args[1] == "hermes-coder"


def test_restart_calls_compose_runner_restart(with_coder: Path, mocker) -> None:
    spy = mocker.patch("agx_cli.compose_runner.restart", return_value=_ok())
    ops.restart("coder", config_path=with_coder)
    args, _ = spy.call_args
    assert args[1] == "hermes-coder"


def test_ops_for_unknown_agent_raises(saved_config: Path) -> None:
    with pytest.raises(UserError, match="not found"):
        ops.start("ghost", config_path=saved_config)


# ---------- logs ----------


def test_logs_without_follow_dumps_stdout(with_coder: Path, mocker) -> None:
    mocker.patch("agx_cli.compose_runner.logs", return_value=_ok("hello\nworld\n"))
    spy_emit = mocker.spy(ops.ui, "emit")
    ops.logs("coder", follow=False, config_path=with_coder)
    spy_emit.assert_called_once()


def test_logs_follow_routes_through_backend_dispatcher(with_coder: Path, mocker) -> None:
    """`agx logs -f` used to os.execvp("multipass", ...), which broke
    under the libvirt and bare_metal backends. It must build the in-VM
    compose argv and stream via mp.exec_in_vm_stream (backend-
    dispatched), exiting with the child's return code — same fix as
    run_in_agent.
    """
    stream = mocker.patch("agx_cli.mp.exec_in_vm_stream", return_value=3)
    with pytest.raises(SystemExit) as exc:
        ops.logs("coder", follow=True, since="10m", config_path=with_coder)
    assert exc.value.code == 3
    args, _ = stream.call_args
    argv = list(args[1:])
    assert argv[:2] == ["docker", "compose"]
    assert "multipass" not in argv
    assert "logs" in argv and "-f" in argv
    assert "--since" in argv and "10m" in argv
    assert argv[-1] == "hermes-coder"


def test_logs_strip_agent_written_terminal_controls(with_coder: Path, mocker) -> None:
    """Container logs are agent-written; an OSC 52 (clipboard write) or a
    cursor move must not reach the host terminal. SGR colour survives."""
    hostile = "ok \x1b[32mgreen\x1b[0m \x1b]52;c;ZXZpbA==\x07done\x1b[2A"
    echoed: list[str] = []
    mocker.patch("agx_cli.ui.echo_human", side_effect=echoed.append)

    def fake_stream(vm, *argv, on_line):
        on_line(hostile)
        return 0

    mocker.patch("agx_cli.mp.exec_in_vm_stream", side_effect=fake_stream)
    with pytest.raises(SystemExit):
        ops.logs("coder", follow=True, config_path=with_coder)
    assert echoed == ["ok \x1b[32mgreen\x1b[0m done"]

    mocker.patch("agx_cli.compose_runner.logs", return_value=MpResult(hostile, "", 0))
    emitted = mocker.patch("agx_cli.ui.emit")
    ops.logs("coder", config_path=with_coder)
    payload, kw = emitted.call_args.args[0], emitted.call_args.kwargs
    assert payload["logs"] == hostile  # JSON escapes controls itself
    assert kw["human"] == "ok \x1b[32mgreen\x1b[0m done"


# ---------- doctor checks (table-driven) ----------


def _stub_minimal_doctor(mocker, vm_state: str = "Running") -> None:
    """Set up the bare minimum mocks so a doctor run can complete.

    The exec_in_vm stub responds differently to a few specific commands so the
    `systemctl --user is-active` check (which expects literally "active") and
    the mount-probe cat (which expects "ok") both pass.
    """
    mocker.patch(
        "agx_cli.mp.info_vm",
        return_value=_ok(json.dumps({"info": {"agents": {"state": vm_state}}})),
    )

    def vm_command(vm_name: str, *cmd: str, check: bool = True) -> MpResult:
        joined = " ".join(cmd)
        if "is-active" in joined:
            return _ok("active\n")
        # `stat -c %a %u /opt/data` probe (data-dir access check) expects
        # "<mode> <uid>" — return a healthy mode/owner.
        if "stat" in cmd and "/opt/data" in cmd:
            return _ok("755 1000\n")
        # `cat /proc/meminfo` for the vm_memory check — return a healthy
        # snapshot (8 GiB total, 4 GiB available).
        if cmd[:2] == ("cat", "/proc/meminfo"):
            return _ok("MemTotal: 8388608 kB\nMemAvailable: 4194304 kB\n")
        # `df -Pk /` for the vm_disk check — return a half-full root fs.
        if cmd[:2] == ("df", "-Pk"):
            return _ok(
                "Filesystem 1024-blocks Used Available Capacity Mounted on\n"
                "/dev/vda1 60000000 30000000 30000000 50% /\n"
            )
        # `nproc` for the vm_load check.
        if cmd[:1] == ("nproc",):
            return _ok("4\n")
        # `cat /proc/loadavg` for the vm_load check — return idle load.
        if cmd[:2] == ("cat", "/proc/loadavg"):
            return _ok("0.42 0.31 0.25 1/123 4567\n")
        # Default for the model_set probe: pretend auth.json doesn't
        # exist yet → check skips at "no auth.json yet". Tests that
        # exercise model_set replace this stub with a custom runner.
        if "cat" in cmd and "/opt/data/auth.json" in cmd:
            return MpResult(stdout="", stderr="No such file", returncode=1)
        return _ok("ok\n")

    mocker.patch("agx_cli.mp.exec_in_vm", side_effect=vm_command)
    # container_logs reads the daemon config via exec_bash; without this
    # the check shells out to the real `multipass` (absent in CI).
    mocker.patch("agx_cli.mp.exec_bash", return_value=_ok(""))


def test_doctor_reports_vm_not_running_as_fail(with_coder: Path, mocker) -> None:
    _stub_minimal_doctor(mocker, vm_state="Stopped")
    with pytest.raises(HealthCheckFailure):
        ops.doctor(config_path=with_coder)


def test_doctor_warns_on_dangling_journal(with_coder: Path, mocker, cfg: AgentsConfig) -> None:
    _stub_minimal_doctor(mocker)
    mocker.patch("agx_cli.compose_runner.ps", return_value=_ok("[]"))
    j = Journal.begin(cfg.paths.host_data_dir, "create", "ghost", ["a"])
    import datetime

    old_payload = json.loads(j.path.read_text())
    old_payload["started_at"] = (
        datetime.datetime.now(datetime.UTC) - datetime.timedelta(hours=48)
    ).isoformat()
    j.path.write_text(json.dumps(old_payload))

    from agx_cli.ops import DoctorReport, _check_journals

    report = DoctorReport()
    _check_journals(cfg, report)
    statuses = {c.name: c.status for c in report.checks}
    assert statuses["journals"] == "warn"


def test_doctor_override_mirror_check(cfg: AgentsConfig, mocker) -> None:
    """--data-dir-in-vm: a host override with no in-VM mirror breaks every
    compose verb (the -f points at a missing file) — doctor must say so.
    Host-mount mode and no-override are skips."""
    from agx_cli.ops import DoctorReport, _check_override_mirror

    report = DoctorReport()
    _check_override_mirror(cfg, report)
    assert report.checks[-1].status == "ok"  # host-mount mode: skipped

    cfg.paths.data_dir_in_vm = True
    _check_override_mirror(cfg, report)
    assert report.checks[-1].status == "ok"  # no override file

    (cfg.paths.host_data_dir / "docker-compose.override.yml").write_text(
        "services: {}\n", encoding="utf-8"
    )
    mocker.patch("agx_cli.mp.exec_in_vm", return_value=MpResult("", "", 1))
    _check_override_mirror(cfg, report)
    assert report.checks[-1].status == "fail"
    assert "agx vm start" in (report.checks[-1].detail or "")

    mocker.patch("agx_cli.mp.exec_in_vm", return_value=_ok())
    _check_override_mirror(cfg, report)
    assert report.checks[-1].status == "ok"


@pytest.mark.parametrize(
    "free,total,expected",
    [
        (300, 1000, "ok"),  # 30% — comfortable
        (100, 1000, "warn"),  # 10% — under 15% threshold
        (30, 1000, "fail"),  # 3% — under 5% threshold
    ],
)
def test_doctor_disk_space_thresholds_classify(
    cfg: AgentsConfig, mocker, free: int, total: int, expected: str
) -> None:
    from agx_cli.ops import DoctorReport, _check_disk_space

    fake_usage = type("Usage", (), {"total": total, "free": free, "used": total - free})
    mocker.patch("shutil.disk_usage", return_value=fake_usage)
    report = DoctorReport()
    _check_disk_space(cfg, report)
    assert report.checks[0].status == expected


@pytest.mark.parametrize(
    "avail_kb,total_kb,expected",
    [
        (30_000_000, 60_000_000, "ok"),  # 50% — comfortable
        (6_000_000, 60_000_000, "warn"),  # 10% — under 15% threshold
        (0, 60_000_000, "fail"),  # 0% — full VM disk
    ],
)
def test_doctor_vm_disk_thresholds_classify(
    cfg: AgentsConfig, mocker, avail_kb: int, total_kb: int, expected: str
) -> None:
    from agx_cli.ops import DoctorReport, _check_vm_disk

    mocker.patch(
        "agx_cli.mp.exec_in_vm",
        return_value=_ok(
            "Filesystem 1024-blocks Used Available Capacity Mounted on\n"
            f"/dev/vda1 {total_kb} {total_kb - avail_kb} {avail_kb} 50% /\n"
        ),
    )
    report = DoctorReport()
    _check_vm_disk(cfg, report)
    assert report.checks[0].status == expected


def test_doctor_vm_disk_degrades_to_warn_on_unparseable_df(cfg: AgentsConfig, mocker) -> None:
    from agx_cli.ops import DoctorReport, _check_vm_disk

    mocker.patch("agx_cli.mp.exec_in_vm", return_value=_ok("garbage\n"))
    report = DoctorReport()
    _check_vm_disk(cfg, report)
    assert report.checks[0].status == "warn"


_ROTATING = '{"log-driver": "json-file", "log-opts": {"max-size": "50m", "max-file": "3"}}'


@pytest.mark.parametrize(
    ("daemon_json", "rotates"),
    [
        (_ROTATING, True),
        ('{"log-driver": "local"}', True),
        ('{"log-driver": "journald"}', True),
        (None, False),
        ("", False),
        ('{"log-driver": "json-file"}', False),
        ('{"log-opts": {"max-file": "3"}}', False),
        ("{not json", False),
        ("[]", False),
    ],
)
def test_daemon_log_rotation_gap(daemon_json: str | None, rotates: bool) -> None:
    from agx_cli.ops import daemon_log_rotation_gap

    assert (daemon_log_rotation_gap(daemon_json) is None) is rotates


def _stub_log_rotation(
    mocker, *, daemon_json: str | None, inspect_lines: list[str]
) -> list[tuple[str, ...]]:
    """Stub the daemon.json read + project container listing/inspect.
    Returns the list the exec_in_vm calls are recorded into."""
    mocker.patch(
        "agx_cli.mp.exec_bash",
        return_value=_ok(daemon_json) if daemon_json is not None else _fail(""),
    )
    calls: list[tuple[str, ...]] = []

    def vm_command(vm_name: str, *cmd: str, check: bool = True) -> MpResult:
        calls.append(cmd)
        if cmd[:2] == ("docker", "ps"):
            return _ok("".join(f"id{i}\n" for i in range(len(inspect_lines))))
        if cmd[:2] == ("docker", "inspect"):
            return _ok("".join(f"{line}\n" for line in inspect_lines))
        return _fail()

    mocker.patch("agx_cli.mp.exec_in_vm", side_effect=vm_command)
    return calls


def test_doctor_container_logs_ok_when_daemon_and_containers_rotate(
    cfg: AgentsConfig, mocker
) -> None:
    from agx_cli.ops import DoctorReport, _check_container_logs

    calls = _stub_log_rotation(
        mocker,
        daemon_json=_ROTATING,
        inspect_lines=["/hermes-coder|json-file|50m", "/firecrawl-api|local|<no value>"],
    )
    report = DoctorReport()
    _check_container_logs(cfg, report)
    assert report.checks[0].status == "ok"
    # Scoped to this project's containers, never the whole daemon.
    ps = next(c for c in calls if c[:2] == ("docker", "ps"))
    assert f"label=com.docker.compose.project.working_dir={cfg.paths.vm_agents_root}" in ps


def test_doctor_container_logs_warns_on_missing_daemon_config(cfg: AgentsConfig, mocker) -> None:
    """Bare-metal's verify-only bootstrap never writes daemon.json — doctor
    is the standing guard against unrotated logs filling the disk."""
    from agx_cli.ops import DoctorReport, _check_container_logs

    cfg.vm.backend = "bare_metal"
    _stub_log_rotation(mocker, daemon_json=None, inspect_lines=[])
    report = DoctorReport()
    _check_container_logs(cfg, report)
    check = report.checks[0]
    assert check.status == "warn"
    assert "host root fs" in check.detail
    assert "max-size" in check.detail


def test_doctor_container_logs_names_containers_created_before_rotation(
    cfg: AgentsConfig, mocker
) -> None:
    """log-opts bind at create time: a fixed daemon still leaves older
    containers unbounded until they are recreated."""
    from agx_cli.ops import DoctorReport, _check_container_logs

    _stub_log_rotation(
        mocker,
        daemon_json=_ROTATING,
        inspect_lines=["/hermes-coder|json-file|<no value>", "/hermes-bob|json-file|50m"],
    )
    report = DoctorReport()
    _check_container_logs(cfg, report)
    check = report.checks[0]
    assert check.status == "warn"
    assert "hermes-coder" in check.detail
    assert "hermes-bob" not in check.detail
    assert "reseat" in check.detail


def test_doctor_port_conflict_detection(cfg: AgentsConfig, mocker) -> None:
    # used_ports first asks the VM's `docker compose config` — stub the
    # backend exec to fail so the check deterministically exercises the
    # host-side doc-parse fallback (and never invokes a real multipass).
    mocker.patch("agx_cli.mp.exec_in_vm", return_value=_fail())
    doc = compose.load_compose(cfg.paths.host_data_dir / "docker-compose.yml")
    compose.add_service(doc, "hermes-a", {"ports": ["127.0.0.1:8642:8642"]})
    compose.add_service(doc, "hermes-b", {"ports": ["127.0.0.1:8642:8642"]})
    (cfg.paths.host_data_dir / "docker-compose.yml").write_text(
        compose.dump_compose(doc), encoding="utf-8"
    )

    from agx_cli.ops import DoctorReport, _check_port_conflicts

    report = DoctorReport()
    _check_port_conflicts(cfg, report)
    statuses = {c.name: c.status for c in report.checks}
    assert statuses["port_conflicts"] == "fail"


def test_doctor_target_missing_raises(saved_config: Path, mocker) -> None:
    _stub_minimal_doctor(mocker)
    with pytest.raises(UserError, match="not found"):
        ops.doctor(target="ghost", config_path=saved_config)


# ---------- doctor: profile gateways (GH #6 tier 1) ----------


def _profile_line(name: str, main: str, log: str, state: dict) -> str:
    return f"{name}\t{main}\t{log}\t{json.dumps(state)}"


def _run_profile_check(cfg, mocker, result: MpResult):
    from agx_cli.ops import DoctorReport, _check_profile_gateways

    mocker.patch("agx_cli.mp.exec_in_vm", return_value=result)
    report = DoctorReport()
    _check_profile_gateways(cfg, "hermes-coder", "coder", report)
    return report


def test_profile_gateways_quiet_without_profiles(cfg, mocker) -> None:
    # No secondary profiles (the common case) → the check adds nothing,
    # keeping doctor output stable for single-profile agents.
    report = _run_profile_check(cfg, mocker, _ok(""))
    assert report.checks == []


def test_profile_gateways_quiet_when_container_down(cfg, mocker) -> None:
    # container_running already reports a down container; this check
    # must not pile on.
    result = MpResult(stdout="", stderr='service "hermes-coder" is not running', returncode=1)
    report = _run_profile_check(cfg, mocker, result)
    assert report.checks == []


def test_profile_gateways_ok_when_supervised_and_up(cfg, mocker) -> None:
    line = _profile_line(
        "spike",
        "up (pid 336) 4242 seconds",
        "up (pid 289) 4242 seconds",
        {"desired_state": "running", "gateway_state": "running"},
    )
    report = _run_profile_check(cfg, mocker, _ok(line + "\n"))
    assert [c.status for c in report.checks] == ["ok"]
    assert "spike: up" in report.checks[0].detail


def test_profile_gateways_warns_when_wanted_but_down(cfg, mocker) -> None:
    line = _profile_line(
        "spike",
        "down (exitcode 0) 12 seconds, normally up, want up",
        "up (pid 289) 4242 seconds",
        {"desired_state": "running"},
    )
    report = _run_profile_check(cfg, mocker, _ok(line + "\n"))
    assert [c.status for c in report.checks] == ["warn"]
    assert "hermes -p spike gateway start" in report.checks[0].detail


def test_profile_gateways_warns_on_flapping_log_service(cfg, mocker) -> None:
    # The missing-log-dir class: gateway main service is up but s6-log
    # keeps dying — uptime of a few seconds at probe time.
    line = _profile_line(
        "spike",
        "up (pid 336) 4242 seconds",
        "up (pid 999) 2 seconds",
        {"desired_state": "running"},
    )
    report = _run_profile_check(cfg, mocker, _ok(line + "\n"))
    assert [c.status for c in report.checks] == ["warn"]
    assert "log service" in report.checks[0].detail
    assert "agx restart coder" in report.checks[0].detail


def test_profile_gateways_stays_ok_for_deliberate_stop(cfg, mocker) -> None:
    # `hermes gateway stop` records desired_state=stopped — a down
    # service then carries no signal.
    line = _profile_line(
        "spike",
        "down (exitcode 0) 99999 seconds, normally up",
        "up (pid 289) 99999 seconds",
        {"desired_state": "stopped", "gateway_state": "stopped"},
    )
    report = _run_profile_check(cfg, mocker, _ok(line + "\n"))
    assert [c.status for c in report.checks] == ["ok"]
    assert "stopped (deliberate)" in report.checks[0].detail


def test_profile_gateways_ignores_garbage_state_files(cfg, mocker) -> None:
    # Unparseable or non-object state files carry no assertable signal;
    # the check must not crash or false-alarm on them.
    lines = "\n".join(
        [
            "spike\tup (pid 1) 10 seconds\tup (pid 2) 10 seconds\tnot-json",
            'other\tup (pid 3) 10 seconds\tup (pid 4) 10 seconds\t"just-a-string"',
        ]
    )
    report = _run_profile_check(cfg, mocker, _ok(lines + "\n"))
    assert report.checks == []


def test_doctor_passes_on_healthy_setup(with_coder: Path, mocker) -> None:
    _stub_minimal_doctor(mocker)
    mocker.patch(
        "agx_cli.compose_runner.ps",
        return_value=_ok(json.dumps([{"Service": "hermes-coder", "State": "running"}])),
    )
    report = ops.doctor(config_path=with_coder)
    assert not report.failed


def test_doctor_emit_false_suppresses_table_but_returns_full_report(
    with_coder: Path, mocker, capsys
) -> None:
    """Composite callers (`agx vm migrate-data`) own their command's
    single stdout object — with emit=False the table render (which goes
    to stdout, as a JSON array under --json) is suppressed entirely,
    while the returned report still carries every check for the caller
    to fold into its own payload."""
    _stub_minimal_doctor(mocker)
    mocker.patch(
        "agx_cli.compose_runner.ps",
        return_value=_ok(json.dumps([{"Service": "hermes-coder", "State": "running"}])),
    )
    report = ops.doctor(config_path=with_coder, emit=False)
    assert not report.failed
    assert len(report.checks) > 0  # the report itself is intact
    assert capsys.readouterr().out == ""  # nothing rendered to stdout


def test_doctor_emit_false_still_raises_on_failure(with_coder: Path, mocker, capsys) -> None:
    """Suppressing the render must not suppress the health verdict."""
    _stub_minimal_doctor(mocker, vm_state="Stopped")
    with pytest.raises(HealthCheckFailure):
        ops.doctor(config_path=with_coder, emit=False)
    assert capsys.readouterr().out == ""


def test_doctor_memory_check_warns_under_1g_available(with_coder: Path, mocker) -> None:
    mocker.patch(
        "agx_cli.mp.info_vm",
        return_value=_ok(json.dumps({"info": {"agents": {"state": "Running"}}})),
    )

    def runner(vm_name: str, *cmd: str, check: bool = True) -> MpResult:
        if "is-active" in " ".join(cmd):
            return _ok("active\n")
        if "stat" in cmd and "/opt/data" in cmd:
            return _ok("755 1000\n")
        if cmd[:2] == ("cat", "/proc/meminfo"):
            # 8 GiB total, only 700 MiB available → warn (< 1 GiB)
            return _ok("MemTotal: 8388608 kB\nMemAvailable: 716800 kB\n")
        if cmd[:1] == ("nproc",):
            return _ok("4\n")
        if cmd[:2] == ("cat", "/proc/loadavg"):
            return _ok("0.5 0.3 0.2 1/100 999\n")
        return _ok("ok\n")

    mocker.patch("agx_cli.mp.exec_in_vm", side_effect=runner)
    mocker.patch(
        "agx_cli.compose_runner.ps",
        return_value=_ok(json.dumps([{"Service": "hermes-coder", "State": "running"}])),
    )
    report = ops.doctor(config_path=with_coder)
    [check] = [c for c in report.checks if c.name == "vm_memory"]
    assert check.status == "warn"
    assert "available" in check.detail


def test_doctor_memory_check_fails_under_256m_available(with_coder: Path, mocker) -> None:
    mocker.patch(
        "agx_cli.mp.info_vm",
        return_value=_ok(json.dumps({"info": {"agents": {"state": "Running"}}})),
    )

    def runner(vm_name: str, *cmd: str, check: bool = True) -> MpResult:
        if "is-active" in " ".join(cmd):
            return _ok("active\n")
        if "stat" in cmd and "/opt/data" in cmd:
            return _ok("755 1000\n")
        if cmd[:2] == ("cat", "/proc/meminfo"):
            # 8 GiB total, 100 MiB available → fail
            return _ok("MemTotal: 8388608 kB\nMemAvailable: 102400 kB\n")
        if cmd[:1] == ("nproc",):
            return _ok("4\n")
        if cmd[:2] == ("cat", "/proc/loadavg"):
            return _ok("0.5 0.3 0.2 1/100 999\n")
        return _ok("ok\n")

    mocker.patch("agx_cli.mp.exec_in_vm", side_effect=runner)
    mocker.patch(
        "agx_cli.compose_runner.ps",
        return_value=_ok(json.dumps([{"Service": "hermes-coder", "State": "running"}])),
    )
    with pytest.raises(HealthCheckFailure):
        ops.doctor(config_path=with_coder)


def test_doctor_load_check_warns_on_saturation(with_coder: Path, mocker) -> None:
    mocker.patch(
        "agx_cli.mp.info_vm",
        return_value=_ok(json.dumps({"info": {"agents": {"state": "Running"}}})),
    )

    def runner(vm_name: str, *cmd: str, check: bool = True) -> MpResult:
        if "is-active" in " ".join(cmd):
            return _ok("active\n")
        if "stat" in cmd and "/opt/data" in cmd:
            return _ok("755 1000\n")
        if cmd[:2] == ("cat", "/proc/meminfo"):
            return _ok("MemTotal: 8388608 kB\nMemAvailable: 4194304 kB\n")
        if cmd[:1] == ("nproc",):
            return _ok("4\n")
        if cmd[:2] == ("cat", "/proc/loadavg"):
            # load1=5.0 on 4 cpus → ratio 1.25 → warn
            return _ok("5.00 4.50 3.80 5/200 1234\n")
        return _ok("ok\n")

    mocker.patch("agx_cli.mp.exec_in_vm", side_effect=runner)
    mocker.patch(
        "agx_cli.compose_runner.ps",
        return_value=_ok(json.dumps([{"Service": "hermes-coder", "State": "running"}])),
    )
    report = ops.doctor(config_path=with_coder)
    [check] = [c for c in report.checks if c.name == "vm_load"]
    assert check.status == "warn"
    assert "load ratio" in check.detail


def test_doctor_load_check_fails_on_severe_oversub(with_coder: Path, mocker) -> None:
    mocker.patch(
        "agx_cli.mp.info_vm",
        return_value=_ok(json.dumps({"info": {"agents": {"state": "Running"}}})),
    )

    def runner(vm_name: str, *cmd: str, check: bool = True) -> MpResult:
        if "is-active" in " ".join(cmd):
            return _ok("active\n")
        if "stat" in cmd and "/opt/data" in cmd:
            return _ok("755 1000\n")
        if cmd[:2] == ("cat", "/proc/meminfo"):
            return _ok("MemTotal: 8388608 kB\nMemAvailable: 4194304 kB\n")
        if cmd[:1] == ("nproc",):
            return _ok("4\n")
        if cmd[:2] == ("cat", "/proc/loadavg"):
            # load1=10 on 4 cpus → ratio 2.5 → fail
            return _ok("10.00 9.50 8.80 5/200 1234\n")
        return _ok("ok\n")

    mocker.patch("agx_cli.mp.exec_in_vm", side_effect=runner)
    mocker.patch(
        "agx_cli.compose_runner.ps",
        return_value=_ok(json.dumps([{"Service": "hermes-coder", "State": "running"}])),
    )
    with pytest.raises(HealthCheckFailure):
        ops.doctor(config_path=with_coder)


def _docker_socket_check(with_coder: Path, mocker, backend: str) -> Any:
    _stub_minimal_doctor(mocker)
    # The stub above answers every VM exec, config.yaml reads included,
    # so the agent's backend is injected at the reader.
    mocker.patch("agx_cli.ops._hermes_terminal_backend", return_value=backend)
    mocker.patch(
        "agx_cli.compose_runner.ps",
        return_value=_ok(json.dumps([{"Service": "hermes-coder", "State": "running"}])),
    )
    report = ops.doctor(config_path=with_coder, raise_on_fail=False)
    [check] = [c for c in report.checks if c.name == "coder.docker_socket"]
    return check


def test_doctor_docker_socket_ok_for_a_fresh_agent(with_coder: Path, mocker) -> None:
    """A new agent has no socket and runs Hermes' default local terminal."""
    check = _docker_socket_check(with_coder, mocker, "local")
    assert check.status == "ok"
    assert "not mounted" in check.detail


def test_doctor_docker_socket_warns_on_legacy_mount(
    with_coder: Path, cfg: AgentsConfig, mocker
) -> None:
    """Fragments before 2026-11 mounted the socket in every Hermes agent;
    doctor names `agx reseat` as the fix."""
    doc = compose.read_compose_doc(cfg)
    sock = cfg.vm_runtime.docker_socket_path
    doc["services"]["hermes-coder"]["volumes"].append(f"{sock}:{sock}")
    compose.write_compose_atomically(cfg, doc)

    check = _docker_socket_check(with_coder, mocker, "local")
    assert check.status == "warn"
    assert "agx reseat coder" in check.detail


def test_doctor_docker_socket_fails_on_docker_backend(with_coder: Path, mocker) -> None:
    """Hermes' docker sandbox doesn't work under agx — the terminal tools
    fail — so doctor fails and says how to switch back."""
    check = _docker_socket_check(with_coder, mocker, "docker")
    assert check.status == "fail"
    assert "terminal.backend" in check.detail
    assert "local" in check.detail


def test_doctor_table_wraps_long_detail_in_human_mode(with_coder: Path, mocker, capsys) -> None:
    """A very long detail string would otherwise blow out the column
    width and break the separator. Confirm we wrap onto continuation
    lines (the first line fits in a sensible width, no single line
    exceeds the simulated terminal width).
    """
    import shutil

    _stub_minimal_doctor(mocker)
    mocker.patch(
        "agx_cli.compose_runner.ps",
        return_value=_ok(json.dumps([{"Service": "hermes-coder", "State": "running"}])),
    )
    mocker.patch.object(shutil, "get_terminal_size", return_value=os_terminal_size(80))
    # Force a long detail by injecting a fail check into doctor's run.
    real_doctor = ops.doctor

    def patched_doctor(**kw):
        report = real_doctor(**kw)
        return report

    long_msg = "x " * 200
    # Easiest: invoke _emit_doctor_table directly with a fabricated report.
    report = ops.DoctorReport()
    report.add("a.long.check.name", "fail", long_msg.strip())
    ops._emit_doctor_table(report)
    out = capsys.readouterr().out
    for line in out.splitlines():
        assert len(line) <= 80, f"line exceeds 80 cols: {line!r}"


def os_terminal_size(cols: int) -> os.terminal_size:
    """Helper: build an os.terminal_size-like object."""
    return os.terminal_size((cols, 24))


def test_doctor_table_human_path_goes_through_ui_echo_human(mocker) -> None:
    """ops.py must not call click.echo directly — every output line goes
    through ui.py so --json/--yes stay auditable in one module. The
    human table renderer uses the ui.echo_human helper for its custom
    wrapped layout."""
    echo = mocker.patch("agx_cli.ui.echo_human")
    report = ops.DoctorReport()
    report.add("check_a", "ok", "fine")
    report.add("check_b", "fail", "broken")

    ops._emit_doctor_table(report)

    lines = [c.args[0] for c in echo.call_args_list]
    assert any("check_a" in ln for ln in lines)
    assert any("check_b" in ln for ln in lines)
    assert any(ln.startswith("check") for ln in lines)  # header line


def test_doctor_table_json_path_skips_echo_human(mocker) -> None:
    """Under --json the table goes through ui.table (single JSON array);
    the human renderer must not add stray lines around it."""
    mocker.patch("agx_cli.ui.is_json", return_value=True)
    echo = mocker.patch("agx_cli.ui.echo_human")
    table = mocker.patch("agx_cli.ui.table")
    report = ops.DoctorReport()
    report.add("check_a", "ok")

    ops._emit_doctor_table(report)

    echo.assert_not_called()
    table.assert_called_once()


def test_doctor_flags_data_dir_eacces(with_coder: Path, mocker) -> None:
    """Reproduce the canonical `agx exec` permission failure: stat
    /opt/data returns EACCES because the dir is owned by uid 10000 and
    the toolkit's RUNTIME_UID exec is uid 1000. The doctor check must
    fail and point the user at `agx fix-perms`.
    """
    mocker.patch(
        "agx_cli.mp.info_vm",
        return_value=_ok(json.dumps({"info": {"agents": {"state": "Running"}}})),
    )

    def runner(vm_name: str, *cmd: str, check: bool = True) -> MpResult:
        joined = " ".join(cmd)
        if "is-active" in joined:
            return _ok("active\n")
        if "stat" in cmd and "/opt/data" in cmd:
            return MpResult(
                stdout="",
                stderr="stat: cannot stat '/opt/data': Permission denied\n",
                returncode=1,
            )
        if cmd[:2] == ("cat", "/proc/meminfo"):
            return _ok("MemTotal: 8388608 kB\nMemAvailable: 4194304 kB\n")
        if cmd[:1] == ("nproc",):
            return _ok("4\n")
        if cmd[:2] == ("cat", "/proc/loadavg"):
            return _ok("0.42 0.31 0.25 1/123 4567\n")
        return _ok("ok\n")

    mocker.patch("agx_cli.mp.exec_in_vm", side_effect=runner)
    mocker.patch(
        "agx_cli.compose_runner.ps",
        return_value=_ok(json.dumps([{"Service": "hermes-coder", "State": "running"}])),
    )
    with pytest.raises(HealthCheckFailure):
        ops.doctor(config_path=with_coder)


def test_doctor_warns_on_data_dir_owner_mismatch(with_coder: Path, mocker) -> None:
    """stat succeeds but owner uid != RUNTIME_UID — warns (not fails) with
    a remediation hint pointing at `agx fix-perms`. The user can still
    function (e.g. running `agx exec --root`) but real exec at uid 1000
    will hit issues, so flag it loudly.
    """
    _stub_minimal_doctor(mocker)
    # Override the stat probe to return a mismatched owner.

    def runner(vm_name: str, *cmd: str, check: bool = True) -> MpResult:
        joined = " ".join(cmd)
        if "is-active" in joined:
            return _ok("active\n")
        if "stat" in cmd and "/opt/data" in cmd:
            return _ok("700 10000\n")
        if cmd[:2] == ("cat", "/proc/meminfo"):
            return _ok("MemTotal: 8388608 kB\nMemAvailable: 4194304 kB\n")
        if cmd[:1] == ("nproc",):
            return _ok("4\n")
        if cmd[:2] == ("cat", "/proc/loadavg"):
            return _ok("0.42 0.31 0.25 1/123 4567\n")
        return _ok("ok\n")

    mocker.patch("agx_cli.mp.exec_in_vm", side_effect=runner)
    mocker.patch(
        "agx_cli.compose_runner.ps",
        return_value=_ok(json.dumps([{"Service": "hermes-coder", "State": "running"}])),
    )
    report = ops.doctor(config_path=with_coder)
    matches = [c for c in report.checks if c.name == "coder.data_dir_access" and c.status == "warn"]
    assert matches, "expected a warn for the data_dir_access check"
    assert "fix-perms" in matches[0].detail


def test_doctor_flags_hermes_doctor_failure(with_coder: Path, mocker) -> None:
    """Pass every check except the in-container `hermes doctor` call."""
    mocker.patch(
        "agx_cli.mp.info_vm",
        return_value=_ok(json.dumps({"info": {"agents": {"state": "Running"}}})),
    )

    def conditional_runner(vm_name: str, *cmd: str, check: bool = True) -> MpResult:
        joined = " ".join(cmd)
        if "hermes" in joined and "doctor" in joined:
            return _fail("doctor says no")
        if cmd[:2] == ("cat", "/proc/meminfo"):
            return _ok("MemTotal: 8388608 kB\nMemAvailable: 4194304 kB\n")
        if cmd[:1] == ("nproc",):
            return _ok("4\n")
        if cmd[:2] == ("cat", "/proc/loadavg"):
            return _ok("0.42 0.31 0.25 1/123 4567\n")
        return _ok(stdout="ok\n")

    mocker.patch("agx_cli.mp.exec_in_vm", side_effect=conditional_runner)
    mocker.patch(
        "agx_cli.compose_runner.ps",
        return_value=_ok(json.dumps([{"Service": "hermes-coder", "State": "running"}])),
    )
    with pytest.raises(HealthCheckFailure):
        ops.doctor(config_path=with_coder)


def test_hermes_doctor_issue_report_is_warn_not_fail(cfg: AgentsConfig, mocker) -> None:
    """Hermes >= v0.21.6 exits 1 whenever `hermes doctor` finds ANY issue
    (incl. advisory WAL-on-9p notes) — older images exited 0 with the
    same findings. A completed run that reports issues is a `warn` with
    the flagged lines; only a run that couldn't happen is a `fail`.
    Mapping the former to fail rolled back a healthy upgrade."""
    from agx_cli.ops import DoctorReport, _check_hermes_doctor

    out = (
        "◆ Database\n"
        "  ⚠ state.db is in WAL mode on a cross-VM filesystem (virtiofs/9p, 168.0 KB)\n"
        "  ✗ ~/.local/bin/hermes not found\n"
        "  ✓ config.yaml ok\n"
        "Found 2 issue(s) to address:\n"
    )
    mocker.patch("agx_cli.mp.exec_in_vm", return_value=MpResult(out, "", 1))
    report = DoctorReport()
    _check_hermes_doctor(cfg, "hermes-coder", "coder", report)
    [check] = report.checks
    assert check.status == "warn"
    assert "reported 2 issue(s)" in check.detail
    assert "WAL mode on a cross-VM filesystem" in check.detail
    assert "✓ config.yaml" not in check.detail
    assert "agx exec coder -- hermes doctor" in check.detail

    # Could not run at all → still a hard fail.
    mocker.patch(
        "agx_cli.mp.exec_in_vm",
        return_value=MpResult("", 'exec: "hermes": executable file not found in $PATH', 126),
    )
    report = DoctorReport()
    _check_hermes_doctor(cfg, "hermes-coder", "coder", report)
    assert report.checks[0].status == "fail"
    assert "executable file not found" in report.checks[0].detail


def test_hermes_doctor_detail_lists_numbered_issues_one_per_line(cfg: AgentsConfig, mocker) -> None:
    """Hermes' own "Found N issue(s) to address:" list is what the detail
    shows (one ``- item`` line each) — not the much longer ⚠ list, where
    every unconfigured optional integration is a line."""
    from agx_cli.ops import DoctorReport, _check_hermes_doctor

    out = (
        "  ⚠ discord.py (optional, not installed)\n"
        "  ⚠ Nous Portal auth (not logged in)\n"
        "\n"
        "  Found 2 issue(s) to address:\n"
        "\n"
        "  1. Run 'hermes setup' to configure missing API keys for full tool access\n"
        "  2. WhatsApp bridge has 3 npm vulnerabilities; wait for an upstream lockfile fix\n"
        "\n"
        "  Tip: run 'hermes doctor --fix' to auto-fix what's possible.\n"
    )
    mocker.patch("agx_cli.mp.exec_in_vm", return_value=MpResult(out, "", 1))
    report = DoctorReport()
    _check_hermes_doctor(cfg, "hermes-coder", "coder", report)
    [check] = report.checks
    assert check.status == "warn"
    assert check.detail.splitlines() == [
        "`hermes doctor` reported 2 issue(s):",
        "- Run 'hermes setup' to configure missing API keys for full tool access",
        "- WhatsApp bridge has 3 npm vulnerabilities; wait for an upstream lockfile fix",
        "full list: `agx exec coder -- hermes doctor`",
    ]


def test_doctor_arm64_emulation_warns_when_firecrawl_running_on_arm64(
    with_coder: Path, mocker, cfg: AgentsConfig
) -> None:
    """On arm64 hosts, the firecrawl nuq-postgres image runs under
    qemu emulation (upstream ships no arm64 tag). The doctor must
    flag this so users aren't surprised by slow Postgres init.
    """
    mocker.patch("agx_cli.firecrawl_cmd._docker_arch", return_value="arm64")
    mocker.patch("agx_cli.firecrawl_cmd.is_installed", return_value=True)
    _stub_minimal_doctor(mocker)
    mocker.patch(
        "agx_cli.compose_runner.ps",
        return_value=_ok(json.dumps([{"Service": "hermes-coder", "State": "running"}])),
    )

    report = ops.doctor(config_path=with_coder)
    [check] = [c for c in report.checks if c.name == "arm64_emulation"]
    assert check.status == "warn"
    assert "nuq-postgres" in check.detail


def test_doctor_arm64_emulation_silent_when_firecrawl_absent(
    with_coder: Path, mocker, cfg: AgentsConfig
) -> None:
    """Don't warn on arm64 if firecrawl isn't installed — nothing
    is being emulated. Stays at ok with a 'not installed' detail.
    """
    mocker.patch("agx_cli.firecrawl_cmd._docker_arch", return_value="arm64")
    mocker.patch("agx_cli.firecrawl_cmd.is_installed", return_value=False)
    _stub_minimal_doctor(mocker)
    mocker.patch(
        "agx_cli.compose_runner.ps",
        return_value=_ok(json.dumps([{"Service": "hermes-coder", "State": "running"}])),
    )

    report = ops.doctor(config_path=with_coder)
    [check] = [c for c in report.checks if c.name == "arm64_emulation"]
    assert check.status == "ok"


def test_doctor_arm64_emulation_silent_on_amd64_host(
    with_coder: Path, mocker, cfg: AgentsConfig
) -> None:
    """Most hosts are amd64 — the probe should be a quiet ok line,
    not a noisy warn.
    """
    mocker.patch("agx_cli.firecrawl_cmd._docker_arch", return_value="amd64")
    _stub_minimal_doctor(mocker)
    mocker.patch(
        "agx_cli.compose_runner.ps",
        return_value=_ok(json.dumps([{"Service": "hermes-coder", "State": "running"}])),
    )

    report = ops.doctor(config_path=with_coder)
    [check] = [c for c in report.checks if c.name == "arm64_emulation"]
    assert check.status == "ok"


def test_doctor_firecrawl_warns_when_installed_and_wired_but_down(
    cfg: AgentsConfig, mocker
) -> None:
    """The migration-loss gap: compose still defines the firecrawl
    services and an agent is still wired to them, but the containers
    aren't running (the in-VM Docker state didn't survive the VM
    rebuild). Must warn so the silent scrape failures get surfaced.
    """
    from agx_cli.ops import DoctorReport, _check_firecrawl_running

    mocker.patch(
        "agx_cli.firecrawl_cmd._firecrawl_services_in_compose",
        return_value=["firecrawl-api", "firecrawl-redis"],
    )
    mocker.patch("agx_cli.firecrawl_cmd._service_running", return_value=False)
    mocker.patch("agx_cli.firecrawl_cmd._list_wired_agents", return_value=["coder"])

    report = DoctorReport()
    _check_firecrawl_running(cfg, report)
    [check] = [c for c in report.checks if c.name == "firecrawl_running"]
    assert check.status == "warn"
    assert "coder" in check.detail
    assert "agx firecrawl up" in check.detail


def test_doctor_firecrawl_ok_when_running(cfg: AgentsConfig, mocker) -> None:
    """Healthy stack — quiet ok line."""
    from agx_cli.ops import DoctorReport, _check_firecrawl_running

    mocker.patch(
        "agx_cli.firecrawl_cmd._firecrawl_services_in_compose",
        return_value=["firecrawl-api"],
    )
    mocker.patch("agx_cli.firecrawl_cmd._service_running", return_value=True)

    report = DoctorReport()
    _check_firecrawl_running(cfg, report)
    [check] = [c for c in report.checks if c.name == "firecrawl_running"]
    assert check.status == "ok"
    assert check.detail == "running"


def test_doctor_firecrawl_ok_when_not_installed(cfg: AgentsConfig, mocker) -> None:
    """No firecrawl services in compose — nothing to flag."""
    from agx_cli.ops import DoctorReport, _check_firecrawl_running

    mocker.patch("agx_cli.firecrawl_cmd._firecrawl_services_in_compose", return_value=[])

    report = DoctorReport()
    _check_firecrawl_running(cfg, report)
    [check] = [c for c in report.checks if c.name == "firecrawl_running"]
    assert check.status == "ok"
    assert "not installed" in check.detail


def test_doctor_firecrawl_quiet_when_stopped_and_unwired(cfg: AgentsConfig, mocker) -> None:
    """Compose blocks but no agent wired (no key in the project .env):
    nothing depends on the stack, so doctor doesn't nag."""
    from agx_cli.ops import DoctorReport, _check_firecrawl_running

    mocker.patch(
        "agx_cli.firecrawl_cmd._firecrawl_services_in_compose",
        return_value=["firecrawl-api", "firecrawl-redis"],
    )
    mocker.patch("agx_cli.firecrawl_cmd._service_running", return_value=False)
    mocker.patch("agx_cli.firecrawl_cmd._list_wired_agents", return_value=[])

    report = DoctorReport()
    _check_firecrawl_running(cfg, report)
    [check] = [c for c in report.checks if c.name == "firecrawl_running"]
    assert check.status == "ok"
    assert "down" in check.detail


# ---------- doctor: llama-cpp per-model services ----------


def _seed_llamacpp_service(cfg: AgentsConfig, *slugs: str) -> None:
    body = "services:\n"
    for slug in slugs:
        body += f"  llama-cpp-{slug}:\n    image: x\n"
    (cfg.paths.host_data_dir / "docker-compose.yml").write_text(body, encoding="utf-8")


def test_doctor_llamacpp_warns_when_defined_but_absent(cfg: AgentsConfig, mocker) -> None:
    """The VM-rebuild stranding class: the compose blocks survive the
    migration, the containers don't. Same gap _check_firecrawl_running
    covers — gate on compose presence, warn with the recovery hint.
    """
    from agx_cli.ops import DoctorReport, _check_inference_llamacpp

    _seed_llamacpp_service(cfg, "qwen")
    mocker.patch("agx_cli.compose_runner.ps", return_value=_ok("[]"))

    report = DoctorReport()
    _check_inference_llamacpp(cfg, report)
    [check] = [c for c in report.checks if c.name == "inference_llamacpp"]
    assert check.status == "warn"
    assert "llama-cpp-qwen" in check.detail
    assert "not running" in check.detail
    # The recovery hint must name the REAL command — loading lives under
    # the `inference` group (`agx inference load ...`); the `model`
    # group has no `load` subcommand.
    assert "agx inference load llama-cpp" in check.detail
    assert "agx model load" not in check.detail


def test_doctor_llamacpp_ok_when_running(cfg: AgentsConfig, mocker) -> None:
    from agx_cli.ops import DoctorReport, _check_inference_llamacpp

    _seed_llamacpp_service(cfg, "qwen")
    mocker.patch(
        "agx_cli.compose_runner.ps",
        return_value=_ok(json.dumps([{"Service": "llama-cpp-qwen", "State": "running"}])),
    )

    report = DoctorReport()
    _check_inference_llamacpp(cfg, report)
    [check] = [c for c in report.checks if c.name == "inference_llamacpp"]
    assert check.status == "ok"


def test_doctor_llamacpp_warns_on_partial_stranding(cfg: AgentsConfig, mocker) -> None:
    """Two services defined, one exited — only the stranded one is named."""
    from agx_cli.ops import DoctorReport, _check_inference_llamacpp

    _seed_llamacpp_service(cfg, "qwen", "phi")
    mocker.patch(
        "agx_cli.compose_runner.ps",
        return_value=_ok(
            json.dumps(
                [
                    {"Service": "llama-cpp-qwen", "State": "running"},
                    {"Service": "llama-cpp-phi", "State": "exited"},
                ]
            )
        ),
    )

    report = DoctorReport()
    _check_inference_llamacpp(cfg, report)
    [check] = [c for c in report.checks if c.name == "inference_llamacpp"]
    assert check.status == "warn"
    assert "llama-cpp-phi" in check.detail
    assert "llama-cpp-qwen" not in check.detail


def test_doctor_llamacpp_skips_when_none_defined(cfg: AgentsConfig, mocker) -> None:
    """Most users won't run local inference — no compose entries means
    an ok/skip, not a probe.
    """
    from agx_cli.ops import DoctorReport, _check_inference_llamacpp

    ps_spy = mocker.patch("agx_cli.compose_runner.ps", return_value=_ok("[]"))

    report = DoctorReport()
    _check_inference_llamacpp(cfg, report)
    [check] = [c for c in report.checks if c.name == "inference_llamacpp"]
    assert check.status == "ok"
    assert "skipped" in check.detail
    ps_spy.assert_not_called()


def test_doctor_inference_health_covers_both_engines(cfg: AgentsConfig, mocker) -> None:
    """_check_inference_health fans out to BOTH the ollama probe and the
    per-model llama-cpp probes — the llama-cpp half was the doctor
    blind spot (docstring claimed it, code skipped it).
    """
    from agx_cli.ops import DoctorReport, _check_inference_health

    _seed_llamacpp_service(cfg, "qwen")
    mocker.patch("agx_cli.compose_runner.ps", return_value=_ok("[]"))

    report = DoctorReport()
    _check_inference_health(cfg, report)
    names = {c.name for c in report.checks}
    assert "inference_ollama" in names
    assert "inference_llamacpp" in names


def test_doctor_version_check_reports_tag_when_running(
    with_coder: Path, cfg: AgentsConfig, mocker
) -> None:
    """``<agent>.version`` MUST show the tag the container is
    actually running — the most useful "what version am I on?" answer
    in the doctor output. Works for both Hermes and OpenClaw because
    the compose ``image:`` field is universal."""
    _stub_minimal_doctor(mocker)
    mocker.patch(
        "agx_cli.compose_runner.ps",
        return_value=_ok(json.dumps([{"Service": "hermes-coder", "State": "running"}])),
    )

    # Override the default exec_in_vm to serve `docker inspect` with
    # an image that matches the compose pin (cfg fixture pins v1.0.0).
    def runner(vm_name: str, *cmd: str, check: bool = True):
        joined = " ".join(cmd)
        if "is-active" in joined:
            return _ok("active\n")
        if "stat" in cmd and "/opt/data" in cmd:
            return _ok("755 1000\n")
        if cmd[:2] == ("cat", "/proc/meminfo"):
            return _ok("MemTotal: 8388608 kB\nMemAvailable: 4194304 kB\n")
        if cmd[:1] == ("nproc",):
            return _ok("4\n")
        if cmd[:2] == ("cat", "/proc/loadavg"):
            return _ok("0.42 0.31 0.25 1/123 4567\n")
        if cmd[:3] == ("docker", "inspect", "hermes-coder") and "{{.Config.Image}}" in cmd:
            return _ok("nousresearch/hermes-agent:v1.0.0\n")
        return _ok("ok\n")

    mocker.patch("agx_cli.mp.exec_in_vm", side_effect=runner)

    report = ops.doctor(config_path=with_coder)
    [check] = [c for c in report.checks if c.name == "coder.version"]
    assert check.status == "ok"
    assert check.detail == "v1.0.0"


def test_doctor_version_check_shows_hermes_semver_alongside_tag(
    with_coder: Path, cfg: AgentsConfig, mocker
) -> None:
    """Hermes has a dual versioning scheme — calver image tags
    (v2026.7.7.2) and an app semver (v0.18.2). `hermes --version`
    prints both; the doctor detail surfaces the semver next to the
    tag so the user can correlate with upstream release notes."""
    _stub_minimal_doctor(mocker)
    mocker.patch(
        "agx_cli.compose_runner.ps",
        return_value=_ok(json.dumps([{"Service": "hermes-coder", "State": "running"}])),
    )

    def runner(vm_name: str, *cmd: str, check: bool = True):
        joined = " ".join(cmd)
        if "is-active" in joined:
            return _ok("active\n")
        if "stat" in cmd and "/opt/data" in cmd:
            return _ok("755 1000\n")
        if cmd[:2] == ("cat", "/proc/meminfo"):
            return _ok("MemTotal: 8388608 kB\nMemAvailable: 4194304 kB\n")
        if cmd[:1] == ("nproc",):
            return _ok("4\n")
        if cmd[:2] == ("cat", "/proc/loadavg"):
            return _ok("0.42 0.31 0.25 1/123 4567\n")
        if cmd[:3] == ("docker", "inspect", "hermes-coder") and "{{.Config.Image}}" in cmd:
            return _ok("nousresearch/hermes-agent:v1.0.0\n")
        if "hermes" in cmd and "--version" in cmd:
            return _ok("Hermes Agent v0.18.2 (2026.7.7.2) · upstream 9de9c25f\n")
        return _ok("ok\n")

    mocker.patch("agx_cli.mp.exec_in_vm", side_effect=runner)

    report = ops.doctor(config_path=with_coder)
    [check] = [c for c in report.checks if c.name == "coder.version"]
    assert check.status == "ok"
    assert check.detail == "v1.0.0 (app v0.18.2)"


def test_doctor_version_check_omits_semver_when_probe_fails(
    with_coder: Path, cfg: AgentsConfig, mocker
) -> None:
    """Older images (or a container mid-restart) may not answer
    `hermes --version` — the detail must degrade to the plain tag,
    never block or garble the check."""
    _stub_minimal_doctor(mocker)
    mocker.patch(
        "agx_cli.compose_runner.ps",
        return_value=_ok(json.dumps([{"Service": "hermes-coder", "State": "running"}])),
    )

    def runner(vm_name: str, *cmd: str, check: bool = True):
        joined = " ".join(cmd)
        if "is-active" in joined:
            return _ok("active\n")
        if "stat" in cmd and "/opt/data" in cmd:
            return _ok("755 1000\n")
        if cmd[:2] == ("cat", "/proc/meminfo"):
            return _ok("MemTotal: 8388608 kB\nMemAvailable: 4194304 kB\n")
        if cmd[:1] == ("nproc",):
            return _ok("4\n")
        if cmd[:2] == ("cat", "/proc/loadavg"):
            return _ok("0.42 0.31 0.25 1/123 4567\n")
        if cmd[:3] == ("docker", "inspect", "hermes-coder") and "{{.Config.Image}}" in cmd:
            return _ok("nousresearch/hermes-agent:v1.0.0\n")
        if "hermes" in cmd and "--version" in cmd:
            return _fail("no such option: --version")
        return _ok("ok\n")

    mocker.patch("agx_cli.mp.exec_in_vm", side_effect=runner)

    report = ops.doctor(config_path=with_coder)
    [check] = [c for c in report.checks if c.name == "coder.version"]
    assert check.status == "ok"
    assert check.detail == "v1.0.0"


def test_doctor_version_check_warns_on_pin_vs_runtime_drift(
    with_coder: Path, cfg: AgentsConfig, mocker
) -> None:
    """Hand-edited compose with no follow-up restart leaves the
    container running an older tag than what's pinned. Surface as
    ``warn`` with the exact ``agx restart <name>`` hint — without
    this the user only sees the new pin in ``agx list`` and assumes
    the upgrade took.
    """
    _stub_minimal_doctor(mocker)
    mocker.patch(
        "agx_cli.compose_runner.ps",
        return_value=_ok(json.dumps([{"Service": "hermes-coder", "State": "running"}])),
    )

    def runner(vm_name: str, *cmd: str, check: bool = True):
        joined = " ".join(cmd)
        if "is-active" in joined:
            return _ok("active\n")
        if "stat" in cmd and "/opt/data" in cmd:
            return _ok("755 1000\n")
        if cmd[:2] == ("cat", "/proc/meminfo"):
            return _ok("MemTotal: 8388608 kB\nMemAvailable: 4194304 kB\n")
        if cmd[:1] == ("nproc",):
            return _ok("4\n")
        if cmd[:2] == ("cat", "/proc/loadavg"):
            return _ok("0.42 0.31 0.25 1/123 4567\n")
        if cmd[:3] == ("docker", "inspect", "hermes-coder") and "{{.Config.Image}}" in cmd:
            # Container running v0.9.0; compose fixture pins v1.0.0.
            return _ok("nousresearch/hermes-agent:v0.9.0\n")
        return _ok("ok\n")

    mocker.patch("agx_cli.mp.exec_in_vm", side_effect=runner)

    report = ops.doctor(config_path=with_coder)
    [check] = [c for c in report.checks if c.name == "coder.version"]
    assert check.status == "warn"
    assert "v0.9.0" in check.detail
    assert "v1.0.0" in check.detail
    assert "agx restart coder" in check.detail


def test_doctor_version_check_falls_back_when_container_down(
    with_coder: Path, cfg: AgentsConfig, mocker
) -> None:
    """If the container isn't running, ``docker inspect`` errors —
    the version check should still surface the compose pin (the
    user wants "what version am I on?" even when the container is
    down) and defer the actual "container down" complaint to the
    parallel ``<agent>.container`` check (avoid duplicate noise).
    """
    _stub_minimal_doctor(mocker)
    mocker.patch(
        "agx_cli.compose_runner.ps",
        return_value=_ok(json.dumps([{"Service": "hermes-coder", "State": "exited"}])),
    )

    base = _doctor_runner_with_auth(None, host_data_dir=cfg.paths.host_data_dir)

    def runner(vm_name: str, *cmd: str, check: bool = True):
        if cmd[:3] == ("docker", "inspect", "hermes-coder"):
            return MpResult(stdout="", stderr="No such container", returncode=1)
        return base(vm_name, *cmd, check=check)

    mocker.patch("agx_cli.mp.exec_in_vm", side_effect=runner)

    # The container-state failure makes doctor raise HealthCheckFailure
    # after emitting the full report. We exercise the version-check
    # helper directly so we don't have to also placate every other
    # check just to read one row.
    from agx_cli.ops import DoctorReport, _check_agent_version

    report = DoctorReport()
    _check_agent_version(cfg, "hermes-coder", "coder", "hermes", report)
    version_checks = [c for c in report.checks if c.name == "coder.version"]
    assert version_checks
    # Pin still reported; status ok (the parallel .container check owns
    # the "container down" complaint).
    assert version_checks[0].status == "ok"
    assert "v1.0.0" in version_checks[0].detail
    assert "container not running" in version_checks[0].detail


def _seed_agent_config(cfg: AgentsConfig, agent: str, model: str) -> None:
    """Write the agent's config.yaml so ``hermes_config.read_doc`` can
    pick it up. Seeds the bare-string form of ``model:`` (Hermes also
    accepts a dict — covered by ``_seed_agent_config_dict_model``).
    """
    from agx_cli import hermes_config

    p = hermes_config.config_path(cfg, agent)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(f"model: {model!r}\nproviders: {{}}\n", encoding="utf-8")


def _seed_agent_config_dict_model(cfg: AgentsConfig, agent: str, default: str) -> None:
    """Write the agent's config.yaml with the structured ``model:`` form
    the ``hermes model`` wizard produces:
    ``model: {default: <name>, provider: ..., base_url: ...}``.
    """
    from agx_cli import hermes_config

    p = hermes_config.config_path(cfg, agent)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        f"model:\n  default: {default}\n  provider: openai-codex\n"
        f"  base_url: https://chatgpt.com/backend-api/codex\nproviders: {{}}\n",
        encoding="utf-8",
    )


def _doctor_runner_with_auth(auth_json: str | None, *, host_data_dir: Path | None = None):
    """Build a doctor exec_in_vm side_effect that returns ``auth_json``
    for ``cat /opt/data/auth.json`` (or rc=1 when None) and the usual
    healthy responses for everything else.

    If ``host_data_dir`` is given, ``cat /opt/data/config.yaml`` reads
    the host-side file at ``<host_data_dir>/<agent>/.data/config.yaml``
    so tests that seed config.yaml via the host filesystem continue to
    work although read_doc routes through ``docker compose exec cat``
    (the host user can't read the subuid-owned file).
    """

    def runner(vm_name: str, *cmd: str, check: bool = True) -> MpResult:
        joined = " ".join(cmd)
        if "is-active" in joined:
            return _ok("active\n")
        if "stat" in cmd and "/opt/data" in cmd:
            return _ok("755 1000\n")
        if cmd[:2] == ("cat", "/proc/meminfo"):
            return _ok("MemTotal: 8388608 kB\nMemAvailable: 4194304 kB\n")
        if cmd[:1] == ("nproc",):
            return _ok("4\n")
        if cmd[:2] == ("cat", "/proc/loadavg"):
            return _ok("0.42 0.31 0.25 1/123 4567\n")
        # The exec_in_vm argv passes through `docker compose ... exec <svc>
        # cat /opt/data/auth.json` — `cat` and the path sit at the tail,
        # not in cmd[:2]. Mirror the membership-check pattern used by
        # the codex_mount test.
        if "cat" in cmd and "/opt/data/auth.json" in cmd:
            if auth_json is None:
                return MpResult(stdout="", stderr="No such file", returncode=1)
            return _ok(auth_json)
        # Route config.yaml reads to the host-side seed when caller
        # provided host_data_dir. The container path /opt/data maps
        # to <data-dir>/<agent>/.data; we recover the agent name from
        # the service flag in the docker compose exec argv.
        if "cat" in cmd and "/opt/data/config.yaml" in cmd and host_data_dir is not None:
            agent: str | None = None
            for token in cmd:
                if token.startswith("hermes-"):
                    agent = token[len("hermes-") :]
                    break
            if agent:
                host_file = host_data_dir / agent / ".data" / "config.yaml"
                if host_file.exists():
                    return _ok(host_file.read_text(encoding="utf-8"))
            return MpResult(stdout="", stderr="No such file", returncode=1)
        return _ok("ok\n")

    return runner


def test_doctor_model_set_warns_when_provider_set_but_model_empty(
    with_coder: Path, cfg: AgentsConfig, mocker
) -> None:
    """Canonical misconfiguration: an active LLM provider is configured
    in auth.json but ``model:`` is empty in config.yaml. Interactive
    chat keeps working via the gateway's per-session runtime default,
    but headless aux calls (compression, cron, vision auto-fallback)
    silently fail with "<provider> request 'model' must be a non-empty
    string" — often masked downstream as "Bad file descriptor" when
    the stream cleanup hits an already-closed fd.
    """
    _seed_agent_config(cfg, "coder", "")

    mocker.patch(
        "agx_cli.mp.info_vm",
        return_value=_ok(json.dumps({"info": {"agents": {"state": "Running"}}})),
    )
    mocker.patch(
        "agx_cli.mp.exec_in_vm",
        side_effect=_doctor_runner_with_auth(
            '{"active_provider": "openai-codex"}', host_data_dir=cfg.paths.host_data_dir
        ),
    )
    mocker.patch(
        "agx_cli.compose_runner.ps",
        return_value=_ok(json.dumps([{"Service": "hermes-coder", "State": "running"}])),
    )

    report = ops.doctor(config_path=with_coder)
    [check] = [c for c in report.checks if c.name == "coder.model_set"]
    assert check.status == "warn"
    assert "openai-codex" in check.detail
    assert "hermes model" in check.detail  # remediation hint


def test_doctor_model_set_ok_when_model_and_provider_both_set(
    with_coder: Path, cfg: AgentsConfig, mocker
) -> None:
    _seed_agent_config(cfg, "coder", "gpt-5.5")

    mocker.patch(
        "agx_cli.mp.info_vm",
        return_value=_ok(json.dumps({"info": {"agents": {"state": "Running"}}})),
    )
    mocker.patch(
        "agx_cli.mp.exec_in_vm",
        side_effect=_doctor_runner_with_auth(
            '{"active_provider": "openai-codex"}', host_data_dir=cfg.paths.host_data_dir
        ),
    )
    mocker.patch(
        "agx_cli.compose_runner.ps",
        return_value=_ok(json.dumps([{"Service": "hermes-coder", "State": "running"}])),
    )

    report = ops.doctor(config_path=with_coder)
    [check] = [c for c in report.checks if c.name == "coder.model_set"]
    assert check.status == "ok"
    assert "gpt-5.5" in check.detail
    assert "openai-codex" in check.detail


def test_doctor_model_set_ok_when_model_is_dict_form(
    with_coder: Path, cfg: AgentsConfig, mocker
) -> None:
    """The ``hermes model`` interactive wizard writes ``model:`` as a
    dict (``{default, provider, base_url}``), not a bare string. The
    check must treat ``model.default`` as the resolved name; otherwise
    we'd false-positive warn on the post-wizard happy path.
    """
    _seed_agent_config_dict_model(cfg, "coder", "gpt-5.5")

    mocker.patch(
        "agx_cli.mp.info_vm",
        return_value=_ok(json.dumps({"info": {"agents": {"state": "Running"}}})),
    )
    mocker.patch(
        "agx_cli.mp.exec_in_vm",
        side_effect=_doctor_runner_with_auth(
            '{"active_provider": "openai-codex"}', host_data_dir=cfg.paths.host_data_dir
        ),
    )
    mocker.patch(
        "agx_cli.compose_runner.ps",
        return_value=_ok(json.dumps([{"Service": "hermes-coder", "State": "running"}])),
    )

    report = ops.doctor(config_path=with_coder)
    [check] = [c for c in report.checks if c.name == "coder.model_set"]
    assert check.status == "ok"
    assert "gpt-5.5" in check.detail


def test_doctor_model_set_skipped_when_no_active_provider(
    with_coder: Path, cfg: AgentsConfig, mocker
) -> None:
    """A fresh agent with no LLM provider configured yet shouldn't trip
    the model_set warn — no provider means no aux call would fire
    anyway. Skip silently so the doctor stays quiet during onboarding.
    """
    _seed_agent_config(cfg, "coder", "")

    mocker.patch(
        "agx_cli.mp.info_vm",
        return_value=_ok(json.dumps({"info": {"agents": {"state": "Running"}}})),
    )
    mocker.patch(
        "agx_cli.mp.exec_in_vm",
        # auth.json present but empty (no active_provider)
        side_effect=_doctor_runner_with_auth("{}", host_data_dir=cfg.paths.host_data_dir),
    )
    mocker.patch(
        "agx_cli.compose_runner.ps",
        return_value=_ok(json.dumps([{"Service": "hermes-coder", "State": "running"}])),
    )

    report = ops.doctor(config_path=with_coder)
    [check] = [c for c in report.checks if c.name == "coder.model_set"]
    assert check.status == "ok"
    assert "no active provider" in check.detail


# ---------- runtime-user default for `docker compose exec` ----------


def test_in_vm_compose_exec_argv_defaults_to_runtime_user(cfg: AgentsConfig) -> None:
    """`docker compose exec` defaults to the image USER (root for the Hermes
    image). Files created by a root exec are unreadable by the long-running
    gateway process (which is `gosu hermes` to uid 1000) — silently breaks
    things like `hermes pairing approve` because the approval file ends up
    root:root. Every toolkit exec must default to --user 1000:1000.
    """
    argv = ops._compose_exec_in_vm_argv(cfg, "hermes-coder", "hermes", "pairing", "approve")
    assert "--user" in argv
    assert f"{ops.RUNTIME_UID}:{ops.RUNTIME_GID}" in argv
    # The --user pair must come BETWEEN "exec" and the service name, not
    # after the service name (which would be interpreted as args to the
    # in-container command).
    exec_idx = argv.index("exec")
    svc_idx = argv.index("hermes-coder")
    user_flag_idx = argv.index("--user")
    assert exec_idx < user_flag_idx < svc_idx


def test_in_vm_compose_exec_argv_as_root_omits_user(cfg: AgentsConfig) -> None:
    """The escape hatch for chown / apt install / other admin work."""
    argv = ops._compose_exec_in_vm_argv(
        cfg, "hermes-coder", "chown", "hermes:hermes", "/opt/data/x", as_root=True
    )
    assert "--user" not in argv


def test_in_vm_compose_exec_argv_includes_override_iff_present(cfg: AgentsConfig) -> None:
    """Exec paths must see the same merged compose view as the runner
    verbs — otherwise `docker compose exec` can't resolve a service whose
    definition depends on the override layer."""
    argv = ops._compose_exec_in_vm_argv(cfg, "hermes-coder", "true")
    assert argv.count("-f") == 1

    (cfg.paths.host_data_dir / "docker-compose.override.yml").write_text(
        "services: {}\n", encoding="utf-8"
    )
    argv = ops._compose_exec_in_vm_argv(cfg, "hermes-coder", "true")
    f_idx = [i for i, a in enumerate(argv) if a == "-f"]
    assert len(f_idx) == 2
    assert argv[f_idx[0] + 1].endswith("/docker-compose.yml")
    assert argv[f_idx[1] + 1].endswith("/docker-compose.override.yml")


def test_in_vm_compose_exec_argv_threads_env_vars(cfg: AgentsConfig) -> None:
    """Validation paths (hermes config validate via HERMES_CONFIG=...) need
    env injection. Helper threads them via -e KEY=VALUE on the subcommand.
    """
    argv = ops._compose_exec_in_vm_argv(
        cfg,
        "hermes-coder",
        "hermes",
        "config",
        "validate",
        no_tty=True,
        env={"HERMES_CONFIG": "/opt/data/config.yaml.new"},
    )
    assert "-e" in argv
    assert "HERMES_CONFIG=/opt/data/config.yaml.new" in argv
    assert "-T" in argv


# ---------- credential pool ----------


def _run_credential_pool_check(cfg: AgentsConfig, with_coder: Path, mocker, auth_json: str):
    _seed_agent_config_dict_model(cfg, "coder", "gpt-6-astra")
    mocker.patch(
        "agx_cli.mp.info_vm",
        return_value=_ok(json.dumps({"info": {"agents": {"state": "Running"}}})),
    )
    mocker.patch(
        "agx_cli.mp.exec_in_vm",
        side_effect=_doctor_runner_with_auth(auth_json, host_data_dir=cfg.paths.host_data_dir),
    )
    mocker.patch(
        "agx_cli.compose_runner.ps",
        return_value=_ok(json.dumps([{"Service": "hermes-coder", "State": "running"}])),
    )
    report = ops.doctor(config_path=with_coder, emit=False, raise_on_fail=False)
    [check] = [c for c in report.checks if c.name == "coder.credential_pool"]
    return check


def _pool(*entries: dict) -> str:
    return json.dumps(
        {"active_provider": "openai-codex", "credential_pool": {"openai-codex": list(entries)}}
    )


def test_doctor_credential_pool_fails_when_every_credential_is_dead(
    with_coder: Path, cfg: AgentsConfig, mocker
) -> None:
    """The "Provider authentication failed" class: Hermes marked the only
    Codex credential exhausted/token_expired. Detail must carry the
    reason and the in-container re-auth one-liner, never a token."""
    check = _run_credential_pool_check(
        cfg,
        with_coder,
        mocker,
        _pool(
            {
                "label": "openai-codex-oauth-1",
                "last_status": "exhausted",
                "last_error_reason": "token_expired",
                "access_token": "SECRET-ACCESS",
                "refresh_token": "SECRET-REFRESH",
            }
        ),
    )
    assert check.status == "fail"
    assert "exhausted/token_expired" in check.detail
    assert "hermes auth add openai-codex --type oauth --no-browser" in check.detail
    assert "SECRET" not in check.detail


def test_doctor_credential_pool_warns_when_some_credentials_remain(
    with_coder: Path, cfg: AgentsConfig, mocker
) -> None:
    check = _run_credential_pool_check(
        cfg,
        with_coder,
        mocker,
        _pool(
            {"label": "a", "last_status": "dead", "last_error_reason": "token_invalidated"},
            {"label": "b", "last_status": "ok"},
        ),
    )
    assert check.status == "warn"
    assert "1/2" in check.detail


def test_doctor_credential_pool_ok_and_edge_cases(
    with_coder: Path, cfg: AgentsConfig, mocker
) -> None:
    check = _run_credential_pool_check(
        cfg, with_coder, mocker, _pool({"label": "a", "last_status": "ok"}, {"label": "b"})
    )
    assert check.status == "ok" and "2 credential(s) healthy" in check.detail

    # Provider configured but nothing pooled for it → warn, not fail.
    check = _run_credential_pool_check(
        cfg, with_coder, mocker, json.dumps({"active_provider": "x", "credential_pool": {}})
    )
    assert check.status == "warn" and "no pooled credential" in check.detail


def test_doctor_firecrawl_quiet_after_deliberate_down(cfg: AgentsConfig, mocker) -> None:
    """`agx firecrawl down` records `stopped`; agents stay wired (their
    container env keeps the settings), so the flag is what keeps a
    deliberate stop from reading as a migration loss."""
    from agx_cli.ops import DoctorReport, _check_firecrawl_running

    mocker.patch(
        "agx_cli.firecrawl_cmd._firecrawl_services_in_compose",
        return_value=["firecrawl-api"],
    )
    mocker.patch("agx_cli.firecrawl_cmd._service_running", return_value=False)
    mocker.patch("agx_cli.firecrawl_cmd.read_state", return_value={"stopped": True})
    mocker.patch("agx_cli.firecrawl_cmd._list_wired_agents", return_value=["coder"])

    report = DoctorReport()
    _check_firecrawl_running(cfg, report)
    [check] = [c for c in report.checks if c.name == "firecrawl_running"]
    assert check.status == "ok"
    assert "agx firecrawl down" in check.detail


def test_start_checks_for_a_stray_honcho_key_first(
    with_coder: Path, mocker, tmp_path: Path
) -> None:
    reg = tmp_path / "registry.json"
    reg.write_text("{}")
    mocker.patch("agx_cli.memory.honcho.registry_path", return_value=reg)
    order: list[str] = []
    mocker.patch(
        "agx_cli.memory.honcho.defuse_before_start", side_effect=lambda *a: order.append("defuse")
    )
    mocker.patch(
        "agx_cli.compose_runner.start", side_effect=lambda *a: order.append("start") or _ok()
    )
    mocker.patch(
        "agx_cli.memory.honcho.reconcile_best_effort",
        side_effect=lambda *a: order.append("reconcile"),
    )
    ops.start("coder", config_path=with_coder)
    assert order == ["defuse", "start", "reconcile"]


def test_start_refuses_when_the_key_check_fails(with_coder: Path, mocker, tmp_path: Path) -> None:
    from agx_cli.errors import RuntimeFailure

    reg = tmp_path / "registry.json"
    reg.write_text("{}")
    mocker.patch("agx_cli.memory.honcho.registry_path", return_value=reg)
    mocker.patch("agx_cli.memory.honcho.defuse_before_start", side_effect=RuntimeFailure("x"))
    start = mocker.patch("agx_cli.compose_runner.start", return_value=_ok())
    with pytest.raises(RuntimeFailure):
        ops.start("coder", config_path=with_coder)
    start.assert_not_called()


# ---------- wait_for_hermes_gateway (agx upgrade) ----------


def _wait(cfg: AgentsConfig, **kw: Any) -> str:
    impl = ops._wait_for_hermes_gateway_impl  # type: ignore[attr-defined]
    result: str = impl(cfg, "hermes-coder", "coder", **kw)
    return result


def test_gateway_wait_returns_once_health_answers(cfg, mocker) -> None:
    answers = iter(
        [
            _fail('service "hermes-coder" is not running'),
            _ok(json.dumps({"error": "URLError: Connection refused", "desired": "running"})),
            _ok(json.dumps({"status": "ok", "version": "1.0.0", "desired": "running"})),
        ]
    )
    spy = mocker.patch("agx_cli.mp.exec_in_vm", side_effect=lambda *a, **k: next(answers))
    mocker.patch("time.sleep")
    assert _wait(cfg, timeout=60) == "gateway answering (Hermes 1.0.0)"
    assert spy.call_count == 3
    argv = spy.call_args.args
    assert "--user" in argv and "python3" in argv


def test_gateway_wait_skips_a_deliberately_stopped_gateway(cfg, mocker) -> None:
    mocker.patch(
        "agx_cli.mp.exec_in_vm",
        return_value=_ok(json.dumps({"error": "URLError: refused", "desired": "stopped"})),
    )
    assert "stopped on purpose" in _wait(cfg, timeout=60)


def test_gateway_wait_fails_after_the_timeout(cfg, mocker) -> None:
    mocker.patch(
        "agx_cli.mp.exec_in_vm",
        return_value=_ok(json.dumps({"error": "URLError: Connection refused"})),
    )
    mocker.patch("time.sleep")
    with pytest.raises(
        HealthCheckFailure, match=r"within 0 s \(last: URLError: Connection refused\)"
    ):
        _wait(cfg, timeout=0)


# ---------- default_plugins ----------


def _run_homes(cfg: AgentsConfig, mocker, result: MpResult) -> Any:
    from agx_cli.ops import DoctorReport, _check_hermes_homes

    mocker.patch("agx_cli.mp.exec_in_vm", return_value=result)
    report = DoctorReport()
    _check_hermes_homes(cfg, "hermes-coder", "coder", report)
    return report


def _run_default_plugins(cfg: AgentsConfig, mocker, result: MpResult) -> Any:
    """Only the default_plugins rows of the shared probe's report."""
    from agx_cli.ops import DoctorReport

    full = _run_homes(cfg, mocker, result)
    report = DoctorReport()
    report.checks = [c for c in full.checks if c.name == "coder.default_plugins"]
    return report


def _probe_out(env: str | None, homes: list[dict[str, Any]]) -> MpResult:
    return _ok(json.dumps({"env": env, "homes": homes}) + "\n")


def test_default_plugins_ok_when_opted_out_and_none_present(cfg, mocker) -> None:
    report = _run_default_plugins(cfg, mocker, _probe_out("1", [{"profile": None, "present": []}]))
    assert [(c.name, c.status) for c in report.checks] == [("coder.default_plugins", "ok")]


def test_default_plugins_names_installed_defaults_per_profile(cfg, mocker) -> None:
    report = _run_default_plugins(
        cfg,
        mocker,
        _probe_out(
            "1",
            [
                {"profile": None, "present": ["google", "qqbot"]},
                {"profile": "work", "present": ["weixin"]},
            ],
        ),
    )
    (check,) = report.checks
    assert check.status == "warn"
    assert "default profile: Hermes installed google, qqbot" in check.detail
    assert "`agx exec coder -- hermes plugins remove qqbot`" in check.detail
    assert "`agx exec coder -- hermes -p work plugins remove weixin`" in check.detail
    assert "reseat" not in check.detail


def test_default_plugins_asks_for_a_reseat_without_the_env(cfg, mocker) -> None:
    report = _run_default_plugins(cfg, mocker, _probe_out(None, [{"profile": None, "present": []}]))
    (check,) = report.checks
    assert check.status == "warn"
    assert "`agx reseat coder`" in check.detail


def test_default_plugins_respects_unattended_installs_turned_back_on(cfg, mocker) -> None:
    report = _run_default_plugins(
        cfg, mocker, _probe_out("0", [{"profile": None, "present": ["google"]}])
    )
    (check,) = report.checks
    assert check.status == "ok"
    assert "unattended installs are on" in check.detail


def test_default_plugins_quiet_when_container_down(cfg, mocker) -> None:
    report = _run_default_plugins(cfg, mocker, _fail('service "hermes-coder" is not running'))
    assert report.checks == []


def test_default_plugins_probe_reads_config_and_plugin_dirs(tmp_path: Path, monkeypatch) -> None:
    """Run the real in-container probe against a fake HERMES_HOME (ruamel
    only, like Hermes >= v0.23.4 images)."""
    import subprocess
    import sys

    from agx_cli.ops import _HERMES_HOMES_PROBE

    home = tmp_path / "data"
    (home / "plugins" / "google").mkdir(parents=True)
    (home / "config.yaml").write_text(
        "_default_plugins_installed:\n  - google\n  - qqbot\nweb:\n  keyless_fallback: false\n",
        encoding="utf-8",
    )
    work = home / "profiles" / "work"
    work.mkdir(parents=True)
    (work / "config.yaml").write_text("model: {}\nweb: {backend: firecrawl}\n", encoding="utf-8")
    script = _HERMES_HOMES_PROBE.replace("/opt/data", str(home))
    env = {k: v for k, v in os.environ.items() if k != "HERMES_DISABLE_LAZY_INSTALLS"}
    env["HERMES_DISABLE_LAZY_INSTALLS"] = "1"
    out = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, env=env, check=True
    ).stdout
    assert json.loads(out) == {
        "env": "1",
        "homes": [
            {"profile": None, "present": ["google"], "keyless": False},
            {"profile": "work", "present": [], "keyless": None},
        ],
    }


# ---------- plugin_loads ----------


def _run_plugin_loads(cfg: AgentsConfig, mocker, result: MpResult) -> list[Any]:
    from agx_cli.ops import DoctorReport, _check_plugin_loads

    mocker.patch("agx_cli.mp.exec_in_vm", return_value=result)
    report = DoctorReport()
    _check_plugin_loads(cfg, "hermes-coder", "coder", report)
    return report.checks


def _gateways(*gateways: dict[str, Any]) -> MpResult:
    return _ok(json.dumps({"gateways": list(gateways)}) + "\n")


def test_plugin_loads_warns_with_plugin_reason_and_restart(cfg, mocker) -> None:
    (check,) = _run_plugin_loads(
        cfg,
        mocker,
        _gateways(
            {"profile": None, "failed": {"notes": "load timed out after 10s"}, "lost": False},
            {"profile": "work", "failed": {"mail\x1b[2J": "boom"}, "lost": False},
        ),
    )
    assert (check.name, check.status) == ("coder.plugin_loads", "warn")
    assert "default profile: notes: load timed out after 10s" in check.detail
    assert "profile 'work': mail" in check.detail
    assert "`agx restart coder`" in check.detail
    assert "\x1b[2J" not in check.detail


@pytest.mark.parametrize(
    ("gateways", "status", "text"),
    [
        ([{"profile": None, "failed": {}, "lost": False}], "ok", "no plugin failed"),
        ([{"profile": None, "failed": {}, "lost": True}], "ok", "unknown for default profile"),
        ([], "ok", "no gateway running"),
        ([{"profile": None, "error": "PermissionError"}], "warn", "unreadable (PermissionError)"),
    ],
)
def test_plugin_loads_other_outcomes(cfg, mocker, gateways, status, text) -> None:
    (check,) = _run_plugin_loads(cfg, mocker, _gateways(*gateways))
    assert check.status == status
    assert text in check.detail


def test_plugin_loads_probe_failure_is_reported_and_container_down_is_not(cfg, mocker) -> None:
    (check,) = _run_plugin_loads(cfg, mocker, _fail("Traceback\nValueError: x"))
    assert (check.status, check.detail) == ("warn", "probe failed: ValueError: x")
    (check,) = _run_plugin_loads(cfg, mocker, _ok("garbage\n"))
    assert check.status == "warn"
    assert _run_plugin_loads(cfg, mocker, _fail('service "hermes-coder" is not running')) == []


def _probe_plugin_loads(tmp_path: Path, *, ticks_in_proc: int = 5000) -> Any:
    """Run the real probe against a fake HERMES_HOME and /proc. The gateway
    (pid 42) started 50 s after a boot at epoch 1_800_000_000."""
    import subprocess
    import sys

    from agx_cli.ops import _PLUGIN_LOADS_PROBE

    proc = tmp_path / "proc"
    (proc / "42").mkdir(parents=True, exist_ok=True)
    fields = ["S"] + ["0"] * 18 + [str(ticks_in_proc)] + ["0"] * 5
    (proc / "42" / "stat").write_text(f"42 (her mes) x) {' '.join(fields)}", encoding="utf-8")
    (proc / "stat").write_text("cpu 0\nbtime 1800000000\n", encoding="utf-8")
    script = (
        _PLUGIN_LOADS_PROBE.replace("/opt/data", str(tmp_path / "data"))
        .replace('"/proc/', f'"{proc}/')
        .replace('os.sysconf("SC_CLK_TCK")', "100")
    )
    out = subprocess.run(
        [sys.executable, "-c", script, "360"], capture_output=True, text=True, check=True
    ).stdout
    return json.loads(out)["gateways"]


def _log_line(offset: float, text: str, tag: str = "") -> str:
    """One Hermes log line, ``offset`` seconds after the fake gateway start."""
    import time

    at = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(1_800_000_050 + offset))
    return f"{at},123 WARNING{tag} hermes_cli.plugins: {text}\n"


def test_plugin_loads_probe_counts_only_the_running_gateways_start(tmp_path: Path) -> None:
    home = tmp_path / "data"
    logs = home / "logs"
    logs.mkdir(parents=True)
    state = {"pid": 42, "start_time": 5000, "served_profiles": ["work"]}
    (home / "gateway_state.json").write_text(json.dumps(state), encoding="utf-8")
    (logs / "errors.log").write_text(
        _log_line(-30, "Failed to load plugin 'fixed-since': before this start")
        + "Traceback (most recent call last):\n"
        + _log_line(11, "Failed to load plugin 'notes': load timed out after 10s (it's stuck)")
        + _log_line(12, "Failed to load plugin 'tagged': boom", tag=" [20270115_1]")
        + _log_line(12, "Plugin 'notes' called register_hook() after its load timed out; ignored")
        + _log_line(4000, "Failed to load plugin 'cli-only': a later CLI run"),
        encoding="utf-8",
    )
    work = home / "profiles" / "work"  # served by the default gateway
    (work / "logs").mkdir(parents=True)
    (work / "logs" / "errors.log").write_text(
        _log_line(5, "Failed to load plugin 'w': no"), encoding="utf-8"
    )
    (home / "profiles" / "idle").mkdir()  # no gateway at all

    assert _probe_plugin_loads(tmp_path) == [
        {
            "profile": None,
            "failed": {"notes": "load timed out after 10s (it's stuck)", "tagged": "boom"},
            "lost": False,
        },
        {"profile": "work", "failed": {"w": "no"}, "lost": False},
    ]
    # Same pid, other start time: the recorded gateway is gone, the pid was reused.
    assert _probe_plugin_loads(tmp_path, ticks_in_proc=9999) == []


def test_plugin_loads_probe_says_when_the_start_was_rotated_away(tmp_path: Path) -> None:
    logs = tmp_path / "data" / "logs"
    logs.mkdir(parents=True)
    (tmp_path / "data" / "gateway_state.json").write_text(
        json.dumps({"pid": 42, "start_time": 5000}), encoding="utf-8"
    )
    (logs / "errors.log").write_text(_log_line(9000, "later"), encoding="utf-8")
    assert _probe_plugin_loads(tmp_path)[0]["lost"] is False  # nothing rotated: the log is whole
    (logs / "errors.log.1").write_text(_log_line(8000, "later too"), encoding="utf-8")
    assert _probe_plugin_loads(tmp_path)[0]["lost"] is True


# ---------- container down vs. a missing file inside a running container ----------


def test_container_down_matches_only_dockers_own_messages() -> None:
    from agx_cli.compose_runner import container_down

    assert container_down('service "hermes-coder" is not running')
    assert container_down("Error response from daemon: No such container: hermes-coder")
    assert container_down("no such service: hermes-coder")
    assert not container_down("cat: /opt/data/auth.json: No such file or directory")
    assert not container_down("FileNotFoundError: [Errno 2] No such file or directory: 'state.db'")
    assert not container_down(None)


@pytest.mark.parametrize("check", ["model_set", "credential_pool"])
def test_auth_checks_skip_quietly_without_auth_json(cfg: AgentsConfig, mocker, check: str) -> None:
    """A running agent that has no auth.json yet (fresh, no provider set
    up) used to read "container not up": cat's "No such file or
    directory" matched the loose "no such" test."""
    from agx_cli.ops import DoctorReport

    _seed_agent_config(cfg, "coder", "")
    mocker.patch(
        "agx_cli.mp.exec_in_vm",
        return_value=_fail("cat: /opt/data/auth.json: No such file or directory"),
    )
    report = DoctorReport()
    getattr(ops, f"_check_hermes_{check}")(cfg, "hermes-coder", "coder", report)
    [result] = [c for c in report.checks if c.name == f"coder.{check}"]
    assert result.status == "ok"
    assert "no auth.json yet" in result.detail


@pytest.mark.parametrize("check", ["model_set", "credential_pool"])
def test_auth_checks_still_report_a_down_container(cfg: AgentsConfig, mocker, check: str) -> None:
    from agx_cli.ops import DoctorReport

    _seed_agent_config(cfg, "coder", "")
    mocker.patch(
        "agx_cli.mp.exec_in_vm", return_value=_fail('service "hermes-coder" is not running')
    )
    report = DoctorReport()
    getattr(ops, f"_check_hermes_{check}")(cfg, "hermes-coder", "coder", report)
    [result] = [c for c in report.checks if c.name == f"coder.{check}"]
    assert (result.status, result.detail) == ("warn", "container not up")


def test_web_keyless_warns_per_profile_where_unset(cfg, mocker) -> None:
    report = _run_homes(
        cfg,
        mocker,
        _probe_out(
            "1",
            [
                {"profile": None, "present": [], "keyless": False},
                {"profile": "work", "present": [], "keyless": None},
            ],
        ),
    )
    [check] = [c for c in report.checks if c.name == "coder.web_keyless"]
    assert check.status == "warn"
    assert (
        "`agx exec coder -- hermes -p work config set web.keyless_fallback false`" in check.detail
    )
    assert "default profile" not in check.detail
    assert "`agx reseat coder`" in check.detail


def test_web_keyless_ok_when_off_or_chosen(cfg, mocker) -> None:
    report = _run_homes(
        cfg, mocker, _probe_out("1", [{"profile": None, "present": [], "keyless": False}])
    )
    [check] = [c for c in report.checks if c.name == "coder.web_keyless"]
    assert (check.status, check.detail) == ("ok", "anonymous public web search off")

    report = _run_homes(
        cfg, mocker, _probe_out("1", [{"profile": "work", "present": [], "keyless": True}])
    )
    [check] = [c for c in report.checks if c.name == "coder.web_keyless"]
    assert check.status == "ok" and "by your choice in profile 'work'" in check.detail


def test_hermes_homes_probe_failure_reported_once_per_check(cfg, mocker) -> None:
    report = _run_homes(cfg, mocker, _fail("Traceback ... boom"))
    assert sorted((c.name, c.status) for c in report.checks) == [
        ("coder.default_plugins", "warn"),
        ("coder.web_keyless", "warn"),
    ]


def test_root_exec_in_hermes_gets_the_root_only_path(cfg: AgentsConfig) -> None:
    from agx_cli.compose import HERMES_ROOT_PATH

    argv = ops._compose_exec_in_vm_argv(cfg, "hermes-coder", "chown", "x", as_root=True)
    assert argv[argv.index("-e") + 1] == f"PATH={HERMES_ROOT_PATH}"
    # The runtime user keeps the image's PATH; other containers are untouched.
    assert "-e" not in ops._compose_exec_in_vm_argv(cfg, "hermes-coder", "id")
    assert "-e" not in ops._compose_exec_in_vm_argv(cfg, "openclaw-coder", "id", as_root=True)
    # An explicit env still wins.
    argv = ops._compose_exec_in_vm_argv(
        cfg, "hermes-coder", "id", as_root=True, env={"PATH": "/custom"}
    )
    assert argv[argv.index("-e") + 1] == "PATH=/custom"


def test_run_as_root_in_hermes_gets_the_root_only_path(cfg: AgentsConfig, mocker) -> None:
    from agx_cli import compose_runner
    from agx_cli.compose import HERMES_ROOT_PATH

    spy = mocker.patch("agx_cli.mp.exec_in_vm", return_value=_ok())
    compose_runner.run_as_root(cfg, "hermes-coder", "/usr/bin/id")
    assert f"PATH={HERMES_ROOT_PATH}" in spy.call_args.args
    compose_runner.run_as_root(cfg, "openclaw-coder", "chown", "-R", "1000:1000", "x")
    assert not any(str(a).startswith("PATH=") for a in spy.call_args.args)
