"""memory/catalog.py: install a Hermes memory provider from the plugin
catalog (Hermes >= v0.22.0 no longer bundles them)."""

from __future__ import annotations

from typing import Any

import pytest

from agx_cli import ui
from agx_cli.config import AgentsConfig, PathsConfig
from agx_cli.errors import RuntimeFailure, UserError
from agx_cli.memory import catalog
from agx_cli.mp import MpResult


def _res(stdout: str = "", rc: int = 0, stderr: str = "") -> MpResult:
    return MpResult(stdout=stdout, stderr=stderr, returncode=rc)


_CATALOG_HIT = _res(
    "repo: https://github.com/example/hermes-plugin-holographic\n"
    "sha: 0123456789abcdef0123456789abcdef01234567\n"
)


@pytest.fixture
def cfg(tmp_path: Any) -> AgentsConfig:
    return AgentsConfig(paths=PathsConfig(host_data_dir=str(tmp_path)))


@pytest.fixture(autouse=True)
def enabled(mocker: Any) -> Any:
    """Plugin listing says "enabled" unless a test says otherwise."""
    return mocker.patch("agx_cli.memory.catalog.plugin_enabled", return_value=True)


@pytest.fixture
def up(mocker: Any) -> Any:
    return mocker.patch("agx_cli.compose_runner.up", return_value=_res())


def _install_argv(calls: list[Any]) -> list[tuple[str, ...]]:
    return [c.args for c in calls if "install" in c.args]


@pytest.mark.parametrize("found", ["bundled", "installed"])
def test_present_plugin_is_left_alone(cfg: AgentsConfig, up: Any, mocker: Any, found: str) -> None:
    ex = mocker.patch("agx_cli.mp.exec_in_vm", return_value=_res(f"{found}\n"))
    confirm = mocker.patch.object(ui, "confirm")
    assert catalog.ensure_installed(cfg, "coder", "holographic") == found
    assert _install_argv(ex.call_args_list) == []
    confirm.assert_not_called()


def test_missing_plugin_is_installed_after_confirm(cfg: AgentsConfig, up: Any, mocker: Any) -> None:
    ex = mocker.patch(
        "agx_cli.mp.exec_in_vm",
        side_effect=[_res("missing\n"), _CATALOG_HIT, _res("ok"), _res("installed\n")],
    )
    mocker.patch.object(ui, "confirm", return_value=True)
    assert catalog.ensure_installed(cfg, "coder", "holographic") == "installed-now"
    (argv,) = _install_argv(ex.call_args_list)
    # As the runtime user, non-interactive deps consent, enabled.
    assert "--user" in argv and "1000:1000" in argv
    assert argv[-6:] == ("hermes", "plugins", "install", "holographic", "--yes-deps", "--enable")
    up.assert_called_once()


def test_declined_confirm_installs_nothing(cfg: AgentsConfig, up: Any, mocker: Any) -> None:
    ex = mocker.patch("agx_cli.mp.exec_in_vm", return_value=_res("missing\n"))
    mocker.patch.object(ui, "confirm", return_value=False)
    with pytest.raises(UserError, match="not installed"):
        catalog.ensure_installed(cfg, "coder", "mem0")
    assert _install_argv(ex.call_args_list) == []


def test_failed_install_raises_with_output_tail(cfg: AgentsConfig, up: Any, mocker: Any) -> None:
    mocker.patch(
        "agx_cli.mp.exec_in_vm",
        side_effect=[
            _res("missing\n"),
            _CATALOG_HIT,
            _res("", rc=1, stderr="Error: not in catalog"),
            _res("missing\n"),
        ],
    )
    mocker.patch.object(ui, "confirm", return_value=True)
    with pytest.raises(RuntimeFailure, match="not in catalog"):
        catalog.ensure_installed(cfg, "coder", "openviking")


def test_exit_zero_without_plugin_dir_is_a_failure(cfg: AgentsConfig, up: Any, mocker: Any) -> None:
    """`hermes plugins install` exits 0 on some refusals (e.g. a declined
    dependency consent) — trust the plugin dir, not the exit code."""
    mocker.patch(
        "agx_cli.mp.exec_in_vm",
        side_effect=[
            _res("missing\n"),
            _CATALOG_HIT,
            _res("Nothing was installed."),
            _res("missing\n"),
        ],
    )
    mocker.patch.object(ui, "confirm", return_value=True)
    with pytest.raises(RuntimeFailure):
        catalog.ensure_installed(cfg, "coder", "holographic")


def test_unreachable_container_is_not_mistaken_for_missing(
    cfg: AgentsConfig, up: Any, mocker: Any
) -> None:
    mocker.patch("agx_cli.mp.exec_in_vm", return_value=_res("", rc=1, stderr="not running"))
    confirm = mocker.patch.object(ui, "confirm")
    with pytest.raises(RuntimeFailure, match="could not check"):
        catalog.ensure_installed(cfg, "coder", "holographic")
    confirm.assert_not_called()


def test_profile_probes_and_installs_in_the_profile_home(
    cfg: AgentsConfig, up: Any, mocker: Any
) -> None:
    ex = mocker.patch(
        "agx_cli.mp.exec_in_vm",
        side_effect=[_res("missing\n"), _CATALOG_HIT, _res("ok"), _res("installed\n")],
    )
    mocker.patch.object(ui, "confirm", return_value=True)
    catalog.ensure_installed(cfg, "coder", "holographic", profile="work")
    probe = ex.call_args_list[0].args
    assert "/opt/data/profiles/work/plugins/holographic" in probe[-1]
    (argv,) = _install_argv(ex.call_args_list)
    assert "HERMES_HOME=/opt/data/profiles/work" in argv


def test_plugin_name_is_validated(cfg: AgentsConfig) -> None:
    with pytest.raises(UserError):
        catalog.plugin_state(cfg, "coder", "x; rm -rf /")


def test_require_bundled_passes_for_an_image_bundled_provider(
    cfg: AgentsConfig, up: Any, mocker: Any
) -> None:
    mocker.patch("agx_cli.mp.exec_in_vm", return_value=_res("bundled\n"))
    catalog.require_bundled(cfg, "coder", "mem0")


@pytest.mark.parametrize("found", ["missing", "installed"])
def test_require_bundled_refuses_the_catalog_plugin(
    cfg: AgentsConfig, up: Any, mocker: Any, found: str
) -> None:
    """The catalog mem0/openviking read their own settings, not agx's
    config — refuse instead of installing a misconfigured provider."""
    ex = mocker.patch("agx_cli.mp.exec_in_vm", return_value=_res(f"{found}\n"))
    with pytest.raises(UserError, match="hermes memory setup mem0"):
        catalog.require_bundled(cfg, "coder", "mem0")
    assert _install_argv(ex.call_args_list) == []


def test_install_prompt_names_the_pinned_catalog_revision(
    cfg: AgentsConfig, up: Any, mocker: Any
) -> None:
    mocker.patch(
        "agx_cli.mp.exec_in_vm",
        side_effect=[_res("missing\n"), _CATALOG_HIT, _res("ok"), _res("installed\n")],
    )
    confirm = mocker.patch.object(ui, "confirm", return_value=True)
    catalog.ensure_installed(cfg, "coder", "holographic")
    prompt = confirm.call_args.args[0]
    assert "github.com/example/hermes-plugin-holographic @ 0123456789ab" in prompt


def test_unreadable_catalog_entry_still_prompts(cfg: AgentsConfig, up: Any, mocker: Any) -> None:
    mocker.patch(
        "agx_cli.mp.exec_in_vm",
        side_effect=[_res("missing\n"), _res("", rc=2), _res("ok"), _res("installed\n")],
    )
    confirm = mocker.patch.object(ui, "confirm", return_value=True)
    catalog.ensure_installed(cfg, "coder", "holographic")
    assert " @ " not in confirm.call_args.args[0]


def test_installed_but_disabled_plugin_is_enabled(
    cfg: AgentsConfig, up: Any, mocker: Any, enabled: Any
) -> None:
    """A plugin dir alone isn't a loadable provider: one installed with
    --no-enable (or disabled since) gets enabled, then re-checked."""
    enabled.side_effect = [False, True]
    ex = mocker.patch("agx_cli.mp.exec_in_vm", side_effect=[_res("installed\n"), _res("ok")])
    assert catalog.ensure_installed(cfg, "coder", "holographic") == "installed"
    assert ex.call_args_list[1].args[-5:] == (
        "hermes",
        "plugins",
        "enable",
        "holographic",
        "--no-allow-tool-override",
    )


def test_plugin_that_stays_disabled_fails(
    cfg: AgentsConfig, up: Any, mocker: Any, enabled: Any
) -> None:
    enabled.return_value = False
    mocker.patch(
        "agx_cli.mp.exec_in_vm",
        side_effect=[_res("installed\n"), _res("", rc=1, stderr="nope\x1b]52;c;eA==\x07")],
    )
    with pytest.raises(RuntimeFailure, match="could not be enabled") as exc:
        catalog.ensure_installed(cfg, "coder", "holographic")
    assert "\x1b" not in str(exc.value)  # container output is sanitized


def test_plugin_enabled_reads_the_json_listing(cfg: AgentsConfig, mocker: Any) -> None:
    mocker.stopall()  # the autouse stub would shadow the real function
    listing = '[{"name": "holographic", "status": "disabled"}, {"name": "x", "status": "enabled"}]'
    mocker.patch("agx_cli.mp.exec_in_vm", return_value=_res(listing))
    assert catalog.plugin_enabled(cfg, "coder", "holographic") is False
    assert catalog.plugin_enabled(cfg, "coder", "x") is True
    assert catalog.plugin_enabled(cfg, "coder", "absent") is None
    mocker.patch("agx_cli.mp.exec_in_vm", return_value=_res("not json"))
    assert catalog.plugin_enabled(cfg, "coder", "x") is None


def test_catalog_pin_is_sanitized(cfg: AgentsConfig, mocker: Any) -> None:
    mocker.patch(
        "agx_cli.mp.exec_in_vm",
        return_value=_res("repo: https://example.com/r\x1b]0;t\x07\nsha: abc\x1b[2J\n"),
    )
    assert catalog.catalog_pin(cfg, "coder", "holographic") == ("https://example.com/r", "abc")


def test_unlisted_plugin_after_a_successful_enable_only_warns(
    cfg: AgentsConfig, up: Any, mocker: Any, enabled: Any
) -> None:
    enabled.side_effect = [None, None]
    mocker.patch("agx_cli.mp.exec_in_vm", side_effect=[_res("installed\n"), _res("ok")])
    warn = mocker.patch.object(ui, "warn")
    assert catalog.ensure_installed(cfg, "coder", "holographic") == "installed"
    assert "could not confirm" in warn.call_args.args[0]
