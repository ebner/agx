"""agents_cmd.py: create/list/remove/rename with journal-driven idempotency."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from agx_cli import agents_cmd, compose
from agx_cli import config as cfg_mod
from agx_cli.agents_cmd import (
    create,
    list_agents,
    remove,
    rename,
    service_name,
    validate_name,
)
from agx_cli.config import AgentsConfig, DefaultsConfig, HostConfig, PathsConfig, VmRuntimeConfig
from agx_cli.errors import RuntimeFailure, UserError
from agx_cli.journal import Journal
from agx_cli.mp import MpResult


def _ok(stdout: str = "") -> MpResult:
    return MpResult(stdout=stdout, stderr="", returncode=0)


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
def stub_runners(mocker, cfg: AgentsConfig):
    """Stub every multipass / docker-compose interaction with VM-fs simulation.

    Returns the merged mock dict so tests can introspect specific calls
    (e.g. ``stub_runners["exec_in_vm_interactive"].assert_called_once()``).
    """
    from tests.conftest import install_vm_fs_simulation

    mocks = dict(install_vm_fs_simulation(mocker, cfg))
    mocks["compose_up"] = mocker.patch("agx_cli.compose_runner.up", return_value=_ok())
    mocks["compose_down"] = mocker.patch("agx_cli.compose_runner.down", return_value=_ok())
    mocks["compose_stop"] = mocker.patch("agx_cli.compose_runner.stop", return_value=_ok())
    return mocks


# ---------- validate_name ----------


@pytest.mark.parametrize("good", ["coder", "personal", "x", "a1", "my-bot", "my_bot"])
def test_validate_name_accepts(good: str) -> None:
    validate_name(good)


# ---------- _ensure_hermes_image_pulled ----------


def _build_pull_runner(inspect_rc: int, pull_rc: int, pull_stderr: str = ""):
    """Stub for mp.exec_in_vm that fakes a `docker image inspect` then
    `docker pull` sequence. Other docker subcommands return success.
    """
    from agx_cli.mp import MpResult

    def runner(vm_name: str, *cmd: str, check: bool = True):
        if "image" in cmd and "inspect" in cmd:
            return MpResult(stdout="", stderr="", returncode=inspect_rc)
        if "pull" in cmd:
            return MpResult(stdout="", stderr=pull_stderr, returncode=pull_rc)
        return MpResult(stdout="", stderr="", returncode=0)

    return runner


def test_ensure_hermes_image_pulled_skips_if_already_local(cfg: AgentsConfig, mocker) -> None:
    """`docker image inspect` succeeding means the image is already cached;
    no `docker pull` should be issued."""
    from agx_cli.agents_cmd import _ensure_hermes_image_pulled

    calls: list[tuple[str, ...]] = []

    def runner(vm_name: str, *cmd: str, check: bool = True):
        from agx_cli.mp import MpResult

        calls.append(cmd)
        if "image" in cmd and "inspect" in cmd:
            return MpResult(stdout="", stderr="", returncode=0)
        return MpResult(stdout="", stderr="", returncode=0)

    mocker.patch("agx_cli.mp.exec_in_vm", side_effect=runner)
    _ensure_hermes_image_pulled(cfg, "v1.0.0")
    assert not any("pull" in c for c in calls), "pull should be skipped when inspect succeeds"


def test_ensure_hermes_image_pulled_pulls_when_missing(cfg: AgentsConfig, mocker) -> None:
    """Inspect rc=1 (missing) triggers a pull. Success is silent."""
    from agx_cli.agents_cmd import _ensure_hermes_image_pulled

    mocker.patch(
        "agx_cli.mp.exec_in_vm",
        side_effect=_build_pull_runner(inspect_rc=1, pull_rc=0),
    )
    _ensure_hermes_image_pulled(cfg, "v1.0.0")  # no raise


def test_ensure_hermes_image_pulled_raises_on_pull_failure(cfg: AgentsConfig, mocker) -> None:
    """Inspect rc=1, pull rc=1 -> UserError with the stderr."""
    from agx_cli.agents_cmd import _ensure_hermes_image_pulled

    mocker.patch(
        "agx_cli.mp.exec_in_vm",
        side_effect=_build_pull_runner(inspect_rc=1, pull_rc=1, pull_stderr="rate limit"),
    )
    with pytest.raises(UserError, match="could not pull"):
        _ensure_hermes_image_pulled(cfg, "v1.0.0")


@pytest.mark.parametrize(
    "bad",
    ["", "Coder", "coder!", "-leading-dash", "with space", "a" * 51, "../slashy", "coder\n"],
)
def test_validate_name_rejects(bad: str) -> None:
    with pytest.raises(UserError):
        validate_name(bad)


def test_service_name_hermes() -> None:
    assert service_name("coder", "hermes") == "hermes-coder"


def test_service_name_openclaw() -> None:
    assert service_name("personal", "openclaw") == "openclaw-personal"


def test_service_name_unknown_type() -> None:
    with pytest.raises(UserError):
        service_name("x", "bogus")


# ---------- create ----------


def test_create_hermes_writes_compose_and_dirs(
    cfg: AgentsConfig, saved_config: Path, stub_runners
) -> None:
    create(name="coder", agent_type="hermes", config_path=saved_config)
    # Data dir + .data created
    assert (cfg.paths.host_data_dir / "coder").is_dir()
    assert (cfg.paths.host_data_dir / "coder" / ".data").is_dir()
    # Compose has the service with the right shape
    doc = compose.load_compose(cfg.paths.host_data_dir / "docker-compose.yml")
    assert "hermes-coder" in doc["services"]
    svc = doc["services"]["hermes-coder"]
    assert svc["image"] == "nousresearch/hermes-agent:v1.0.0"
    assert not any("/home/hermes/.codex" in v for v in svc["volumes"])


def test_create_openclaw_uses_per_agent_paths(
    cfg: AgentsConfig, saved_config: Path, stub_runners
) -> None:
    create(name="personal", agent_type="openclaw", config_path=saved_config)
    assert (cfg.paths.host_data_dir / "personal" / ".openclaw").is_dir()
    assert (cfg.paths.host_data_dir / "personal" / "workspace").is_dir()
    doc = compose.load_compose(cfg.paths.host_data_dir / "docker-compose.yml")
    svc = doc["services"]["openclaw-personal"]
    assert any("./personal/.openclaw" in v for v in svc["volumes"])


def test_create_refuses_unknown_type(saved_config: Path) -> None:
    with pytest.raises(UserError, match="unknown agent type"):
        create(name="coder", agent_type="bogus", config_path=saved_config)


def test_create_refuses_existing_data_dir_without_reuse(
    cfg: AgentsConfig, saved_config: Path, stub_runners
) -> None:
    (cfg.paths.host_data_dir / "coder" / ".data").mkdir(parents=True)
    with pytest.raises(UserError, match="already exists"):
        create(name="coder", agent_type="hermes", config_path=saved_config)


def test_create_resumes_when_journal_exists_despite_existing_data_dir(
    cfg: AgentsConfig, saved_config: Path, stub_runners
) -> None:
    """A resumable journal means a prior run crashed mid-op. Re-running must
    pick up where it left off — the data-dir-exists guard must not block this
    path, which is the whole point of the journal.
    """
    j = Journal.begin(cfg.paths.host_data_dir, "create", "coder", agents_cmd.CREATE_PHASES)
    (cfg.paths.host_data_dir / "coder" / ".data").mkdir(parents=True)
    j.advance("data_dir_created")

    create(name="coder", agent_type="hermes", config_path=saved_config)

    assert (
        "hermes-coder"
        in compose.load_compose(cfg.paths.host_data_dir / "docker-compose.yml")["services"]
    )
    assert Journal.find_resumable(cfg.paths.host_data_dir, "create", "coder") is None


def test_create_with_reuse_data_attaches_to_existing_dir(
    cfg: AgentsConfig, saved_config: Path, stub_runners
) -> None:
    (cfg.paths.host_data_dir / "coder" / ".data").mkdir(parents=True)
    create(name="coder", agent_type="hermes", reuse_data=True, config_path=saved_config)
    assert (
        "hermes-coder"
        in compose.load_compose(cfg.paths.host_data_dir / "docker-compose.yml")["services"]
    )


def test_create_refuses_when_service_already_in_compose(
    cfg: AgentsConfig, saved_config: Path, stub_runners
) -> None:
    create(name="coder", agent_type="hermes", config_path=saved_config)
    with pytest.raises(UserError, match="already exists"):
        create(name="coder", agent_type="hermes", config_path=saved_config)


def test_create_picks_next_free_port_when_none_given(
    cfg: AgentsConfig, saved_config: Path, stub_runners, mocker
) -> None:
    mocker.patch("agx_cli.compose.used_ports", return_value={8642, 8643})
    create(name="coder", agent_type="hermes", config_path=saved_config)
    doc = compose.load_compose(cfg.paths.host_data_dir / "docker-compose.yml")
    assert doc["services"]["hermes-coder"]["ports"] == ["127.0.0.1:8644:8642"]


def test_create_respects_explicit_port(cfg: AgentsConfig, saved_config: Path, stub_runners) -> None:
    create(name="coder", agent_type="hermes", port=9999, config_path=saved_config)
    doc = compose.load_compose(cfg.paths.host_data_dir / "docker-compose.yml")
    assert doc["services"]["hermes-coder"]["ports"] == ["127.0.0.1:9999:8642"]


def test_create_respects_explicit_image_tag(
    cfg: AgentsConfig, saved_config: Path, stub_runners
) -> None:
    create(name="coder", agent_type="hermes", image_tag="v2.0.0-rc1", config_path=saved_config)
    doc = compose.load_compose(cfg.paths.host_data_dir / "docker-compose.yml")
    assert doc["services"]["hermes-coder"]["image"].endswith(":v2.0.0-rc1")


def test_create_uses_latest_release_and_rebaselines_default(
    cfg: AgentsConfig, saved_config: Path, stub_runners, mocker
) -> None:
    """A plain create starts on the newest upstream release, and on
    success that release becomes the config default."""
    mocker.patch("agx_cli.outdated_cmd.fetch_latest_tag", return_value="v9.9.9")
    create(name="coder", agent_type="hermes", config_path=saved_config)
    doc = compose.load_compose(cfg.paths.host_data_dir / "docker-compose.yml")
    assert doc["services"]["hermes-coder"]["image"].endswith(":v9.9.9")
    assert cfg_mod.load(saved_config).defaults.hermes_image_tag == "v9.9.9"


def test_create_pinned_skips_the_lookup(
    cfg: AgentsConfig, saved_config: Path, stub_runners, mocker
) -> None:
    fetch = mocker.patch("agx_cli.outdated_cmd.fetch_latest_tag", return_value="v9.9.9")
    create(name="coder", agent_type="hermes", pinned=True, config_path=saved_config)
    fetch.assert_not_called()
    doc = compose.load_compose(cfg.paths.host_data_dir / "docker-compose.yml")
    assert doc["services"]["hermes-coder"]["image"].endswith(":v1.0.0")


def test_create_falls_back_when_latest_release_has_no_image(
    cfg: AgentsConfig, saved_config: Path, stub_runners, mocker
) -> None:
    """Hermes v0.21.7 (2026-10-12): GitHub release without a `v0.21.7`
    image. Create must stay on the pinned default, not fail at pull,
    and must not re-baseline the default onto the unpullable tag."""
    mocker.patch("agx_cli.outdated_cmd.fetch_latest_tag", return_value="v9.9.9")
    probe = mocker.patch("agx_cli.outdated_cmd.image_tag_published", return_value=False)
    warn = mocker.patch("agx_cli.ui.warn")
    create(name="coder", agent_type="hermes", config_path=saved_config)
    probe.assert_called_once_with("hermes", "v9.9.9")
    doc = compose.load_compose(cfg.paths.host_data_dir / "docker-compose.yml")
    assert doc["services"]["hermes-coder"]["image"].endswith(":v1.0.0")
    assert any("no published image" in c.args[0] for c in warn.call_args_list)
    assert cfg_mod.load(saved_config).defaults.hermes_image_tag == "v1.0.0"


def test_create_uses_latest_when_image_check_inconclusive(
    cfg: AgentsConfig, saved_config: Path, stub_runners, mocker
) -> None:
    mocker.patch("agx_cli.outdated_cmd.fetch_latest_tag", return_value="v9.9.9")
    mocker.patch("agx_cli.outdated_cmd.image_tag_published", return_value=None)
    create(name="coder", agent_type="hermes", config_path=saved_config)
    doc = compose.load_compose(cfg.paths.host_data_dir / "docker-compose.yml")
    assert doc["services"]["hermes-coder"]["image"].endswith(":v9.9.9")


def test_create_falls_back_to_default_when_github_unreachable(
    cfg: AgentsConfig, saved_config: Path, stub_runners, mocker
) -> None:
    warn = mocker.patch("agx_cli.ui.warn")
    create(name="coder", agent_type="hermes", config_path=saved_config)
    doc = compose.load_compose(cfg.paths.host_data_dir / "docker-compose.yml")
    assert doc["services"]["hermes-coder"]["image"].endswith(":v1.0.0")
    assert any("could not reach GitHub" in c.args[0] for c in warn.call_args_list)
    assert cfg_mod.load(saved_config).defaults.hermes_image_tag == "v1.0.0"


def test_create_openclaw_normalizes_release_style_tag(
    cfg: AgentsConfig, saved_config: Path, stub_runners, mocker
) -> None:
    """`openclaw/openclaw:v2026.10.1` doesn't exist — the image is `2026.10.1`."""
    mocker.patch("agx_cli.compose_runner.run_as_root", return_value=_ok())
    create(name="personal", agent_type="openclaw", image_tag="v2026.10.1", config_path=saved_config)
    doc = compose.load_compose(cfg.paths.host_data_dir / "docker-compose.yml")
    assert doc["services"]["openclaw-personal"]["image"] == "openclaw/openclaw:2026.10.1"


def test_create_openclaw_hands_state_dirs_to_node_before_start(
    cfg: AgentsConfig, saved_config: Path, stub_runners, mocker
) -> None:
    """The image runs as non-root `node`; toolkit-created dirs are
    container-root-owned under rootless Docker, so without the chown the
    agent can't persist anything. It must run before the first `up`."""
    order: list[str] = []
    chown = mocker.patch(
        "agx_cli.compose_runner.run_as_root",
        side_effect=lambda *a, **k: order.append("chown") or _ok(),
    )
    stub_runners["compose_up"].side_effect = lambda *a, **k: order.append("up") or _ok()
    create(name="personal", agent_type="openclaw", config_path=saved_config)

    assert order == ["chown", "up"]
    args = chown.call_args.args
    assert args[1] == "openclaw-personal"
    assert args[2:5] == ("chown", "-R", "1000:1000")
    assert set(args[5:]) == {
        "/home/node/.openclaw",
        "/home/node/.openclaw/workspace",
        "/home/node/.config",
        "/home/node/.local",
    }
    for sub in (".openclaw", "workspace", ".config", ".local"):
        assert (cfg.paths.host_data_dir / "personal" / sub).is_dir()


def test_create_openclaw_fails_loudly_when_chown_fails(
    cfg: AgentsConfig, saved_config: Path, stub_runners, mocker
) -> None:
    mocker.patch(
        "agx_cli.compose_runner.run_as_root",
        return_value=MpResult(stdout="", stderr="chown: denied", returncode=1),
    )
    with pytest.raises(RuntimeFailure, match="chown: denied"):
        create(name="personal", agent_type="openclaw", config_path=saved_config)
    stub_runners["compose_up"].assert_not_called()


def test_create_completes_journal(cfg: AgentsConfig, saved_config: Path, stub_runners) -> None:
    create(name="coder", agent_type="hermes", config_path=saved_config)
    assert Journal.find_resumable(cfg.paths.host_data_dir, "create", "coder") is None


def test_create_resumes_from_partial_journal(
    cfg: AgentsConfig, saved_config: Path, stub_runners, mocker
) -> None:
    """Pre-seed a journal as if a previous run completed two of four phases.
    Re-running should pick up at service_up and skip the already-done phases.
    """
    j = Journal.begin(cfg.paths.host_data_dir, "create", "coder", agents_cmd.CREATE_PHASES)
    # Simulate data dir + compose already done
    (cfg.paths.host_data_dir / "coder" / ".data").mkdir(parents=True)
    doc = compose.load_compose(cfg.paths.host_data_dir / "docker-compose.yml")
    compose.add_service(
        doc,
        "hermes-coder",
        compose.hermes_service_fragment(name="coder", cfg=cfg, port=8642, image_tag="v1.0.0"),
    )
    compose_path = cfg.paths.host_data_dir / "docker-compose.yml"
    compose_path.write_text(compose.dump_compose(doc), encoding="utf-8")
    j.advance("data_dir_created")
    j.advance("compose_updated")

    create_data_spy = mocker.spy(agents_cmd, "_create_data_dirs")
    add_service_spy = mocker.spy(agents_cmd, "_add_service_to_compose")
    up_spy = mocker.patch("agx_cli.compose_runner.up", return_value=_ok())

    create(name="coder", agent_type="hermes", reuse_data=True, config_path=saved_config)

    # Skipped finished phases
    create_data_spy.assert_not_called()
    add_service_spy.assert_not_called()
    # Ran remaining phase
    up_spy.assert_called_once()


def test_create_with_setup_runs_wizard(
    cfg: AgentsConfig, saved_config: Path, stub_runners, mocker
) -> None:
    setup_spy = mocker.spy(agents_cmd, "_run_agent_setup")
    create(name="coder", agent_type="hermes", run_setup=True, config_path=saved_config)
    setup_spy.assert_called_once()


def test_create_with_setup_uses_interactive_runner(
    cfg: AgentsConfig, saved_config: Path, stub_runners
) -> None:
    # The setup wizard needs stdin/stdout/stderr inherited from the parent
    # process. The non-interactive runner captures output and would silently
    # swallow prompts (user sees "setup wizard ran" without ever being
    # asked anything). Assert the interactive helper is the one called.
    create(name="coder", agent_type="hermes", run_setup=True, config_path=saved_config)
    stub_runners["exec_in_vm_interactive"].assert_called_once()


def test_create_with_setup_raises_on_wizard_failure(
    cfg: AgentsConfig, saved_config: Path, stub_runners
) -> None:
    # Non-zero exit from the wizard must surface as a UserError pointing
    # at `agx setup <name>` for retry — not silent success.
    stub_runners["exec_in_vm_interactive"].return_value = 1
    with pytest.raises(UserError, match="agx setup"):
        create(name="coder", agent_type="hermes", run_setup=True, config_path=saved_config)


# ---------- list ----------


def test_list_agents_returns_rows_for_each_service(
    cfg: AgentsConfig, saved_config: Path, stub_runners
) -> None:
    create(name="coder", agent_type="hermes", config_path=saved_config)
    create(name="personal", agent_type="openclaw", config_path=saved_config)
    rows = list_agents(config_path=saved_config)
    names = {r["name"] for r in rows}
    assert names == {"coder", "personal"}
    types = {r["type"] for r in rows}
    assert types == {"hermes", "openclaw"}


def test_list_agents_ignores_non_agent_services(
    cfg: AgentsConfig, saved_config: Path, stub_runners
) -> None:
    doc = compose.load_compose(cfg.paths.host_data_dir / "docker-compose.yml")
    compose.add_service(doc, "random-helper", {"image": "x:y"})
    (cfg.paths.host_data_dir / "docker-compose.yml").write_text(
        compose.dump_compose(doc), encoding="utf-8"
    )
    rows = list_agents(config_path=saved_config)
    assert rows == []


# ---------- remove ----------


def test_remove_stops_and_drops_service(
    cfg: AgentsConfig, saved_config: Path, stub_runners
) -> None:
    create(name="coder", agent_type="hermes", config_path=saved_config)
    remove("coder", yes=True, config_path=saved_config)
    doc = compose.load_compose(cfg.paths.host_data_dir / "docker-compose.yml")
    assert "hermes-coder" not in (doc.get("services") or {})
    assert not (cfg.paths.host_data_dir / "coder").exists()


def test_remove_preserves_data_when_delete_data_false(
    cfg: AgentsConfig, saved_config: Path, stub_runners
) -> None:
    create(name="coder", agent_type="hermes", config_path=saved_config)
    remove("coder", yes=True, delete_data=False, config_path=saved_config)
    assert (cfg.paths.host_data_dir / "coder").exists()


def _seed_memory_state(cfg: AgentsConfig, *names: str) -> Path:
    d = cfg.paths.host_data_dir / ".memory-state"
    d.mkdir(exist_ok=True)
    for n in names:
        (d / f"{n}.json").write_text('{"plugin": "holographic"}', encoding="utf-8")
    return d


def test_remove_clears_the_agents_memory_state_records(
    cfg: AgentsConfig, saved_config: Path, stub_runners
) -> None:
    """Left behind, a later agent of the same name was reported as having
    the old backend enabled. Other agents' records stay."""
    create(name="coder", agent_type="hermes", config_path=saved_config)
    d = _seed_memory_state(cfg, "coder", "coder@work", "coder2")
    remove("coder", yes=True, config_path=saved_config)
    assert sorted(p.name for p in d.iterdir()) == ["coder2.json"]


def test_remove_keeping_data_keeps_memory_state(
    cfg: AgentsConfig, saved_config: Path, stub_runners
) -> None:
    create(name="coder", agent_type="hermes", config_path=saved_config)
    d = _seed_memory_state(cfg, "coder")
    remove("coder", yes=True, delete_data=False, config_path=saved_config)
    assert (d / "coder.json").exists()


def test_remove_unknown_agent_raises(saved_config: Path, stub_runners) -> None:
    with pytest.raises(UserError, match="not found"):
        remove("ghost", yes=True, config_path=saved_config)


def test_remove_aborts_without_confirmation(
    cfg: AgentsConfig, saved_config: Path, stub_runners, mocker
) -> None:
    create(name="coder", agent_type="hermes", config_path=saved_config)
    mocker.patch("agx_cli.ui.confirm", return_value=False)
    with pytest.raises(UserError, match="aborted"):
        remove("coder", config_path=saved_config)


def test_remove_resumes_after_crash_between_compose_update_and_data_delete(
    cfg: AgentsConfig, saved_config: Path, stub_runners, mocker
) -> None:
    """A removal that dies after ``compose_updated`` leaves the agent
    undetectable in compose. Re-running must resume from the journal
    (recovering the type from its meta), not refuse with "not found"."""
    create(name="coder", agent_type="hermes", config_path=saved_config)
    boom = mocker.patch(
        "agx_cli.agents_cmd._delete_data_dir",
        side_effect=RuntimeFailure("disk on fire"),
    )
    with pytest.raises(RuntimeFailure, match="disk on fire"):
        remove("coder", yes=True, config_path=saved_config)
    doc = compose.load_compose(cfg.paths.host_data_dir / "docker-compose.yml")
    assert "hermes-coder" not in (doc.get("services") or {})
    j = Journal.find_resumable(cfg.paths.host_data_dir, "remove", "coder")
    assert j is not None
    assert j.meta["agent_type"] == "hermes"
    mocker.stop(boom)
    remove("coder", yes=True, config_path=saved_config)
    assert not (cfg.paths.host_data_dir / "coder").exists()
    assert Journal.find_resumable(cfg.paths.host_data_dir, "remove", "coder") is None


def test_remove_resume_tolerates_pre_meta_journal(
    cfg: AgentsConfig, saved_config: Path, stub_runners
) -> None:
    """Journals written before remove recorded ``agent_type`` in meta
    must still resume — the fallback type is only cosmetic because a
    missing compose entry proves the container phases completed."""
    create(name="coder", agent_type="hermes", config_path=saved_config)
    j = Journal.begin(cfg.paths.host_data_dir, "remove", "coder", agents_cmd.REMOVE_PHASES)
    for phase in ["mounts_torn_down", "container_stopped", "compose_updated"]:
        j.advance(phase)
    doc = compose.load_compose(cfg.paths.host_data_dir / "docker-compose.yml")
    compose.remove_service(doc, "hermes-coder")
    (cfg.paths.host_data_dir / "docker-compose.yml").write_text(
        compose.dump_compose(doc), encoding="utf-8"
    )
    remove("coder", yes=True, config_path=saved_config)
    assert not (cfg.paths.host_data_dir / "coder").exists()
    assert Journal.find_resumable(cfg.paths.host_data_dir, "remove", "coder") is None


def _wrap_exec_in_vm(stub_runners, handler):
    """Let ``handler(cmd)`` answer selected VM commands (return an
    ``MpResult``) and fall through to the fs simulator on ``None``."""
    mock = stub_runners["exec_in_vm"]
    simulator = mock.side_effect

    def runner(vm_name, *cmd, check=True):
        answer = handler(cmd)
        return answer if answer is not None else simulator(vm_name, *cmd, check=check)

    mock.side_effect = runner
    return mock


def test_remove_deletes_data_dir_as_root_inside_vm(
    cfg: AgentsConfig, saved_config: Path, stub_runners
) -> None:
    """The host user can't traverse the subuid-owned state subtree, so
    the delete runs as root in the VM — never a host-side rmtree, never
    a host sudo prompt."""
    create(name="coder", agent_type="hermes", config_path=saved_config)
    remove("coder", yes=True, config_path=saved_config)
    assert not (cfg.paths.host_data_dir / "coder").exists()
    argvs = [c.args[1:] for c in stub_runners["exec_in_vm"].call_args_list]
    rm = [a for a in argvs if a[:2] == ("sudo", "rm")]
    assert rm == [
        (
            "sudo",
            "rm",
            "-rf",
            "--one-file-system",
            "--preserve-root=all",
            "--",
            f"{cfg.paths.vm_agents_root}/coder",
        )
    ]
    assert ("mountpoint", "-q", str(cfg.paths.vm_agents_root)) in argvs


def test_delete_data_dir_in_vm_mode_also_deletes_as_root(cfg: AgentsConfig, stub_runners) -> None:
    """``--data-dir-in-vm``: the state subtree is subuid-owned on the VM
    disk too — an unprivileged ``rm`` silently left it behind."""
    cfg.paths = cfg.paths.model_copy(update={"data_dir_in_vm": True})
    agents_cmd._delete_data_dir(cfg, "coder")
    argvs = [c.args[1:] for c in stub_runners["exec_in_vm"].call_args_list]
    assert any(a[:3] == ("sudo", "rm", "-rf") and a[-1].endswith("/coder") for a in argvs)
    # No share to verify in this mode.
    assert not any(a[:1] == ("mountpoint",) for a in argvs)


def test_remove_refuses_when_share_is_not_mounted_in_vm(
    cfg: AgentsConfig, saved_config: Path, stub_runners
) -> None:
    """A detached share makes the VM path an empty stub: ``rm -rf``
    would succeed while the real data survives on the host."""
    create(name="coder", agent_type="hermes", config_path=saved_config)
    _wrap_exec_in_vm(
        stub_runners,
        lambda cmd: MpResult("", "", 32) if cmd[:1] == ("mountpoint",) else None,
    )
    with pytest.raises(RuntimeFailure, match="not mounted"):
        remove("coder", yes=True, config_path=saved_config)
    assert (cfg.paths.host_data_dir / "coder").exists()
    assert Journal.find_resumable(cfg.paths.host_data_dir, "remove", "coder") is not None


def test_remove_refuses_when_mounts_are_nested_under_the_data_dir(
    cfg: AgentsConfig, saved_config: Path, stub_runners
) -> None:
    """``--one-file-system`` doesn't stop at same-fs bind mounts, so a
    mount beneath the target must block the root-powered delete."""
    create(name="coder", agent_type="hermes", config_path=saved_config)
    vm_target = f"{cfg.paths.vm_agents_root}/coder"
    listing = f"/\n{cfg.paths.vm_agents_root}\n{vm_target}/.data/shared\n{vm_target}-other\n"
    _wrap_exec_in_vm(stub_runners, lambda cmd: _ok(listing) if cmd[:1] == ("findmnt",) else None)
    with pytest.raises(RuntimeFailure, match=r"coder/\.data/shared") as exc:
        remove("coder", yes=True, config_path=saved_config)
    assert "coder-other" not in str(exc.value)  # sibling prefix is not "beneath"
    assert (cfg.paths.host_data_dir / "coder").exists()
    assert Journal.find_resumable(cfg.paths.host_data_dir, "remove", "coder") is not None


def test_remove_surfaces_vm_rm_failure_and_hints_manual_cleanup(
    cfg: AgentsConfig, saved_config: Path, stub_runners
) -> None:
    create(name="coder", agent_type="hermes", config_path=saved_config)
    _wrap_exec_in_vm(
        stub_runners,
        lambda cmd: (
            MpResult("", "rm: cannot remove: Operation not permitted", 1)
            if cmd[:2] == ("sudo", "rm")
            else None
        ),
    )
    with pytest.raises(RuntimeFailure, match="Operation not permitted") as exc:
        remove("coder", yes=True, config_path=saved_config)
    assert "sudo rm -rf" in str(exc.value)
    assert Journal.find_resumable(cfg.paths.host_data_dir, "remove", "coder") is not None


def test_remove_detects_vm_delete_that_did_not_reach_the_host(
    cfg: AgentsConfig, saved_config: Path, stub_runners
) -> None:
    """rc=0 from the VM is not proof: verify the directory is gone."""
    create(name="coder", agent_type="hermes", config_path=saved_config)
    _wrap_exec_in_vm(stub_runners, lambda cmd: _ok() if cmd[:2] == ("sudo", "rm") else None)
    with pytest.raises(RuntimeFailure, match="still there"):
        remove("coder", yes=True, config_path=saved_config)
    assert Journal.find_resumable(cfg.paths.host_data_dir, "remove", "coder") is not None


def _bare_metal(cfg: AgentsConfig, tmp_path: Path) -> Path:
    cfg.vm = cfg.vm.model_copy(update={"backend": "bare_metal"})
    path = tmp_path / "config.toml"
    cfg_mod.save(cfg, path)
    return path


def _deny_rmtree(mocker, target: Path) -> None:
    real_rmtree = shutil.rmtree

    def denying(path, *args, **kwargs):
        if Path(path) == target:
            raise PermissionError(13, "Permission denied", str(path))
        return real_rmtree(path, *args, **kwargs)

    mocker.patch("agx_cli.agents_cmd.shutil.rmtree", side_effect=denying)


def test_delete_data_dir_bare_metal_uses_rootlesskit_without_sudo(
    cfg: AgentsConfig, tmp_path: Path, mocker
) -> None:
    """bare_metal files are subuid-owned too (rootless Docker on the
    host). rootlesskit's userns root owns that range — no sudo."""
    cfg_mod.load(_bare_metal(cfg, tmp_path))
    target = cfg.paths.host_data_dir / "coder"
    (target / ".data").mkdir(parents=True)
    _deny_rmtree(mocker, target)
    mocker.patch("agx_cli.agents_cmd.shutil.which", return_value="/usr/bin/rootlesskit")

    def fake_run(argv, **kwargs):
        assert argv == [
            "/usr/bin/rootlesskit",
            "rm",
            "-rf",
            "--one-file-system",
            "--",
            str(target),
        ]
        (target / ".data").rmdir()
        target.rmdir()
        return mocker.Mock(returncode=0)

    mocker.patch("agx_cli.agents_cmd.subprocess.run", side_effect=fake_run)
    sudo = mocker.patch("agx_cli.agents_cmd.permissions.run_with_sudo")
    agents_cmd._delete_data_dir(cfg, "coder", yes=True)
    assert not target.exists()
    sudo.assert_not_called()


def test_delete_data_dir_bare_metal_falls_back_to_confirmed_sudo(
    cfg: AgentsConfig, tmp_path: Path, mocker
) -> None:
    _bare_metal(cfg, tmp_path)
    target = cfg.paths.host_data_dir / "coder"
    target.mkdir()
    _deny_rmtree(mocker, target)
    mocker.patch("agx_cli.agents_cmd.shutil.which", return_value=None)
    sudo = mocker.patch(
        "agx_cli.agents_cmd.permissions.run_with_sudo",
        side_effect=UserError("aborted by user"),
    )
    with pytest.raises(RuntimeFailure, match="sudo rm -rf"):
        agents_cmd._delete_data_dir(cfg, "coder", yes=False)
    assert sudo.call_args.args[0] == [["rm", "-rf", "--one-file-system", "--", str(target)]]
    assert sudo.call_args.kwargs == {"yes": False}
    assert target.exists()


def test_delete_data_dir_refuses_reserved_and_malformed_names(cfg: AgentsConfig) -> None:
    (cfg.paths.host_data_dir / "firecrawl").mkdir()
    for bad in ("firecrawl", "models", "backups", "", "coder\n", "../coder"):
        with pytest.raises(UserError):
            agents_cmd._delete_data_dir(cfg, bad)
    assert (cfg.paths.host_data_dir / "firecrawl").exists()


def test_create_refuses_reserved_name(saved_config: Path, stub_runners) -> None:
    with pytest.raises(UserError, match="reserved"):
        create(name="firecrawl", agent_type="hermes", reuse_data=True, config_path=saved_config)


def test_create_refuses_while_a_remove_is_pending(
    cfg: AgentsConfig, saved_config: Path, stub_runners, mocker
) -> None:
    """A stranded remove journal resumes straight at the data delete; a
    re-created agent of the same name must not walk into that."""
    create(name="coder", agent_type="hermes", config_path=saved_config)
    mocker.patch("agx_cli.agents_cmd._delete_data_dir", side_effect=RuntimeFailure("disk on fire"))
    with pytest.raises(RuntimeFailure):
        remove("coder", yes=True, config_path=saved_config)
    with pytest.raises(UserError, match="did not finish"):
        create(name="coder", agent_type="hermes", reuse_data=True, config_path=saved_config)


# ---------- rename ----------


def test_rename_updates_compose_and_dir(
    cfg: AgentsConfig, saved_config: Path, stub_runners
) -> None:
    create(name="coder", agent_type="hermes", config_path=saved_config)
    rename("coder", "writer", yes=True, config_path=saved_config)

    doc = compose.load_compose(cfg.paths.host_data_dir / "docker-compose.yml")
    assert "hermes-writer" in doc["services"]
    assert "hermes-coder" not in doc["services"]
    # Volume paths rewritten
    vols = doc["services"]["hermes-writer"]["volumes"]
    assert any("./writer/.data:/opt/data" in v for v in vols)
    assert not any("./coder/" in v for v in vols)
    # env_file rewritten too — a stale `./coder/.env` would break EVERY
    # compose op for EVERY agent once the old dir is gone.
    assert doc["services"]["hermes-writer"]["env_file"] == ["./writer/.env"]
    # Container name rewritten
    assert doc["services"]["hermes-writer"]["container_name"] == "hermes-writer"
    # Dir renamed
    assert (cfg.paths.host_data_dir / "writer").is_dir()
    assert not (cfg.paths.host_data_dir / "coder").exists()


def test_rename_moves_memory_state_records(
    cfg: AgentsConfig, saved_config: Path, stub_runners
) -> None:
    create(name="coder", agent_type="hermes", config_path=saved_config)
    d = _seed_memory_state(cfg, "coder", "coder@work", "coder2")
    rename("coder", "writer", yes=True, config_path=saved_config)
    assert sorted(p.name for p in d.iterdir()) == ["coder2.json", "writer.json", "writer@work.json"]


def test_rename_rewrites_openclaw_env_file_and_volumes(
    cfg: AgentsConfig, saved_config: Path, stub_runners
) -> None:
    """Both fragments carry `env_file: [./<name>/.env]` — the OpenClaw
    block must round-trip through rename just like the Hermes one."""
    create(name="personal", agent_type="openclaw", config_path=saved_config)
    rename("personal", "friend", yes=True, config_path=saved_config)

    doc = compose.load_compose(cfg.paths.host_data_dir / "docker-compose.yml")
    svc = doc["services"]["openclaw-friend"]
    assert svc["env_file"] == ["./friend/.env"]
    assert any("./friend/.openclaw" in v for v in svc["volumes"])
    assert any("./friend/workspace" in v for v in svc["volumes"])
    flat = str(dict(svc))
    assert "./personal/" not in flat


def test_rename_rewrites_string_form_env_file(
    cfg: AgentsConfig, saved_config: Path, stub_runners
) -> None:
    """Compose accepts `env_file: ./<name>/.env` (bare string) as well as
    the list form — hand-edited blocks use it. Rename must rewrite both."""
    create(name="coder", agent_type="hermes", config_path=saved_config)
    compose_path = cfg.paths.host_data_dir / "docker-compose.yml"
    doc = compose.load_compose(compose_path)
    doc["services"]["hermes-coder"]["env_file"] = "./coder/.env"
    compose_path.write_text(compose.dump_compose(doc), encoding="utf-8")

    rename("coder", "writer", yes=True, config_path=saved_config)

    doc = compose.load_compose(compose_path)
    assert doc["services"]["hermes-writer"]["env_file"] == "./writer/.env"


def test_rename_renames_dir_before_compose_write(
    cfg: AgentsConfig, saved_config: Path, stub_runners, mocker
) -> None:
    """The rewritten block points env_file at ./<new>/.env, and the
    compose write validates via `docker compose config -q` — which
    errors on a missing env file. The dir rename must land first or
    the rewritten block can never validate in production."""
    create(name="coder", agent_type="hermes", config_path=saved_config)
    real_write = compose.write_compose_atomically
    new_env_present_at_write: list[bool] = []

    def wrapper(cfg_arg, doc):
        new_env_present_at_write.append((cfg.paths.host_data_dir / "writer" / ".env").exists())
        return real_write(cfg_arg, doc)

    mocker.patch("agx_cli.compose.write_compose_atomically", side_effect=wrapper)
    rename("coder", "writer", yes=True, config_path=saved_config)
    assert new_env_present_at_write and all(new_env_present_at_write)


def test_rename_refuses_when_target_exists(
    cfg: AgentsConfig, saved_config: Path, stub_runners
) -> None:
    create(name="coder", agent_type="hermes", config_path=saved_config)
    create(name="writer", agent_type="hermes", config_path=saved_config)
    with pytest.raises(UserError, match="already exists"):
        rename("coder", "writer", config_path=saved_config)


def test_rename_refuses_unknown_source(saved_config: Path, stub_runners) -> None:
    with pytest.raises(UserError, match="not in compose"):
        rename("ghost", "x", config_path=saved_config)


def test_rename_refuses_openviking_sidecar_in_compose(
    cfg: AgentsConfig, saved_config: Path, stub_runners
) -> None:
    """A sibling `openviking-<name>` service can't be migrated by rename
    (container_name, volume path, DNS endpoint in config.yaml all carry
    the old name) — refuse rather than half-rename."""
    create(name="coder", agent_type="hermes", config_path=saved_config)
    compose_path = cfg.paths.host_data_dir / "docker-compose.yml"
    doc = compose.load_compose(compose_path)
    compose.add_service(doc, "openviking-coder", {"image": "volcengine/openviking:v0.1"})
    doc["services"]["hermes-coder"]["depends_on"] = ["openviking-coder"]
    compose_path.write_text(compose.dump_compose(doc), encoding="utf-8")

    with pytest.raises(UserError, match=r"[Dd]isable memory"):
        rename("coder", "writer", yes=True, config_path=saved_config)
    # Nothing was touched.
    doc = compose.load_compose(compose_path)
    assert "hermes-coder" in doc["services"]
    assert (cfg.paths.host_data_dir / "coder").is_dir()


def test_rename_refuses_openviking_via_memory_state_file(
    cfg: AgentsConfig, saved_config: Path, stub_runners
) -> None:
    """Detection also fires off the memory state file — covers a state
    where the sidecar's compose block was lost (e.g. VM rebuild)."""
    import json

    create(name="coder", agent_type="hermes", config_path=saved_config)
    state_dir = cfg.paths.host_data_dir / ".memory-state"
    state_dir.mkdir()
    (state_dir / "coder.json").write_text(
        json.dumps({"plugin": "openviking", "sidecar_service": "openviking-coder"}),
        encoding="utf-8",
    )
    with pytest.raises(UserError, match=r"[Dd]isable memory"):
        rename("coder", "writer", yes=True, config_path=saved_config)


def test_rename_allows_non_openviking_memory_state(
    cfg: AgentsConfig, saved_config: Path, stub_runners
) -> None:
    """In-process backends (holographic, mem0) have no sibling service —
    the refusal must not over-trigger on them."""
    import json

    create(name="coder", agent_type="hermes", config_path=saved_config)
    state_dir = cfg.paths.host_data_dir / ".memory-state"
    state_dir.mkdir()
    (state_dir / "coder.json").write_text(json.dumps({"plugin": "holographic"}), encoding="utf-8")
    rename("coder", "writer", yes=True, config_path=saved_config)
    doc = compose.load_compose(cfg.paths.host_data_dir / "docker-compose.yml")
    assert "hermes-writer" in doc["services"]


def test_rename_aborts_without_confirmation(
    cfg: AgentsConfig, saved_config: Path, stub_runners, mocker
) -> None:
    """Rename force-recreates a running container — it must confirm the
    downtime like reseat does."""
    create(name="coder", agent_type="hermes", config_path=saved_config)
    mocker.patch("agx_cli.ui.confirm", return_value=False)
    with pytest.raises(UserError, match="aborted"):
        rename("coder", "writer", config_path=saved_config)
    doc = compose.load_compose(cfg.paths.host_data_dir / "docker-compose.yml")
    assert "hermes-coder" in doc["services"]
    assert (cfg.paths.host_data_dir / "coder").is_dir()


def test_rename_yes_skips_confirmation(
    cfg: AgentsConfig, saved_config: Path, stub_runners, mocker
) -> None:
    create(name="coder", agent_type="hermes", config_path=saved_config)
    confirm_spy = mocker.spy(agents_cmd.ui, "confirm")
    rename("coder", "writer", yes=True, config_path=saved_config)
    confirm_spy.assert_not_called()


def test_rename_cli_yes_flag_wires_through(
    cfg: AgentsConfig, saved_config: Path, stub_runners, mocker
) -> None:
    """`agx rename -y old new` must skip the prompt (cli.py wiring)."""
    from click.testing import CliRunner

    from agx_cli import cli as cli_mod

    create(name="coder", agent_type="hermes", config_path=saved_config)
    mocker.patch("agx_cli.config.load", return_value=cfg)
    confirm_spy = mocker.spy(agents_cmd.ui, "confirm")
    result = CliRunner().invoke(cli_mod.main, ["rename", "coder", "writer", "-y"])
    assert result.exit_code == 0, result.output
    confirm_spy.assert_not_called()
    doc = compose.load_compose(cfg.paths.host_data_dir / "docker-compose.yml")
    assert "hermes-writer" in doc["services"]


# ---------- rename: dir_renamed phase must fail loudly, resume idempotently ----------


def _flip_to_vm_mode(cfg: AgentsConfig, saved_config: Path) -> None:
    """Re-save the config in ``--data-dir-in-vm`` mode with
    ``vm_agents_root`` aliased onto the host data dir, so a locally
    executed bash script (see ``_local_bash``) acts on the exact tree
    the assertions inspect."""
    cfg.paths.data_dir_in_vm = True
    cfg.paths.vm_agents_root = cfg.paths.host_data_dir
    cfg_mod.save(cfg, saved_config)


def _local_bash(vm_name: str, script: str, *, check: bool = True, timeout=None) -> MpResult:
    """Execute the VM-bound bash script on the host. With
    ``vm_agents_root`` aliased to the host data dir this runs the REAL
    script (the branch logic under test) against a real filesystem
    instead of hand-simulating its outcome."""
    import subprocess

    proc = subprocess.run(["bash", "-s"], input=script.encode(), capture_output=True)
    return MpResult(
        stdout=proc.stdout.decode(), stderr=proc.stderr.decode(), returncode=proc.returncode
    )


def test_rename_vm_mode_mv_failure_raises_and_resume_retries_move(
    cfg: AgentsConfig, saved_config: Path, stub_runners, mocker
) -> None:
    """A transient VM/mv failure in --data-dir-in-vm mode must raise
    BEFORE the journal advances: a journaled-but-unmoved dir would make
    the compose validation fail (env_file points at ./<new>/) while
    every retry skips the dir phase — unrecoverable without hand-editing
    the journal. The resumed run must retry the move and complete."""
    create(name="coder", agent_type="hermes", config_path=saved_config)
    _flip_to_vm_mode(cfg, saved_config)

    def failing_bash(vm_name, script, *, check=True, timeout=None):
        if "mv " in script:
            return MpResult(stdout="", stderr="mv: cannot move: I/O error", returncode=1)
        return _local_bash(vm_name, script, check=check, timeout=timeout)

    mocker.patch("agx_cli.mp.exec_bash", side_effect=failing_bash)
    with pytest.raises(RuntimeFailure, match="could not move VM data dir"):
        rename("coder", "writer", yes=True, config_path=saved_config)

    journal = Journal.find_resumable(cfg.paths.host_data_dir, "rename", "coder")
    assert journal is not None, "journal must survive for the resume"
    assert "dir_renamed" not in journal.completed_phases
    # Nothing moved, compose untouched.
    assert (cfg.paths.host_data_dir / "coder").is_dir()
    doc = compose.load_compose(cfg.paths.host_data_dir / "docker-compose.yml")
    assert "hermes-coder" in doc["services"]

    # Resume with the transient failure gone: the move is retried and
    # the rename completes end-to-end.
    executed: list[str] = []

    def working_bash(vm_name, script, *, check=True, timeout=None):
        executed.append(script)
        return _local_bash(vm_name, script, check=check, timeout=timeout)

    mocker.patch("agx_cli.mp.exec_bash", side_effect=working_bash)
    rename("coder", "writer", yes=True, config_path=saved_config)
    assert any("mv " in s for s in executed), "resume must retry the move"
    assert (cfg.paths.host_data_dir / "writer").is_dir()
    assert not (cfg.paths.host_data_dir / "coder").exists()
    doc = compose.load_compose(cfg.paths.host_data_dir / "docker-compose.yml")
    assert "hermes-writer" in doc["services"]
    assert Journal.find_resumable(cfg.paths.host_data_dir, "rename", "coder") is None


def test_rename_vm_mode_resume_skips_mv_when_move_already_landed(
    cfg: AgentsConfig, saved_config: Path, stub_runners, mocker
) -> None:
    """Crash window: a previous run's mv landed but the journal never
    advanced. The re-run must treat "new exists, old gone" as success
    WITHOUT executing a second mv (which would fail on the now-missing
    source)."""
    create(name="coder", agent_type="hermes", config_path=saved_config)
    _flip_to_vm_mode(cfg, saved_config)
    (cfg.paths.host_data_dir / "coder").rename(cfg.paths.host_data_dir / "writer")
    Journal.begin(cfg.paths.host_data_dir, "rename", "coder", agents_cmd.RENAME_PHASES)

    traces: list[str] = []

    def tracing_bash(vm_name, script, *, check=True, timeout=None):
        import subprocess

        # `bash -x` so the xtrace proves which branch actually executed.
        proc = subprocess.run(["bash", "-x", "-s"], input=script.encode(), capture_output=True)
        traces.append(proc.stderr.decode())
        return MpResult(
            stdout=proc.stdout.decode(), stderr=proc.stderr.decode(), returncode=proc.returncode
        )

    mocker.patch("agx_cli.mp.exec_bash", side_effect=tracing_bash)
    rename("coder", "writer", yes=True, config_path=saved_config)

    assert (cfg.paths.host_data_dir / "writer").is_dir()
    doc = compose.load_compose(cfg.paths.host_data_dir / "docker-compose.yml")
    assert "hermes-writer" in doc["services"]
    # The early-exit branch ran; no second mv was attempted.
    assert not any("+ mv" in t for t in traces)
    assert Journal.find_resumable(cfg.paths.host_data_dir, "rename", "coder") is None


def test_rename_vm_mode_missing_source_fails_loudly(
    cfg: AgentsConfig, saved_config: Path, stub_runners, mocker
) -> None:
    """No source dir AND no target dir is not a resume — it's a broken
    state. Advancing the journal would strand the rename; raise instead."""
    import shutil

    create(name="coder", agent_type="hermes", config_path=saved_config)
    _flip_to_vm_mode(cfg, saved_config)
    shutil.rmtree(cfg.paths.host_data_dir / "coder")

    mocker.patch("agx_cli.mp.exec_bash", side_effect=_local_bash)
    with pytest.raises(RuntimeFailure, match="is missing"):
        rename("coder", "writer", yes=True, config_path=saved_config)
    journal = Journal.find_resumable(cfg.paths.host_data_dir, "rename", "coder")
    assert journal is not None
    assert "dir_renamed" not in journal.completed_phases


def test_rename_host_mode_missing_source_fails_loudly(
    cfg: AgentsConfig, saved_config: Path, stub_runners
) -> None:
    """Host-mount mode shares the phase contract: missing source with no
    target must not silently advance."""
    import shutil

    create(name="coder", agent_type="hermes", config_path=saved_config)
    shutil.rmtree(cfg.paths.host_data_dir / "coder")
    with pytest.raises(RuntimeFailure, match="missing"):
        rename("coder", "writer", yes=True, config_path=saved_config)
    doc = compose.load_compose(cfg.paths.host_data_dir / "docker-compose.yml")
    assert "hermes-coder" in doc["services"]


def test_rename_host_mode_resumes_when_move_already_landed(
    cfg: AgentsConfig, saved_config: Path, stub_runners
) -> None:
    """Host-mount twin of the VM resume case: dir already at the new
    name + old gone counts as success, not an error."""
    create(name="coder", agent_type="hermes", config_path=saved_config)
    (cfg.paths.host_data_dir / "coder").rename(cfg.paths.host_data_dir / "writer")
    rename("coder", "writer", yes=True, config_path=saved_config)
    doc = compose.load_compose(cfg.paths.host_data_dir / "docker-compose.yml")
    assert "hermes-writer" in doc["services"]


def test_rename_host_mode_stray_target_dir_fails_loudly(
    cfg: AgentsConfig, saved_config: Path, stub_runners
) -> None:
    """Source AND target both present: renaming would nest the old dir
    inside the stray target (mv semantics) — refuse instead."""
    create(name="coder", agent_type="hermes", config_path=saved_config)
    (cfg.paths.host_data_dir / "writer").mkdir()
    with pytest.raises(RuntimeFailure, match="already exists"):
        rename("coder", "writer", yes=True, config_path=saved_config)
    assert (cfg.paths.host_data_dir / "coder").is_dir()


# ---------- progress narration ----------


def _progress_lines(spy) -> list[str]:
    return [c.args[0] for c in spy.call_args_list]


def test_ensure_hermes_image_pulled_narrates_pull(cfg: AgentsConfig, mocker) -> None:
    """A first-create pull is multi-GB; the narration must be always-on
    (ui.progress, not --verbose-gated ui.info) with a duration hint,
    plus a completion line."""
    from agx_cli.agents_cmd import _ensure_hermes_image_pulled

    mocker.patch(
        "agx_cli.mp.exec_in_vm",
        side_effect=_build_pull_runner(inspect_rc=1, pull_rc=0),
    )
    spy = mocker.spy(agents_cmd.ui, "progress")

    _ensure_hermes_image_pulled(cfg, "v1.0.0")

    lines = _progress_lines(spy)
    assert any("pulling nousresearch/hermes-agent:v1.0.0" in ln and "minutes" in ln for ln in lines)
    assert any(ln.startswith("pulled ") for ln in lines)


def test_ensure_hermes_image_pulled_silent_when_cached(cfg: AgentsConfig, mocker) -> None:
    """Image already local (inspect rc=0): nothing slow happens, so no
    pull narration should appear."""
    from agx_cli.agents_cmd import _ensure_hermes_image_pulled

    mocker.patch(
        "agx_cli.mp.exec_in_vm",
        side_effect=_build_pull_runner(inspect_rc=0, pull_rc=0),
    )
    spy = mocker.spy(agents_cmd.ui, "progress")

    _ensure_hermes_image_pulled(cfg, "v1.0.0")

    assert not any("pull" in ln for ln in _progress_lines(spy))


def test_create_narrates_long_steps(
    cfg: AgentsConfig, saved_config: Path, stub_runners, mocker
) -> None:
    """create's slow sub-steps (compose up, install-path
    chown) each get an always-on progress line."""
    spy = mocker.spy(agents_cmd.ui, "progress")

    create(name="coder", agent_type="hermes", config_path=saved_config)

    lines = _progress_lines(spy)
    assert not any("ACL" in ln for ln in lines)  # create no longer sets ACLs
    assert any("starting container hermes-coder" in ln for ln in lines)
    assert any("install paths" in ln for ln in lines)
    # firecrawl isn't installed — the wiring no-op must stay silent.
    assert not any("firecrawl" in ln for ln in lines)


def test_reseat_narrates_rewrite_recreate_and_perms(
    cfg: AgentsConfig, saved_config: Path, stub_runners, mocker
) -> None:
    """reseat runs for a while (fragment rewrite → force-recreate →
    chown dance); each stage gets an always-on progress line."""
    create(name="coder", agent_type="hermes", config_path=saved_config)

    sim_runner = stub_runners["exec_in_vm"].side_effect

    def runner(vm_name: str, *cmd: str, check: bool = True):
        if "id" in cmd and "-u" in cmd and "hermes" in cmd:
            return _ok("1000\n")
        return sim_runner(vm_name, *cmd, check=check)

    mocker.patch("agx_cli.mp.exec_in_vm", side_effect=runner)
    spy = mocker.spy(agents_cmd.ui, "progress")

    agents_cmd.reseat("coder", yes=True, config_path=saved_config)

    lines = _progress_lines(spy)
    assert any("rewriting hermes-coder" in ln and "template" in ln for ln in lines)
    assert any("force-recreating hermes-coder" in ln for ln in lines)
    assert any("chown -R" in ln and "/opt/data" in ln for ln in lines)
    assert any("install paths" in ln for ln in lines)


# ---------- remove / rename vs. docker-compose.override.yml ----------
#
# Compose rejects an override block for a service the main file no longer
# has ("neither an image nor a build context"), and the main write
# validates the merged view — so remove/rename must leave no such block,
# without deleting the user's own entries (rule #10).


def _override_services(cfg: AgentsConfig) -> dict:
    return dict(compose.read_override_doc(cfg).get("services") or {})


def _set_override_block(cfg: AgentsConfig, svc: str, block: dict) -> None:
    doc = compose.read_override_doc(cfg)
    doc.setdefault("services", {})[svc] = block
    compose.write_override_atomically(cfg, doc)


def _add_mount(cfg: AgentsConfig, agent: str, svc: str) -> str:
    """What `agx mount add` leaves behind: a manifest row + its entry."""
    from agx_cli import mounts_cmd

    entry = mounts_cmd.MountEntry(
        host_path="/home/user/projects/x",
        container_path="/workspace/x",
        readonly=True,
        target="runtime",
    )
    mounts_cmd.save_manifest(cfg, agent, [entry])
    volume = mounts_cmd._format_volume(
        entry.volume_source(agent, cfg.vm.backend), entry.container_path, entry.readonly
    )
    _set_override_block(cfg, svc, {"volumes": [volume]})
    return volume


def test_remove_drops_agx_mount_override_entries(
    cfg: AgentsConfig, saved_config: Path, stub_runners
) -> None:
    create(name="coder", agent_type="hermes", config_path=saved_config)
    _add_mount(cfg, "coder", "hermes-coder")

    remove("coder", yes=True, config_path=saved_config)

    assert "hermes-coder" not in _override_services(cfg)
    doc = compose.load_compose(cfg.paths.host_data_dir / "docker-compose.yml")
    assert "hermes-coder" not in (doc.get("services") or {})


def test_remove_refuses_while_override_has_user_settings(
    cfg: AgentsConfig, saved_config: Path, stub_runners
) -> None:
    """A hand-added `ports:` block would break compose once the service is
    gone; agx must not delete it, so it refuses before changing anything."""
    create(name="coder", agent_type="hermes", config_path=saved_config)
    volume = _add_mount(cfg, "coder", "hermes-coder")
    _set_override_block(cfg, "hermes-coder", {"volumes": [volume], "ports": ["9119:9119"]})

    with pytest.raises(UserError, match="your own settings") as excinfo:
        remove("coder", yes=True, config_path=saved_config)

    assert "ports" in str(excinfo.value)
    assert "/workspace/x" not in str(excinfo.value)  # the mount entry is agx's own
    doc = compose.load_compose(cfg.paths.host_data_dir / "docker-compose.yml")
    assert "hermes-coder" in doc["services"]
    assert _override_services(cfg)["hermes-coder"]["ports"] == ["9119:9119"]
    assert Journal.find_resumable(cfg.paths.host_data_dir, "remove", "coder") is None


def test_rename_moves_the_users_override_block(
    cfg: AgentsConfig, saved_config: Path, stub_runners
) -> None:
    create(name="coder", agent_type="hermes", config_path=saved_config)
    _set_override_block(cfg, "hermes-coder", {"ports": ["9119:9119"]})

    rename("coder", "writer", yes=True, config_path=saved_config)

    services = _override_services(cfg)
    assert "hermes-coder" not in services
    assert services["hermes-writer"]["ports"] == ["9119:9119"]


def test_rename_refuses_with_agx_mounts(
    cfg: AgentsConfig, saved_config: Path, stub_runners
) -> None:
    create(name="coder", agent_type="hermes", config_path=saved_config)
    _add_mount(cfg, "coder", "hermes-coder")

    with pytest.raises(UserError, match="agx mount remove coder"):
        rename("coder", "writer", yes=True, config_path=saved_config)

    doc = compose.load_compose(cfg.paths.host_data_dir / "docker-compose.yml")
    assert "hermes-coder" in doc["services"]
    assert (cfg.paths.host_data_dir / "coder").is_dir()


def test_rename_override_service_is_idempotent(cfg: AgentsConfig) -> None:
    """A rename that died between the override and the main write resumes
    by re-running the phase: the block is already under the new name."""
    _set_override_block(cfg, "hermes-coder", {"ports": ["9119:9119"]})
    assert compose.rename_override_service(cfg, "hermes-coder", "hermes-writer") is True
    assert compose.rename_override_service(cfg, "hermes-coder", "hermes-writer") is False
    assert list(_override_services(cfg)) == ["hermes-writer"]


def test_remove_treats_legacy_bare_metal_mount_source_as_agx_owned(
    cfg: AgentsConfig, saved_config: Path, stub_runners
) -> None:
    """Before 2026-10, bare_metal mounts were written with the VM
    `host-extras` source; those entries are agx's, not the user's."""
    from agx_cli import mounts_cmd

    create(name="coder", agent_type="hermes", config_path=saved_config)
    entry = mounts_cmd.MountEntry(
        host_path="/home/user/projects/x",
        container_path="/workspace/x",
        readonly=True,
        target="runtime",
    )
    mounts_cmd.save_manifest(cfg, "coder", [entry])
    legacy = mounts_cmd._format_volume(entry.vm_path("coder"), entry.container_path, True)
    _set_override_block(cfg, "hermes-coder", {"volumes": [legacy]})
    cfg.vm.backend = "bare_metal"

    assert mounts_cmd.user_override_entries(cfg, "coder", "hermes-coder") == []
    mounts_cmd.remove_all_for_agent(cfg, "coder")
    assert "hermes-coder" not in _override_services(cfg)


def test_honcho_is_reserved_for_create_rename_and_import(tmp_path: Path) -> None:
    from agx_cli import agents_cmd, export_cmd

    assert "honcho" in agents_cmd.RESERVED_NAMES
    with pytest.raises(UserError, match="reserved"):
        agents_cmd.refuse_reserved_name("honcho")
    with pytest.raises(UserError, match="reserved"):
        agents_cmd.rename("coder", "honcho", config_path=tmp_path / "missing.toml")
    with pytest.raises(UserError, match="reserved"):
        export_cmd.import_archive(
            "honcho", tmp_path / "x.tar.zst", config_path=tmp_path / "missing.toml"
        )


def _connect_to_honcho(cfg: AgentsConfig, name: str = "coder") -> str:
    from agx_cli.memory import honcho as memory_honcho

    ws = "agx-0123456789ab"
    memory_honcho._set_entry(cfg, ws, agent=name, ai_peer=name, peer_name="alice", status="enabled")
    return ws


def test_remove_of_a_connected_agent_never_deletes_memory_implicitly(
    cfg: AgentsConfig, saved_config: Path, stub_runners
) -> None:
    """--yes alone must not decide about the Honcho workspace."""
    create(name="coder", agent_type="hermes", config_path=saved_config)
    _connect_to_honcho(cfg)
    with pytest.raises(UserError, match="--purge-memory"):
        remove("coder", yes=True, config_path=saved_config)
    assert (cfg.paths.host_data_dir / "coder").exists()


def test_remove_releases_the_workspace_before_deleting_the_data(
    cfg: AgentsConfig, saved_config: Path, stub_runners, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agx_cli.memory import honcho as memory_honcho

    create(name="coder", agent_type="hermes", config_path=saved_config)
    _connect_to_honcho(cfg)
    seen: list[tuple[str, bool, bool]] = []
    monkeypatch.setattr(memory_honcho, "require_serving", lambda cfg: None)
    monkeypatch.setattr(
        memory_honcho,
        "release_on_remove",
        lambda cfg, name, choice, ws, keep_data: seen.append(
            (choice, ws, keep_data, (cfg.paths.host_data_dir / name).exists())
        ),
    )
    remove("coder", yes=True, purge_memory=True, config_path=saved_config)
    # the approved workspace, and the data still there when it goes
    assert seen == [("purge", "agx-0123456789ab", False, True)]
    assert not (cfg.paths.host_data_dir / "coder").exists()


def test_rename_hands_a_connected_agents_workspace_over(
    cfg: AgentsConfig, saved_config: Path, stub_runners
) -> None:
    from agx_cli.agents_cmd import rename
    from agx_cli.memory import honcho as memory_honcho

    create(name="coder", agent_type="hermes", config_path=saved_config)
    ws = _connect_to_honcho(cfg)
    rename("coder", "coder2", yes=True, config_path=saved_config)
    assert memory_honcho.read_registry(cfg)["workspaces"][ws]["agent"] == "coder2"


def test_keep_data_and_purge_memory_exclude_each_other(
    cfg: AgentsConfig, saved_config: Path, stub_runners
) -> None:
    create(name="coder", agent_type="hermes", config_path=saved_config)
    _connect_to_honcho(cfg)
    with pytest.raises(UserError, match="--keep-data keeps"):
        remove("coder", yes=True, delete_data=False, purge_memory=True, config_path=saved_config)


def test_a_resumed_remove_keeps_its_choices(
    cfg: AgentsConfig, saved_config: Path, stub_runners
) -> None:
    from agx_cli.agents_cmd import REMOVE_PHASES
    from agx_cli.journal import Journal

    create(name="coder", agent_type="hermes", config_path=saved_config)
    _connect_to_honcho(cfg)
    Journal.begin(
        cfg.paths.host_data_dir,
        "remove",
        "coder",
        REMOVE_PHASES,
        meta={
            "agent_type": "hermes",
            "memory_choice": "keep",
            "memory_ws": "agx-0123456789ab",
            "delete_data": False,
        },
    )
    with pytest.raises(UserError, match="same --keep-data"):
        remove("coder", yes=True, config_path=saved_config)
    with pytest.raises(UserError, match="--keep-memory"):
        remove("coder", yes=True, delete_data=False, purge_memory=True, config_path=saved_config)


def test_create_reuse_data_checks_for_a_stray_honcho_key_before_up(
    cfg: AgentsConfig, saved_config: Path, stub_runners, mocker
) -> None:
    (cfg.paths.host_data_dir / "coder" / ".data").mkdir(parents=True)
    order: list[str] = []
    mocker.patch(
        "agx_cli.memory.honcho.defuse_before_start", side_effect=lambda *a: order.append("defuse")
    )
    mocker.patch(
        "agx_cli.compose_runner.up", side_effect=lambda *a, **k: order.append("up") or _ok()
    )
    create(name="coder", agent_type="hermes", reuse_data=True, config_path=saved_config)
    assert order[:2] == ["defuse", "up"]


def test_rename_resumes_after_its_compose_write(
    cfg: AgentsConfig, saved_config: Path, stub_runners
) -> None:
    """Killed after the compose write: the old service name is gone, the
    journal names the destination; running rename again finishes it."""
    from agx_cli.agents_cmd import rename
    from agx_cli.journal import Journal

    create(name="coder", agent_type="hermes", config_path=saved_config)
    j = Journal.begin(
        cfg.paths.host_data_dir,
        "rename",
        "coder",
        ["dir_renamed", "compose_updated", "container_recreated"],
        meta={"new_name": "coder2", "agent_type": "hermes"},
    )
    (cfg.paths.host_data_dir / "coder").rename(cfg.paths.host_data_dir / "coder2")
    compose_file = cfg.paths.host_data_dir / "docker-compose.yml"
    doc = compose.load_compose(compose_file)
    doc["services"]["hermes-coder2"] = doc["services"].pop("hermes-coder")
    compose_file.write_text(compose.dump_compose(doc))
    j.advance("dir_renamed")
    j.advance("compose_updated")
    with pytest.raises(UserError, match="pending"):
        rename("coder", "personal", yes=True, config_path=saved_config)
    rename("coder", "coder2", yes=True, config_path=saved_config)
    assert Journal.find_resumable(cfg.paths.host_data_dir, "rename", "coder") is None
