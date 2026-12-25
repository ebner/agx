"""Unit tests for `agx doctor-cron` — host cron that runs doctor and
mails on state change."""

from __future__ import annotations

import datetime
import email.policy
import json
from email.message import EmailMessage
from email.parser import BytesParser
from pathlib import Path
from typing import Any

import pytest

from agx_cli import config as cfg_mod
from agx_cli import doctor_cron
from agx_cli.config import AgentsConfig, HostConfig, PathsConfig, VmRuntimeConfig
from agx_cli.errors import RuntimeFailure, UserError
from agx_cli.ops import DoctorReport


@pytest.fixture
def cfg(tmp_path: Path) -> AgentsConfig:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    return AgentsConfig(
        paths=PathsConfig(host_data_dir=str(data_dir)),
        host=HostConfig(uid=1000, gid=1000),
        vm_runtime=VmRuntimeConfig(
            docker_socket_path="/run/user/1000/docker.sock", ubuntu_uid=1000, ubuntu_gid=1000
        ),
    )


@pytest.fixture
def saved_config(cfg: AgentsConfig, tmp_path: Path) -> Path:
    p = tmp_path / "config.toml"
    cfg_mod.save(cfg, p)
    return p


class FakeCrontab:
    def __init__(self) -> None:
        self.body = ""


@pytest.fixture
def fake_crontab(mocker) -> FakeCrontab:
    ct = FakeCrontab()
    mocker.patch("agx_cli.export_cmd._read_crontab", side_effect=lambda: ct.body)

    def _write(content: str) -> None:
        ct.body = content

    mocker.patch("agx_cli.export_cmd._write_crontab", side_effect=_write)
    return ct


@pytest.fixture
def sendmail(mocker):
    mocker.patch("agx_cli.doctor_cron._sendmail_path", return_value="/usr/sbin/sendmail")
    proc = mocker.MagicMock(returncode=0, stderr=b"")
    return mocker.patch("agx_cli.doctor_cron.subprocess.run", return_value=proc)


def _sent(sendmail) -> EmailMessage:
    raw = sendmail.call_args.kwargs["input"]
    return BytesParser(policy=email.policy.default).parsebytes(raw)  # type: ignore[return-value]


def _report(**checks: str) -> DoctorReport:
    r = DoctorReport()
    for name, status in checks.items():
        r.add(name, status, f"detail of {name}")
    return r


# ---------- install / uninstall / status ----------


def test_install_writes_marker_line_and_config(
    saved_config: Path, fake_crontab: FakeCrontab, sendmail, mocker
) -> None:
    mocker.patch("agx_cli.ui.emit")
    doctor_cron.install(
        every_minutes=10, mail_to=["ops@example.org"], binary="/x/agx", config_path=saved_config
    )
    assert doctor_cron.CRON_MARKER in fake_crontab.body
    assert "*/10 * * * * /x/agx --yes doctor-cron run" in fake_crontab.body
    reloaded = cfg_mod.load(saved_config)
    assert reloaded.doctor_cron.enabled is True
    assert reloaded.doctor_cron.every_minutes == 10
    assert reloaded.doctor_cron.mail_to == ["ops@example.org"]


def test_install_is_idempotent_and_keeps_foreign_lines(
    saved_config: Path, fake_crontab: FakeCrontab, sendmail, mocker
) -> None:
    mocker.patch("agx_cli.ui.emit")
    fake_crontab.body = "0 0 * * * /home/user/other-job\n"
    doctor_cron.install(mail_to=["a@b.c"], binary="/x/agx", config_path=saved_config)
    doctor_cron.install(every_minutes=5, binary="/x/agx", config_path=saved_config)
    assert fake_crontab.body.count(doctor_cron.CRON_MARKER) == 1
    assert "other-job" in fake_crontab.body
    assert "*/5 * * * *" in fake_crontab.body
    # Second install without --mail reused the configured recipients.
    assert cfg_mod.load(saved_config).doctor_cron.mail_to == ["a@b.c"]


def test_install_sets_and_keeps_update_check_hours(
    saved_config: Path, fake_crontab: FakeCrontab, sendmail, mocker
) -> None:
    mocker.patch("agx_cli.ui.emit")
    assert cfg_mod.load(saved_config).doctor_cron.update_check_hours == 24
    doctor_cron.install(
        mail_to=["a@b.c"], update_check_hours=0, binary="/x/agx", config_path=saved_config
    )
    assert cfg_mod.load(saved_config).doctor_cron.update_check_hours == 0
    # A reinstall without the option keeps the configured value.
    doctor_cron.install(every_minutes=5, binary="/x/agx", config_path=saved_config)
    assert cfg_mod.load(saved_config).doctor_cron.update_check_hours == 0
    with pytest.raises(ValueError, match="update_check_hours"):
        doctor_cron.install(update_check_hours=169, binary="/x/agx", config_path=saved_config)


def test_install_requires_recipient_and_sendmail(
    saved_config: Path, fake_crontab: FakeCrontab, mocker
) -> None:
    with pytest.raises(UserError, match="--mail"):
        doctor_cron.install(binary="/x/agx", config_path=saved_config)
    mocker.patch("agx_cli.doctor_cron._sendmail_path", return_value=None)
    with pytest.raises(UserError, match="sendmail"):
        doctor_cron.install(mail_to=["a@b.c"], binary="/x/agx", config_path=saved_config)
    assert fake_crontab.body == ""


def test_install_rejects_bad_address(
    saved_config: Path, fake_crontab: FakeCrontab, sendmail
) -> None:
    with pytest.raises(ValueError, match="mail address"):
        doctor_cron.install(mail_to=["not-an-address"], binary="/x", config_path=saved_config)


def test_uninstall_and_status(
    saved_config: Path, fake_crontab: FakeCrontab, sendmail, mocker
) -> None:
    mocker.patch("agx_cli.ui.emit")
    doctor_cron.install(mail_to=["a@b.c"], binary="/x/agx", config_path=saved_config)
    assert doctor_cron.status(config_path=saved_config)["installed"] is True
    doctor_cron.uninstall(config_path=saved_config)
    assert doctor_cron.CRON_MARKER not in fake_crontab.body
    info = doctor_cron.status(config_path=saved_config)
    assert info["installed"] is False
    assert cfg_mod.load(saved_config).doctor_cron.enabled is False


# ---------- run ----------


def test_run_mails_only_on_state_change(
    cfg: AgentsConfig, saved_config: Path, sendmail, mocker
) -> None:
    mocker.patch("agx_cli.ui.emit")
    cfg.doctor_cron.mail_to = ["ops@example.org"]
    cfg_mod.save(cfg, saved_config)
    doctor = mocker.patch("agx_cli.ops.doctor")

    # 1. Green → no state before, nothing failing → no mail.
    doctor.return_value = _report(vm_reachable="ok")
    r = doctor_cron.run(config_path=saved_config)
    assert r == {
        "status": "ok",
        "failing": [],
        "warning": [],
        "mailed_warnings": [],
        "changed": False,
        "notified": False,
        "update_notified": [],
    }
    sendmail.assert_not_called()
    assert doctor.call_args.kwargs["raise_on_fail"] is False

    # 2. A check goes red → one mail listing it, with the detail.
    doctor.return_value = _report(vm_reachable="ok", **{"coder.credential_pool": "fail"})
    r = doctor_cron.run(config_path=saved_config)
    assert r["status"] == "fail" and r["notified"] is True
    sendmail.assert_called_once()
    argv = sendmail.call_args.args[0]
    assert argv[:2] == ["/usr/sbin/sendmail", "-t"]
    msg = _sent(sendmail)
    assert msg["To"] == "ops@example.org"
    assert msg["Subject"] == "[agents] doctor: 1 check(s) failing (coder.credential_pool)"
    body = msg.get_content()
    assert "FAILING (1)\n===========\n\ncoder.credential_pool\n" in body
    assert "\n    detail of coder.credential_pool\n" in body

    # 3. Still red, same set → no second mail.
    r = doctor_cron.run(config_path=saved_config)
    assert r["notified"] is False and r["changed"] is False
    assert sendmail.call_count == 1

    # 4. Warnings alone never trigger a mail.
    doctor.return_value = _report(
        vm_reachable="ok", **{"coder.credential_pool": "fail", "vm_disk": "warn"}
    )
    r = doctor_cron.run(config_path=saved_config)
    assert r["warning"] == ["vm_disk"] and r["notified"] is False

    # 5. Recovery → one "recovered" mail naming what cleared.
    doctor.return_value = _report(vm_reachable="ok", vm_disk="warn")
    r = doctor_cron.run(config_path=saved_config)
    assert r["status"] == "ok" and r["notified"] is True
    msg = _sent(sendmail)
    assert msg["Subject"] == "[agents] doctor: recovered - all checks green"
    body = msg.get_content()
    assert "RECOVERED since last notice (1)" in body
    assert "\ncoder.credential_pool\n" in body
    assert "\nvm_disk\n    detail of vm_disk\n" in body  # warning listed for context

    state = json.loads((cfg.paths.host_data_dir / ".doctor-cron" / "state.json").read_text())
    assert state["failing"] == []
    assert state["notified_at"] is not None


def test_run_mails_plugin_warnings_and_takes_them_back_only_when_sure(
    cfg: AgentsConfig, saved_config: Path, sendmail, mocker
) -> None:
    from agx_cli.ops import PLUGIN_LOADS_CLEAN

    mocker.patch("agx_cli.ui.emit")
    cfg.doctor_cron.mail_to = ["ops@example.org"]
    cfg_mod.save(cfg, saved_config)
    compose = cfg.paths.host_data_dir / "docker-compose.yml"
    compose.write_text("services:\n  hermes-coder: {image: x}\n", encoding="utf-8")
    doctor = mocker.patch("agx_cli.ops.doctor")

    def poll(*rows: tuple[str, str, str]) -> dict[str, Any]:
        report = DoctorReport()
        for row in rows:
            report.add(*row)
        doctor.return_value = report
        return doctor_cron.run(config_path=saved_config)

    name = "coder.plugin_loads"
    disk = ("vm_disk", "warn", "12% free")

    # A failed probe says nothing about the plugins.
    assert poll((name, "warn", "probe failed: rc=255"))["notified"] is False

    # A plugin that didn't load is mailed although nothing fails.
    r = poll((name, "warn", "default profile: notes: boom"), disk)
    assert (r["status"], r["mailed_warnings"], r["notified"]) == ("ok", [name], True)
    msg = _sent(sendmail)
    assert msg["Subject"] == "[agents] doctor: 1 warning(s) (coder.plugin_loads)"
    body = msg.get_content()
    assert (
        "WARNING (1)\n===========\n\ncoder.plugin_loads\n    default profile: notes: boom" in body
    )
    assert "Other warnings (1, never mailed on their own)" in body
    assert "All checks green" not in body

    # Same again, or a check that can't tell: no mail, and still on record.
    for rows in (
        [(name, "warn", "default profile: notes: boom")],
        [(name, "ok", "skipped (no gateway running)")],
        [(name, "ok", "unknown for default profile: ...")],
        [(name, "warn", "probe failed: rc=255")],
        [],
    ):
        r = poll(*rows)
        assert (r["mailed_warnings"], r["notified"]) == ([name], False)
    assert sendmail.call_count == 1

    # A failure elsewhere leads the subject; the warning stays in the body.
    poll(("vm_reachable", "fail", "down"))
    msg = _sent(sendmail)
    assert msg["Subject"] == "[agents] doctor: 1 check(s) failing (vm_reachable)"
    assert "could not be checked this time" in msg.get_content()
    assert "RECOVERED" not in msg.get_content()

    # Seen loading: recovered.
    r = poll((name, "ok", PLUGIN_LOADS_CLEAN))
    assert (r["mailed_warnings"], r["notified"]) == ([], True)
    msg = _sent(sendmail)
    assert msg["Subject"] == "[agents] doctor: recovered - all checks green"
    assert "RECOVERED since last notice (2)" in msg.get_content()

    # An agent removed while its warning is open doesn't keep it forever.
    poll((name, "warn", "default profile: notes: boom"))
    compose.write_text("services: {}\n", encoding="utf-8")
    assert poll()["mailed_warnings"] == []


def test_run_mails_certificate_warnings(
    cfg: AgentsConfig, saved_config: Path, sendmail, mocker
) -> None:
    mocker.patch("agx_cli.ui.emit")
    cfg.doctor_cron.mail_to = ["ops@example.org"]
    cfg_mod.save(cfg, saved_config)
    web_state = mocker.patch("agx_cli.web_cmd.read_state", return_value={"installed": True})
    doctor = mocker.patch("agx_cli.ops.doctor")

    def poll(status: str | None) -> tuple[list[str], bool]:
        doctor.return_value = _report(**({"web_cert": status} if status else {}))
        r = doctor_cron.run(config_path=saved_config)
        return r["mailed_warnings"], r["notified"]

    assert poll("ok") == ([], False)
    assert poll("warn") == (["web_cert"], True)
    assert _sent(sendmail)["Subject"] == "[agents] doctor: 1 warning(s) (web_cert)"
    assert poll("warn") == (["web_cert"], False)
    assert poll(None) == (["web_cert"], False)  # not checked: the VM was down
    web_state.side_effect = OSError("unreadable")
    assert poll(None) == (["web_cert"], False)
    web_state.side_effect = None
    assert poll("ok") == ([], True)
    assert "recovered" in _sent(sendmail)["Subject"]

    # `agx web down` / `destroy`: nothing left to renew.
    poll("warn")
    web_state.return_value = {"installed": True, "stopped": True}
    assert poll(None)[0] == []


def test_run_without_recipients_records_state_but_never_mails(
    saved_config: Path, sendmail, mocker
) -> None:
    mocker.patch("agx_cli.ui.emit")
    mocker.patch("agx_cli.ops.doctor", return_value=_report(x="fail"))
    r = doctor_cron.run(config_path=saved_config)
    assert r["changed"] is True and r["notified"] is False
    sendmail.assert_not_called()


def test_run_surfaces_sendmail_failure(cfg: AgentsConfig, saved_config: Path, mocker) -> None:
    mocker.patch("agx_cli.ui.emit")
    cfg.doctor_cron.mail_to = ["a@b.c"]
    cfg_mod.save(cfg, saved_config)
    mocker.patch("agx_cli.ops.doctor", return_value=_report(x="fail"))
    mocker.patch("agx_cli.doctor_cron._sendmail_path", return_value="/usr/sbin/sendmail")
    mocker.patch(
        "agx_cli.doctor_cron.subprocess.run",
        return_value=mocker.MagicMock(returncode=75, stderr=b"deferred"),
    )
    with pytest.raises(RuntimeFailure, match="sendmail failed"):
        doctor_cron.run(config_path=saved_config)


def test_mail_wraps_multiline_detail_and_declares_mime(
    cfg: AgentsConfig, saved_config: Path, sendmail, mocker
) -> None:
    """Multi-line details (hermes_doctor's ``- item`` list) keep one item
    per line, wrapped with a hanging indent; no body line exceeds the
    mail width; the message carries proper MIME headers."""
    mocker.patch("agx_cli.ui.emit")
    cfg.doctor_cron.mail_to = ["ops@example.org"]
    cfg_mod.save(cfg, saved_config)
    report = DoctorReport()
    report.add("disk_space", "fail", "3.5% free on /home/user/agents")
    report.add(
        "coder.hermes_doctor",
        "warn",
        "`hermes doctor` reported 2 issue(s):\n"
        "- Run 'hermes setup' to configure missing API keys for full tool access\n"
        "- " + "web workspace has 5 npm vulnerabilities; wait for an upstream fix " * 3,
    )
    mocker.patch("agx_cli.ops.doctor", return_value=report)
    doctor_cron.run(config_path=saved_config)

    msg = _sent(sendmail)
    assert msg["MIME-Version"] == "1.0"
    assert msg.get_content_type() == "text/plain"
    assert msg.get_content_charset() == "utf-8"
    assert msg["Date"]
    body = msg.get_content()
    assert "Other warnings (1, never mailed on their own)" in body
    assert "\n    - Run 'hermes setup' to configure missing API keys for full tool access\n" in body
    section = body.split("never mailed on their own)", 1)[1].splitlines()
    # The long item wraps; its continuation lines hang under the item text.
    assert any(line.startswith("      ") and line[6] != " " for line in section)
    assert max(len(line) for line in section) <= doctor_cron.MAIL_WIDTH


# ---------- upstream-release notifications ----------


def _update(agent: str = "coder", latest: str = "v1.3.0") -> Any:
    from agx_cli.update_notify import Update

    return Update(agent_type="hermes", current="v1.2.0", latest=latest, agents=[agent])


def test_run_mails_each_release_once_and_respects_interval(
    cfg: AgentsConfig, saved_config: Path, sendmail, mocker
) -> None:
    mocker.patch("agx_cli.ui.emit")
    cfg.doctor_cron.mail_to = ["ops@example.org"]
    cfg_mod.save(cfg, saved_config)
    mocker.patch("agx_cli.ops.doctor", return_value=_report(vm_reachable="ok"))
    check = mocker.patch("agx_cli.update_notify.check", return_value=([_update()], True))
    clock = mocker.patch("agx_cli.doctor_cron.datetime")
    clock.timedelta = datetime.timedelta
    clock.datetime.fromisoformat = datetime.datetime.fromisoformat
    clock.UTC = datetime.UTC
    t0 = datetime.datetime(2026, 11, 6, 8, 0, tzinfo=datetime.UTC)

    # 1. First run: checks, mails, records the notified tag.
    clock.datetime.now.return_value = t0
    r = doctor_cron.run(config_path=saved_config)
    assert r["update_notified"] == ["coder"] and r["notified"] is False
    msg = _sent(sendmail)
    assert msg["Subject"] == "[agents] update available: coder v1.2.0 -> v1.3.0"
    assert "agx upgrade coder" in msg.get_content()
    state = json.loads((cfg.paths.host_data_dir / ".doctor-cron" / "state.json").read_text())
    assert state["updates_notified"] == {"coder": "v1.3.0"}
    assert state["updates_checked_at"] == t0.isoformat()

    # 2. Within the interval: no upstream check at all.
    clock.datetime.now.return_value = t0 + datetime.timedelta(hours=23)
    doctor_cron.run(config_path=saved_config)
    assert check.call_count == 1

    # 3. Interval elapsed: checks again, passing what was already mailed.
    clock.datetime.now.return_value = t0 + datetime.timedelta(hours=24)
    check.return_value = ([], True)
    r = doctor_cron.run(config_path=saved_config)
    assert check.call_count == 2
    assert check.call_args.args[1] == {"coder": "v1.3.0"}
    assert r["update_notified"] == [] and sendmail.call_count == 1


def test_run_retries_unreached_update_check_next_poll(
    cfg: AgentsConfig, saved_config: Path, sendmail, mocker
) -> None:
    mocker.patch("agx_cli.ui.emit")
    cfg.doctor_cron.mail_to = ["ops@example.org"]
    cfg_mod.save(cfg, saved_config)
    mocker.patch("agx_cli.ops.doctor", return_value=_report(vm_reachable="ok"))
    check = mocker.patch("agx_cli.update_notify.check", return_value=([], False))
    doctor_cron.run(config_path=saved_config)
    state = json.loads((cfg.paths.host_data_dir / ".doctor-cron" / "state.json").read_text())
    assert state["updates_checked_at"] is None
    doctor_cron.run(config_path=saved_config)
    assert check.call_count == 2
    sendmail.assert_not_called()


@pytest.mark.parametrize(("hours", "recipients"), [(0, ["ops@example.org"]), (24, [])])
def test_run_skips_update_check_when_off_or_no_recipients(
    cfg: AgentsConfig, saved_config: Path, sendmail, mocker, hours: int, recipients: list[str]
) -> None:
    mocker.patch("agx_cli.ui.emit")
    cfg.doctor_cron.mail_to = recipients
    cfg.doctor_cron.update_check_hours = hours
    cfg_mod.save(cfg, saved_config)
    mocker.patch("agx_cli.ops.doctor", return_value=_report(vm_reachable="ok"))
    check = mocker.patch("agx_cli.update_notify.check")
    doctor_cron.run(config_path=saved_config)
    check.assert_not_called()


def test_run_keeps_update_state_across_doctor_mails(
    cfg: AgentsConfig, saved_config: Path, sendmail, mocker
) -> None:
    """The doctor half rewrites state.json every poll — it must carry the
    update keys over, or every poll would re-mail the same release."""
    mocker.patch("agx_cli.ui.emit")
    cfg.doctor_cron.mail_to = ["ops@example.org"]
    cfg.doctor_cron.update_check_hours = 1
    cfg_mod.save(cfg, saved_config)
    doctor = mocker.patch("agx_cli.ops.doctor", return_value=_report(vm_reachable="ok"))
    mocker.patch("agx_cli.update_notify.check", return_value=([_update()], True))
    doctor_cron.run(config_path=saved_config)
    doctor.return_value = _report(vm_reachable="fail")
    doctor_cron.run(config_path=saved_config)  # doctor mail; update check not due
    state = json.loads((cfg.paths.host_data_dir / ".doctor-cron" / "state.json").read_text())
    assert state["updates_notified"] == {"coder": "v1.3.0"}
    assert state["failing"] == ["vm_reachable"]
