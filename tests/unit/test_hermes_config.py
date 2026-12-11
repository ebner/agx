"""hermes_config.py: round-trip preservation, dashboard refusal, volume ops."""

from __future__ import annotations

from pathlib import Path

import pytest

from agx_cli import hermes_config
from agx_cli.config import AgentsConfig, PathsConfig
from agx_cli.errors import UserError


@pytest.fixture
def cfg(tmp_path: Path) -> AgentsConfig:
    from agx_cli.config import VmRuntimeConfig

    return AgentsConfig(
        paths=PathsConfig(host_data_dir=str(tmp_path / "data")),
        vm_runtime=VmRuntimeConfig(
            docker_socket_path="/run/user/1000/docker.sock",
            ubuntu_uid=1000,
            ubuntu_gid=1000,
        ),
    )


@pytest.fixture
def cfg_with_dir(cfg: AgentsConfig) -> AgentsConfig:
    cfg.paths.host_data_dir.mkdir(parents=True, exist_ok=True)
    return cfg


@pytest.fixture
def vm_fs_mocks(cfg: AgentsConfig, mocker) -> dict:
    from tests.conftest import install_vm_fs_simulation

    return install_vm_fs_simulation(mocker, cfg)


# ---------- load / dump round-trip ----------


def test_load_missing_returns_empty_doc(tmp_path: Path) -> None:
    doc = hermes_config.load(tmp_path / "nothing.yaml")
    # Empty mapping — nothing crashes on .get
    assert doc.get("model") is None


def test_round_trip_preserves_comments_and_key_order(tmp_path: Path) -> None:
    p = tmp_path / "config.yaml"
    p.write_text(
        "# top-level\n"
        "model:\n"
        "  provider: openai-codex  # picked at setup\n"
        "terminal:\n"
        "  backend: docker\n"
        "  docker_image: sandbox/base:v1\n",
        encoding="utf-8",
    )
    doc = hermes_config.load(p)
    dumped = hermes_config.dump(doc)
    assert "top-level" in dumped
    assert "picked at setup" in dumped
    # Order preserved: model before terminal
    assert dumped.index("model:") < dumped.index("terminal:")


# ---------- atomic write ----------


def test_write_atomically_creates_path_and_file(
    cfg_with_dir: AgentsConfig, vm_fs_mocks: dict
) -> None:
    doc = hermes_config.load(hermes_config.config_path(cfg_with_dir, "coder"))
    hermes_config.set_terminal_docker_image(doc, "sandbox/base:v1")
    hermes_config.write_atomically(cfg_with_dir, "coder", doc)
    p = hermes_config.config_path(cfg_with_dir, "coder")
    assert p.exists()
    assert "sandbox/base:v1" in p.read_text(encoding="utf-8")


def test_write_atomically_leaves_no_temp_files(
    cfg_with_dir: AgentsConfig, vm_fs_mocks: dict
) -> None:
    doc = hermes_config.load(hermes_config.config_path(cfg_with_dir, "coder"))
    hermes_config.set_terminal_docker_image(doc, "sandbox/base:v1")
    hermes_config.write_atomically(cfg_with_dir, "coder", doc)
    parent = hermes_config.config_path(cfg_with_dir, "coder").parent
    assert not any(parent.glob("config.yaml.*.new"))


def test_write_atomically_refuses_when_agent_edited_config_meanwhile(
    cfg_with_dir: AgentsConfig, vm_fs_mocks: dict
) -> None:
    """The agent edits its own config.yaml (migrations, `hermes config
    set` from a tool call). A toolkit read-modify-write racing such an
    edit must refuse rather than silently revert it."""
    p = hermes_config.config_path(cfg_with_dir, "coder")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("model: a\n", encoding="utf-8")
    doc = hermes_config.read_doc(cfg_with_dir, "coder")
    doc["toolkit_key"] = "x"
    p.write_text("model: chosen-by-agent\n", encoding="utf-8")  # the agent's edit

    with pytest.raises(UserError, match="changed while the toolkit was editing it"):
        hermes_config.write_atomically(cfg_with_dir, "coder", doc)
    assert p.read_text(encoding="utf-8") == "model: chosen-by-agent\n"
    assert not any(p.parent.glob("config.yaml.*.new"))


def test_write_atomically_allows_repeated_writes_of_one_read(
    cfg_with_dir: AgentsConfig, vm_fs_mocks: dict
) -> None:
    p = hermes_config.config_path(cfg_with_dir, "coder")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("model: a\n", encoding="utf-8")
    doc = hermes_config.read_doc(cfg_with_dir, "coder")
    doc["k1"] = 1
    hermes_config.write_atomically(cfg_with_dir, "coder", doc)
    doc["k2"] = 2
    hermes_config.write_atomically(cfg_with_dir, "coder", doc)  # compares against OUR write
    assert "k2: 2" in p.read_text(encoding="utf-8")


# ---------- terminal.docker_image helpers ----------


def test_set_terminal_docker_image_initializes_terminal_block() -> None:
    doc = hermes_config._yaml().load("{}\n")
    hermes_config.set_terminal_docker_image(doc, "sandbox/base:v1")
    assert doc["terminal"]["docker_image"] == "sandbox/base:v1"
    assert doc["terminal"]["backend"] == "docker"


def test_set_terminal_docker_image_preserves_existing_backend() -> None:
    doc = hermes_config._yaml().load("terminal:\n  backend: docker\n  docker_image: old:tag\n")
    hermes_config.set_terminal_docker_image(doc, "new:tag")
    assert doc["terminal"]["docker_image"] == "new:tag"
    assert doc["terminal"]["backend"] == "docker"


def test_get_terminal_docker_image_returns_none_when_missing() -> None:
    doc = hermes_config._yaml().load("{}\n")
    assert hermes_config.get_terminal_docker_image(doc) is None


# ---------- terminal.docker_volumes append/remove ----------


def test_add_docker_volume_creates_list() -> None:
    doc = hermes_config._yaml().load("{}\n")
    hermes_config.add_docker_volume(doc, "/host/path:/container/path:ro")
    assert doc["terminal"]["docker_volumes"] == ["/host/path:/container/path:ro"]


def test_add_docker_volume_is_idempotent() -> None:
    doc = hermes_config._yaml().load("{}\n")
    hermes_config.add_docker_volume(doc, "/a:/b:ro")
    hermes_config.add_docker_volume(doc, "/a:/b:ro")
    assert doc["terminal"]["docker_volumes"] == ["/a:/b:ro"]


def test_remove_docker_volume_removes_entry() -> None:
    doc = hermes_config._yaml().load(
        "terminal:\n  docker_volumes:\n    - /a:/b:ro\n    - /c:/d:ro\n"
    )
    hermes_config.remove_docker_volume(doc, "/a:/b:ro")
    assert list(doc["terminal"]["docker_volumes"]) == ["/c:/d:ro"]


def test_remove_docker_volume_no_op_when_missing() -> None:
    doc = hermes_config._yaml().load("terminal:\n  docker_volumes: []\n")
    hermes_config.remove_docker_volume(doc, "/never:/added:ro")
    assert list(doc["terminal"]["docker_volumes"]) == []


# ---------- config_path helper ----------


def test_config_path_layout(cfg: AgentsConfig) -> None:
    p = hermes_config.config_path(cfg, "coder")
    assert p == cfg.paths.host_data_dir / "coder" / ".data" / "config.yaml"


# ---------- validation of the staged file (Hermes' validate_config_structure) ----------


_FAKE_HERMES_CONFIG = """
from dataclasses import dataclass


@dataclass
class ConfigIssue:
    severity: str
    message: str
    hint: str


def validate_config_structure(config):
    issues = []
    if "fallback_model" in (config.get("custom_providers") or {}):
        issues.append(ConfigIssue("error", "fallback_model inside custom_providers", "move it up"))
    if config.get("timezone") == "Mars/Olympus":
        issues.append(ConfigIssue("error", "unknown timezone", ""))
    if config.get("voice"):
        issues.append(ConfigIssue("warning", "voice looks odd", ""))
    return issues
"""


def _run_probe(tmp_path: Path, staged: str, current: str | None) -> dict:
    """Run the real in-container probe with a stand-in ``hermes_cli``."""
    import json
    import subprocess
    import sys

    pkg = tmp_path / "fake" / "hermes_cli"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "config.py").write_text(_FAKE_HERMES_CONFIG, encoding="utf-8")
    stage = tmp_path / "config.yaml.123.abc.new"
    stage.write_text(staged, encoding="utf-8")
    cur = tmp_path / "config.yaml"
    if current is not None:
        cur.write_text(current, encoding="utf-8")
    out = subprocess.run(
        [sys.executable, "-c", hermes_config._VALIDATE_PROBE, str(stage), str(cur)],
        capture_output=True,
        text=True,
        check=True,
        env={"PYTHONPATH": str(tmp_path / "fake")},
    ).stdout
    result: dict = json.loads(out)
    return result


def test_validate_probe_reports_only_new_errors(tmp_path: Path) -> None:
    current = "timezone: Mars/Olympus\nmodel: x\n"  # an error the user already has
    staged = (
        "timezone: Mars/Olympus\nmodel: x\nvoice: odd\ncustom_providers:\n  fallback_model: y\n"
    )
    assert _run_probe(tmp_path, staged, current) == {
        "new_errors": ["fallback_model inside custom_providers (move it up)"]
    }


def test_validate_probe_clean_and_unparseable(tmp_path: Path) -> None:
    assert _run_probe(tmp_path / "a", "model: x\n", None) == {"new_errors": []}
    result = _run_probe(tmp_path / "b", "model: [unclosed\n", "model: x\n")
    assert len(result["new_errors"]) == 1
    assert result["new_errors"][0].startswith("unparseable YAML")


def test_validate_probe_without_the_function_is_skipped(tmp_path: Path) -> None:
    import json
    import subprocess
    import sys

    out = subprocess.run(
        [sys.executable, "-c", hermes_config._VALIDATE_PROBE, "x", "y"],
        capture_output=True,
        text=True,
        check=True,
        env={"PYTHONPATH": str(tmp_path)},
    ).stdout
    assert json.loads(out) == {"unavailable": "ModuleNotFoundError"}


def _ok_mp(stdout: str = "", rc: int = 0, stderr: str = ""):  # type: ignore[no-untyped-def]
    from agx_cli.mp import MpResult

    return MpResult(stdout=stdout, stderr=stderr, returncode=rc)


def test_validate_in_container_refuses_new_errors(cfg: AgentsConfig, mocker) -> None:
    spy = mocker.patch(
        "agx_cli.mp.exec_in_vm",
        return_value=_ok_mp('{"new_errors": ["unknown timezone"]}\n'),
    )
    with pytest.raises(UserError, match="Hermes reports unknown timezone"):
        hermes_config._validate_in_container(cfg, "coder", "/x/config.yaml.1.a.new", "work")
    argv = spy.call_args.args
    assert "python3" in argv
    assert argv[-2:] == (
        "/opt/data/profiles/work/config.yaml.1.a.new",
        "/opt/data/profiles/work/config.yaml",
    )


@pytest.mark.parametrize(
    "result",
    [
        _ok_mp('{"new_errors": []}\n'),
        _ok_mp('{"unavailable": "ImportError"}\n'),
        _ok_mp("", rc=1, stderr='service "hermes-coder" is not running'),
    ],
)
def test_validate_in_container_passes(cfg: AgentsConfig, mocker, result) -> None:  # type: ignore[no-untyped-def]
    mocker.patch("agx_cli.mp.exec_in_vm", return_value=result)
    hermes_config._validate_in_container(cfg, "coder", "/x/config.yaml.1.a.new")


def test_validate_in_container_warns_and_writes_on_a_probe_failure(
    cfg: AgentsConfig, mocker
) -> None:
    mocker.patch(
        "agx_cli.mp.exec_in_vm",
        return_value=_ok_mp("", rc=127, stderr="sh: python3: not found"),
    )
    warn = mocker.patch("agx_cli.ui.warn")
    hermes_config._validate_in_container(cfg, "coder", "/x/config.yaml.1.a.new")
    assert "writing it unvalidated" in warn.call_args.args[0]


def test_validate_probe_tolerates_a_changed_validator(tmp_path: Path) -> None:
    import json
    import subprocess
    import sys

    pkg = tmp_path / "hermes_cli"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "config.py").write_text(
        "def validate_config_structure(config, strict):\n    return []\n", encoding="utf-8"
    )
    (tmp_path / "s.yaml").write_text("model: x\n", encoding="utf-8")
    out = subprocess.run(
        [sys.executable, "-c", hermes_config._VALIDATE_PROBE, str(tmp_path / "s.yaml"), "nope"],
        capture_output=True,
        text=True,
        check=True,
        env={"PYTHONPATH": str(tmp_path)},
    ).stdout
    assert json.loads(out) == {"unavailable": "TypeError"}


# ---------- web.keyless_fallback ----------


def test_turn_off_keyless_web_sets_false_only_when_unset() -> None:
    y = hermes_config._yaml()
    doc = y.load("model: x\n")
    assert hermes_config.turn_off_keyless_web(doc) is True
    assert doc["web"]["keyless_fallback"] is False

    doc = y.load("web:\n  backend: firecrawl  # mine\n")
    assert hermes_config.turn_off_keyless_web(doc) is True
    assert doc["web"]["backend"] == "firecrawl"
    assert "# mine" in hermes_config.dump(doc)

    for chosen in ("true", "false"):
        doc = y.load(f"web:\n  keyless_fallback: {chosen}\n")
        assert hermes_config.turn_off_keyless_web(doc) is False


def test_apply_web_defaults_covers_every_profile(cfg: AgentsConfig, mocker) -> None:
    mocker.patch.object(hermes_config, "profile_names", return_value=["work", "kids"])
    docs = {
        None: "model: x\n",
        "work": "web:\n  keyless_fallback: true\n",  # the user's choice
        "kids": "model: y\n",
    }
    mocker.patch.object(
        hermes_config,
        "read_doc",
        side_effect=lambda _c, _a, profile=None: hermes_config._yaml().load(docs[profile]),
    )
    written: list[tuple[str | None, bool]] = []
    mocker.patch.object(
        hermes_config,
        "write_atomically",
        side_effect=lambda _c, _a, doc, profile=None: written.append(
            (profile, doc["web"]["keyless_fallback"])
        ),
    )
    assert hermes_config.apply_web_defaults(cfg, "coder") == ["default", "kids"]
    assert written == [(None, False), ("kids", False)]


def test_apply_web_defaults_skips_a_home_without_config(cfg: AgentsConfig, mocker) -> None:
    mocker.patch.object(hermes_config, "profile_names", return_value=[])
    mocker.patch.object(
        hermes_config, "read_doc", side_effect=lambda *a, **k: hermes_config._yaml().load("{}\n")
    )
    write = mocker.patch.object(hermes_config, "write_atomically")
    assert hermes_config.apply_web_defaults(cfg, "coder") == []
    write.assert_not_called()


def test_profile_names_lists_valid_names_only(cfg: AgentsConfig, mocker) -> None:
    mocker.patch("agx_cli.mp.exec_in_vm", return_value=_ok_mp("work\nkids\nBad Name\n"))
    assert hermes_config.profile_names(cfg, "coder") == ["work", "kids"]


def test_agx_defaults_never_fail_create_or_reseat(cfg: AgentsConfig, mocker) -> None:
    from agx_cli import agents_cmd
    from agx_cli.errors import HealthCheckFailure

    mocker.patch(
        "agx_cli.ops.wait_for_hermes_gateway", side_effect=HealthCheckFailure("no gateway")
    )
    apply = mocker.patch.object(hermes_config, "apply_web_defaults")
    warn = mocker.patch("agx_cli.ui.warn")
    agents_cmd.apply_hermes_config_defaults(cfg, "coder", "hermes-coder")
    apply.assert_not_called()
    assert "`agx reseat coder` retries" in warn.call_args.args[0]
