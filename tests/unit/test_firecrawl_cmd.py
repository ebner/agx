"""firecrawl_cmd: up/down/destroy/status + agent env wiring."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from agx_cli import compose, firecrawl_cmd, hermes_config
from agx_cli import config as cfg_mod
from agx_cli.agents_cmd import create
from agx_cli.compose import FIRECRAWL_SERVICE_PREFIX
from agx_cli.config import (
    AgentsConfig,
    DefaultsConfig,
    HostConfig,
    PathsConfig,
    VmRuntimeConfig,
)
from agx_cli.errors import UserError
from agx_cli.mp import MpResult


def _ok(stdout: str = "") -> MpResult:
    return MpResult(stdout=stdout, stderr="", returncode=0)


# Stable digest stub returned by `docker image inspect`. Each pull
# resolves to a per-role digest so tests can assert that distinct images
# land in compose.
DIGEST_FOR: dict[str, str] = {
    "ghcr.io/firecrawl/firecrawl:linux-amd64": ("ghcr.io/firecrawl/firecrawl@sha256:" + "a" * 64),
    "ghcr.io/firecrawl/playwright-service:latest": (
        "ghcr.io/firecrawl/playwright-service@sha256:" + "b" * 64
    ),
    "ghcr.io/firecrawl/nuq-postgres:latest": ("ghcr.io/firecrawl/nuq-postgres@sha256:" + "c" * 64),
    "redis:alpine": "redis@sha256:" + "d" * 64,
    "rabbitmq:3-management": "rabbitmq@sha256:" + "e" * 64,
}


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
        defaults=DefaultsConfig(hermes_image_tag="v1.0.0", openclaw_image_tag="0.1.0"),
    )


@pytest.fixture
def saved_config(cfg: AgentsConfig, tmp_path: Path) -> Path:
    p = tmp_path / "config.toml"
    cfg_mod.save(cfg, p)
    return p


@pytest.fixture
def vm_fs_mocks(cfg: AgentsConfig, mocker: Any) -> dict[str, Any]:
    from tests.conftest import install_vm_fs_simulation

    return install_vm_fs_simulation(mocker, cfg)


def _firecrawl_runner(vm_fs_mocks: dict[str, Any]) -> Any:
    """Layer firecrawl-aware responses (docker pull + image inspect) onto
    the FS simulator so digest resolution succeeds in tests.
    """
    sim_runner = vm_fs_mocks["exec_in_vm"].side_effect

    def runner(vm_name: str, *cmd: str, check: bool = True) -> MpResult:
        if cmd[:2] == ("docker", "pull"):
            return _ok()
        if cmd[:3] == ("docker", "image", "inspect"):
            for ref, digest in DIGEST_FOR.items():
                if ref in cmd:
                    return _ok(stdout=digest + "\n")
            return _ok(stdout="unknown\n")
        return sim_runner(vm_name, *cmd, check=check)

    return runner


@pytest.fixture
def with_coder(
    cfg: AgentsConfig, saved_config: Path, mocker: Any, vm_fs_mocks: dict[str, Any]
) -> Path:
    mocker.patch("agx_cli.compose_runner.up", return_value=_ok())
    create(name="coder", agent_type="hermes", config_path=saved_config)
    return saved_config


# ---------- up ----------


def test_docker_arch_maps_aarch64_to_arm64(mocker: Any) -> None:
    """Linux arm64 hosts report ``aarch64`` via ``platform.machine``;
    that's what RPi5's distro returns. Docker tag convention is
    ``arm64`` though — verify the mapping.
    """
    mocker.patch("platform.machine", return_value="aarch64")
    assert firecrawl_cmd._docker_arch() == "arm64"


def test_docker_arch_maps_arm64_macos_to_arm64(mocker: Any) -> None:
    """macOS Apple Silicon returns ``arm64`` directly — round-trip clean."""
    mocker.patch("platform.machine", return_value="arm64")
    assert firecrawl_cmd._docker_arch() == "arm64"


def test_docker_arch_defaults_to_amd64_for_x86_64(mocker: Any) -> None:
    mocker.patch("platform.machine", return_value="x86_64")
    assert firecrawl_cmd._docker_arch() == "amd64"


def test_docker_arch_falls_back_to_amd64_for_exotic_archs(mocker: Any) -> None:
    """riscv64, ppc64le, etc. — Firecrawl publishes no tags for these,
    so picking amd64 is the safer choice than guessing a mapping.
    Emulation will kick in regardless.
    """
    mocker.patch("platform.machine", return_value="riscv64")
    assert firecrawl_cmd._docker_arch() == "amd64"


def test_floating_refs_use_host_arch_for_api_image() -> None:
    """The api image is single-arch per tag (``:linux-amd64`` and
    ``:linux-arm64`` are separate). The OTHER firecrawl images are
    multi-arch manifests, so they keep a single tag.
    """
    # Whatever the test host actually is, the FLOATING_REFS api tag
    # must end in -amd64 or -arm64. (Module-import-time resolution.)
    assert firecrawl_cmd.FLOATING_REFS["api"].endswith(("-amd64", "-arm64")), (
        "api tag must encode an arch"
    )
    # The other three remain multi-arch — no per-arch suffix.
    assert "amd64" not in firecrawl_cmd.FLOATING_REFS["playwright"]
    assert "amd64" not in firecrawl_cmd.FLOATING_REFS["redis"]
    assert "amd64" not in firecrawl_cmd.FLOATING_REFS["rabbitmq"]


def test_up_resolves_digests_and_writes_state(
    with_coder: Path, cfg: AgentsConfig, mocker: Any, vm_fs_mocks: dict[str, Any]
) -> None:
    mocker.patch("agx_cli.compose_runner.up", return_value=_ok())
    mocker.patch("agx_cli.mp.exec_in_vm", side_effect=_firecrawl_runner(vm_fs_mocks))

    payload = firecrawl_cmd.up(config_path=with_coder)

    assert payload["running"] is True
    assert payload["api_url"] == "http://firecrawl-api:3002"
    state = firecrawl_cmd.read_state(cfg)
    assert state["images"]["api"].startswith("ghcr.io/firecrawl/firecrawl@sha256:")
    assert state["images"]["playwright"].startswith("ghcr.io/firecrawl/playwright-service@sha256:")
    assert state["images"]["redis"].startswith("redis@sha256:")


def test_up_writes_five_compose_services(
    with_coder: Path, cfg: AgentsConfig, mocker: Any, vm_fs_mocks: dict[str, Any]
) -> None:
    mocker.patch("agx_cli.compose_runner.up", return_value=_ok())
    mocker.patch("agx_cli.mp.exec_in_vm", side_effect=_firecrawl_runner(vm_fs_mocks))

    firecrawl_cmd.up(config_path=with_coder)

    doc = compose.read_compose_doc(cfg)
    services = doc["services"]
    expected = {
        "firecrawl-api",
        "firecrawl-playwright",
        "firecrawl-redis",
        "firecrawl-rabbitmq",
        "firecrawl-postgres",
    }
    assert expected.issubset(set(services))


def test_up_populates_project_env_with_secrets(
    with_coder: Path, cfg: AgentsConfig, mocker: Any, vm_fs_mocks: dict[str, Any]
) -> None:
    mocker.patch("agx_cli.compose_runner.up", return_value=_ok())
    mocker.patch("agx_cli.mp.exec_in_vm", side_effect=_firecrawl_runner(vm_fs_mocks))

    firecrawl_cmd.up(config_path=with_coder)
    env = (cfg.paths.host_data_dir / ".env").read_text(encoding="utf-8")
    assert "FIRECRAWL_API_KEY=fc-self-hosted-" in env
    assert "FIRECRAWL_API_URL=http://firecrawl-api:3002" in env
    # BULL auth and postgres password are also generated.
    assert "FIRECRAWL_BULL_AUTH_KEY=" in env
    assert "FIRECRAWL_POSTGRES_PASSWORD=" in env


def test_up_writes_project_env_to_vm_in_data_dir_in_vm_mode(
    cfg: AgentsConfig, saved_config: Path, mocker: Any, vm_fs_mocks: dict[str, Any]
) -> None:
    """Regression: in --data-dir-in-vm mode the project .env lives at
    `<vm_agents_root>/.env` (see vm._seed_vm_data_dir). Compose reads
    from there via `--env-file`. Writing to the host's `<data-dir>/.env`
    in this mode is a no-op silent bug — postgres init fails because
    POSTGRES_PASSWORD never reaches compose.
    """
    cfg.paths.data_dir_in_vm = True
    cfg_mod.save(cfg, saved_config)
    mocker.patch("agx_cli.compose_runner.up", return_value=_ok())
    mocker.patch("agx_cli.mp.exec_in_vm", side_effect=_firecrawl_runner(vm_fs_mocks))

    firecrawl_cmd.up(config_path=saved_config)

    # The simulator maps <vm_agents_root>/.env back to <host_data_dir>/.env
    # (via host_path), so we can read it from the host side to assert.
    env = (cfg.paths.host_data_dir / ".env").read_text(encoding="utf-8")
    assert "FIRECRAWL_API_KEY=fc-self-hosted-" in env
    assert "FIRECRAWL_BULL_AUTH_KEY=" in env
    assert "FIRECRAWL_POSTGRES_PASSWORD=" in env


def _seed_legacy_passthrough(cfg: AgentsConfig, name: str = "coder") -> None:
    """What older toolkit versions wrote — and Hermes refuses."""
    doc = hermes_config.read_doc(cfg, name)
    doc.setdefault("terminal", {})["env_passthrough"] = [
        "FIRECRAWL_API_KEY",
        "GITHUB_TOKEN",
        "FIRECRAWL_API_URL",
    ]
    hermes_config.write_atomically(cfg, name, doc)


def _passthrough(cfg: AgentsConfig, name: str = "coder") -> list[str]:
    path = hermes_config.config_path(cfg, name)
    if not path.exists():
        return []
    doc = hermes_config.load(path)
    return list((doc.get("terminal") or {}).get("env_passthrough") or [])


def test_up_wires_hermes_agents_via_container_env_not_passthrough(
    with_coder: Path, cfg: AgentsConfig, mocker: Any, vm_fs_mocks: dict[str, Any]
) -> None:
    """Hermes' web tools read FIRECRAWL_* from the container env (compose
    interpolation). Hermes refuses them in terminal.env_passthrough, so
    `up` never adds them there and removes what older versions added,
    leaving the user's own entries alone.
    """
    mocker.patch("agx_cli.compose_runner.up", return_value=_ok())
    mocker.patch("agx_cli.mp.exec_in_vm", side_effect=_firecrawl_runner(vm_fs_mocks))
    _seed_legacy_passthrough(cfg)

    payload = firecrawl_cmd.up(config_path=with_coder)

    assert "coder" in payload["wired_agents"]
    assert _passthrough(cfg) == ["GITHUB_TOKEN"]
    env = compose.read_compose_doc(cfg)["services"]["hermes-coder"]["environment"]
    assert env["FIRECRAWL_API_KEY"] == "${FIRECRAWL_API_KEY:-}"


def test_up_names_agents_whose_container_predates_the_settings(
    with_coder: Path, cfg: AgentsConfig, mocker: Any, vm_fs_mocks: dict[str, Any]
) -> None:
    """Interpolated values land at container create: an agent created
    before the first `up` has an empty FIRECRAWL_API_KEY until it is
    recreated — `up` names it instead of recreating it silently."""
    mocker.patch("agx_cli.compose_runner.up", return_value=_ok())
    sim = _firecrawl_runner(vm_fs_mocks)

    def runner(vm_name: str, *cmd: str, check: bool = True) -> MpResult:
        if cmd[:2] == ("docker", "inspect") and cmd[-1] == "hermes-coder":
            return _ok("PATH=/usr/bin\nFIRECRAWL_API_KEY=\nHOME=/opt/data\n")
        return sim(vm_name, *cmd, check=check)

    mocker.patch("agx_cli.mp.exec_in_vm", side_effect=runner)
    warn = mocker.spy(firecrawl_cmd.ui, "warn")

    payload = firecrawl_cmd.up(config_path=with_coder)

    assert payload["needs_recreate"] == ["coder"]
    assert any("agx reseat" in c.args[0] for c in warn.call_args_list)


@pytest.mark.parametrize(
    ("stdout", "rc", "expected"),
    [
        ("A=1\nFIRECRAWL_API_KEY=fc-x\n", 0, True),
        ("A=1\nFIRECRAWL_API_KEY=\n", 0, False),
        ("A=1\n", 0, False),
        ("", 1, True),  # can't inspect → no false recreate hint
    ],
)
def test_container_has_env(
    with_coder: Path, cfg: AgentsConfig, mocker: Any, stdout: str, rc: int, expected: bool
) -> None:
    mocker.patch(
        "agx_cli.mp.exec_in_vm",
        return_value=MpResult(stdout=stdout, stderr="", returncode=rc),
    )
    assert firecrawl_cmd._container_has_env(cfg, "coder") is expected


def test_up_reports_openclaw_agents_as_wired_via_fragment_env(
    cfg: AgentsConfig, saved_config: Path, mocker: Any, vm_fs_mocks: dict[str, Any]
) -> None:
    """OpenClaw agents have no terminal.env_passthrough analogue —
    their wiring is purely compose-fragment env interpolation. The
    fragment template carries ``FIRECRAWL_API_KEY=${FIRECRAWL_API_KEY:-}``
    and ``FIRECRAWL_BASE_URL=${FIRECRAWL_API_URL:-}`` (bridging the
    Hermes-vs-OpenClaw env-var-name asymmetry), so fresh OpenClaw
    agents pick up firecrawl automatically once the project .env
    has the values.
    """
    mocker.patch("agx_cli.compose_runner.up", return_value=_ok())
    create(name="personal", agent_type="openclaw", config_path=saved_config)
    mocker.patch("agx_cli.mp.exec_in_vm", side_effect=_firecrawl_runner(vm_fs_mocks))

    payload = firecrawl_cmd.up(config_path=saved_config)

    assert "personal" in payload["wired_agents"]
    doc = compose.read_compose_doc(cfg)
    env = doc["services"]["openclaw-personal"]["environment"]
    assert env["FIRECRAWL_API_KEY"] == "${FIRECRAWL_API_KEY:-}"
    assert env["FIRECRAWL_BASE_URL"] == "${FIRECRAWL_API_URL:-}"


def test_up_flags_stale_openclaw_fragments(
    cfg: AgentsConfig, saved_config: Path, mocker: Any, vm_fs_mocks: dict[str, Any]
) -> None:
    """An OpenClaw agent created before this auto-wire change has an
    environment block missing the firecrawl entries. ``firecrawl up``
    must surface it as stale (alongside any Hermes stale agents) and
    point the user at ``agx reseat`` — which covers OpenClaw too.
    """
    mocker.patch("agx_cli.compose_runner.up", return_value=_ok())
    create(name="personal", agent_type="openclaw", config_path=saved_config)

    # Simulate a pre-auto-wire fragment: strip the firecrawl entries.
    doc = compose.read_compose_doc(cfg)
    env = doc["services"]["openclaw-personal"]["environment"]
    del env["FIRECRAWL_API_KEY"]
    del env["FIRECRAWL_BASE_URL"]
    compose.write_compose_atomically(cfg, doc)

    mocker.patch("agx_cli.mp.exec_in_vm", side_effect=_firecrawl_runner(vm_fs_mocks))
    warn_spy = mocker.spy(firecrawl_cmd.ui, "warn")
    payload = firecrawl_cmd.up(config_path=saved_config)

    assert "personal" in payload["stale_agents"]
    assert "personal" not in payload["wired_agents"]
    stale_warnings = [c.args[0] for c in warn_spy.call_args_list if "personal" in c.args[0]]
    assert stale_warnings, "expected a stale-fragment warning naming the agent"
    assert any("agx reseat" in w for w in stale_warnings)
    assert not any("no reseat path" in w for w in stale_warnings)


def test_up_is_idempotent_does_not_regenerate_digests(
    with_coder: Path, cfg: AgentsConfig, mocker: Any, vm_fs_mocks: dict[str, Any]
) -> None:
    """Calling `up` again must reuse the captured digests — even if the
    upstream tags' digests would resolve differently — so the toolkit
    never silently pulls a new image version.
    """
    mocker.patch("agx_cli.compose_runner.up", return_value=_ok())
    in_vm_spy = mocker.patch("agx_cli.mp.exec_in_vm", side_effect=_firecrawl_runner(vm_fs_mocks))

    firecrawl_cmd.up(config_path=with_coder)
    first_state = json.loads(json.dumps(firecrawl_cmd.read_state(cfg)))

    # Drop the docker pull call count; we'll verify the second `up`
    # doesn't pull again.
    pull_count_before = sum(
        1 for c in in_vm_spy.call_args_list if c.args[1:3] == ("docker", "pull")
    )

    firecrawl_cmd.up(config_path=with_coder)
    second_state = firecrawl_cmd.read_state(cfg)
    assert first_state == second_state

    pull_count_after = sum(1 for c in in_vm_spy.call_args_list if c.args[1:3] == ("docker", "pull"))
    # No new pulls between the two ups.
    assert pull_count_after == pull_count_before


def test_up_upgrade_re_resolves_digests(
    with_coder: Path, cfg: AgentsConfig, mocker: Any, vm_fs_mocks: dict[str, Any]
) -> None:
    """`--upgrade` re-pulls the floating tags and refreshes digests."""
    mocker.patch("agx_cli.compose_runner.up", return_value=_ok())
    in_vm_spy = mocker.patch("agx_cli.mp.exec_in_vm", side_effect=_firecrawl_runner(vm_fs_mocks))

    firecrawl_cmd.up(config_path=with_coder)
    pull_count_before = sum(
        1 for c in in_vm_spy.call_args_list if c.args[1:3] == ("docker", "pull")
    )

    firecrawl_cmd.up(upgrade=True, config_path=with_coder)
    pull_count_after = sum(1 for c in in_vm_spy.call_args_list if c.args[1:3] == ("docker", "pull"))
    # Five new pulls (one per image) on upgrade.
    assert pull_count_after - pull_count_before == 5


# ---------- self-healing: reconstruct pins from compose ----------


def test_up_reconstructs_pins_from_compose_when_state_lost(
    with_coder: Path, cfg: AgentsConfig, mocker: Any, vm_fs_mocks: dict[str, Any]
) -> None:
    """A VM migration can preserve the host data-dir
    (compose blocks included) but lost .firecrawl-state.json. `up` must
    reconstruct the images map from the compose service blocks — the
    exact digests round-trip — and NEVER touch the upstream resolver
    (which would be an unintended upgrade).
    """
    mocker.patch("agx_cli.compose_runner.up", return_value=_ok())
    mocker.patch("agx_cli.mp.exec_in_vm", side_effect=_firecrawl_runner(vm_fs_mocks))
    firecrawl_cmd.up(config_path=with_coder)
    original_images = firecrawl_cmd.read_state(cfg)["images"]

    firecrawl_cmd.clear_state(cfg)  # what the migration leaves behind
    resolve_spy = mocker.patch("agx_cli.firecrawl_cmd._resolve_digests")
    progress_spy = mocker.spy(firecrawl_cmd.ui, "progress")

    payload = firecrawl_cmd.up(config_path=with_coder)

    resolve_spy.assert_not_called()
    assert payload["running"] is True
    assert payload["images"] == original_images
    state = firecrawl_cmd.read_state(cfg)
    assert state["images"] == original_images
    assert "degraded" not in state
    # Narrated: the user learns why no pulls are happening.
    lines = [c.args[0] for c in progress_spy.call_args_list]
    assert any("reconstructing digest pins from compose" in ln for ln in lines)


def test_up_reconstruction_still_gates_on_health_probe(
    with_coder: Path, cfg: AgentsConfig, mocker: Any, vm_fs_mocks: dict[str, Any]
) -> None:
    """Reconstruction feeds the SAME degraded→up→probe→commit machinery:
    an unhealthy probe still raises RuntimeFailure, wires nothing, and
    leaves the reconstructed pins on disk flagged degraded for retry.
    """
    from agx_cli.errors import RuntimeFailure

    mocker.patch("agx_cli.compose_runner.up", return_value=_ok())
    mocker.patch("agx_cli.mp.exec_in_vm", side_effect=_firecrawl_runner(vm_fs_mocks))
    firecrawl_cmd.up(config_path=with_coder)
    original_images = firecrawl_cmd.read_state(cfg)["images"]
    firecrawl_cmd.clear_state(cfg)

    resolve_spy = mocker.patch("agx_cli.firecrawl_cmd._resolve_digests")
    mocker.patch("agx_cli.firecrawl_cmd._wait_api_healthy", return_value=False)
    wire_spy = mocker.patch("agx_cli.firecrawl_cmd._drop_legacy_passthrough_all")

    with pytest.raises(RuntimeFailure, match="did not become healthy") as excinfo:
        firecrawl_cmd.up(config_path=with_coder)

    assert excinfo.value.exit_code == 2
    resolve_spy.assert_not_called()
    wire_spy.assert_not_called()
    state = firecrawl_cmd.read_state(cfg)
    assert state["images"] == original_images  # pinned for retry
    assert state["degraded"] is True


def test_up_partial_compose_falls_back_to_full_resolve_with_warn(
    with_coder: Path, cfg: AgentsConfig, mocker: Any, vm_fs_mocks: dict[str, Any]
) -> None:
    """Some-but-not-all firecrawl services in compose → mixed pins would
    be incoherent, so ALL roles re-resolve upstream, with a warning
    explaining why.
    """
    mocker.patch("agx_cli.compose_runner.up", return_value=_ok())
    in_vm_spy = mocker.patch("agx_cli.mp.exec_in_vm", side_effect=_firecrawl_runner(vm_fs_mocks))
    firecrawl_cmd.up(config_path=with_coder)
    firecrawl_cmd.clear_state(cfg)

    doc = compose.read_compose_doc(cfg)
    del doc["services"]["firecrawl-redis"]
    compose.write_compose_atomically(cfg, doc)
    pull_count_before = sum(
        1 for c in in_vm_spy.call_args_list if c.args[1:3] == ("docker", "pull")
    )
    warn_spy = mocker.spy(firecrawl_cmd.ui, "warn")

    payload = firecrawl_cmd.up(config_path=with_coder)

    assert payload["running"] is True
    pull_count_after = sum(1 for c in in_vm_spy.call_args_list if c.args[1:3] == ("docker", "pull"))
    assert pull_count_after - pull_count_before == 5  # all roles, not just the missing one
    warnings = [c.args[0] for c in warn_spy.call_args_list]
    assert any("could not be reconstructed" in w and "firecrawl-redis" in w for w in warnings)


@pytest.mark.parametrize(
    "bad_api_image",
    [
        # Off-allowlist repo — role match against FLOATING_REFS fails,
        # so nothing gets laundered back through the state file.
        "evil.example/miner@sha256:" + "f" * 64,
        # Allowlisted repo, WRONG role: redis' digest under firecrawl-api.
        "redis@sha256:" + "d" * 64,
        # Right repo, malformed digest (not 64 hex chars).
        "ghcr.io/firecrawl/firecrawl@sha256:deadbeef",
        # Right repo, floating tag instead of a digest pin.
        "ghcr.io/firecrawl/firecrawl:linux-amd64",
    ],
)
def test_up_reconstruction_falls_back_on_unusable_api_pin(
    bad_api_image: str,
    with_coder: Path,
    cfg: AgentsConfig,
    mocker: Any,
    vm_fs_mocks: dict[str, Any],
) -> None:
    """A pin that is off-allowlist, role-mismatched (e.g. firecrawl-api
    carrying redis' digest), malformed, or floating cannot be trusted —
    mixed/misassigned pins would be incoherent, so ALL roles re-resolve
    upstream with a warning (consistent with the partial-compose path).
    """
    mocker.patch("agx_cli.compose_runner.up", return_value=_ok())
    in_vm_spy = mocker.patch("agx_cli.mp.exec_in_vm", side_effect=_firecrawl_runner(vm_fs_mocks))
    firecrawl_cmd.up(config_path=with_coder)
    firecrawl_cmd.clear_state(cfg)

    doc = compose.read_compose_doc(cfg)
    doc["services"]["firecrawl-api"]["image"] = bad_api_image
    compose.write_compose_atomically(cfg, doc)
    pull_count_before = sum(
        1 for c in in_vm_spy.call_args_list if c.args[1:3] == ("docker", "pull")
    )
    warn_spy = mocker.spy(firecrawl_cmd.ui, "warn")

    payload = firecrawl_cmd.up(config_path=with_coder)

    assert payload["running"] is True
    pull_count_after = sum(1 for c in in_vm_spy.call_args_list if c.args[1:3] == ("docker", "pull"))
    assert pull_count_after - pull_count_before == 5  # full re-resolve, every role
    warnings = [c.args[0] for c in warn_spy.call_args_list]
    assert any("could not be reconstructed" in w and "firecrawl-api" in w for w in warnings)
    # The re-resolve replaced the bad pin with a clean upstream digest.
    assert firecrawl_cmd.read_state(cfg)["images"]["api"].startswith(
        "ghcr.io/firecrawl/firecrawl@sha256:"
    )


def test_up_reconstruction_propagates_compose_read_failure(
    with_coder: Path, cfg: AgentsConfig, mocker: Any, vm_fs_mocks: dict[str, Any]
) -> None:
    """A transient compose read failure (multipass transfer error in
    --data-dir-in-vm mode) must FAIL the command, not be mistaken for
    "no compose = first install" — that misread would re-resolve all
    floating tags, the exact unintended-upgrade trap reconstruction
    exists to prevent.
    """
    from agx_cli.errors import RuntimeFailure

    mocker.patch("agx_cli.compose_runner.up", return_value=_ok())
    mocker.patch("agx_cli.mp.exec_in_vm", side_effect=_firecrawl_runner(vm_fs_mocks))
    firecrawl_cmd.up(config_path=with_coder)
    firecrawl_cmd.clear_state(cfg)

    resolve_spy = mocker.patch("agx_cli.firecrawl_cmd._resolve_digests")
    mocker.patch(
        "agx_cli.compose.read_compose_doc",
        side_effect=RuntimeFailure("multipass transfer failed: ssh timeout"),
    )

    with pytest.raises(RuntimeFailure, match="transfer failed"):
        firecrawl_cmd.up(config_path=with_coder)

    resolve_spy.assert_not_called()  # no unintended upgrade
    assert firecrawl_cmd.read_state(cfg) == {}  # nothing half-written


def test_up_emit_false_suppresses_stdout_object(
    with_coder: Path, cfg: AgentsConfig, mocker: Any, vm_fs_mocks: dict[str, Any]
) -> None:
    """vm rebuild embeds `firecrawl up` and owns its command's single
    stdout object — the final emit must be suppressible while the
    payload is still returned.
    """
    mocker.patch("agx_cli.compose_runner.up", return_value=_ok())
    mocker.patch("agx_cli.mp.exec_in_vm", side_effect=_firecrawl_runner(vm_fs_mocks))
    emit_spy = mocker.patch("agx_cli.ui.emit")

    payload = firecrawl_cmd.up(config_path=with_coder, emit=False)

    emit_spy.assert_not_called()
    assert payload["running"] is True
    assert "coder" in payload["wired_agents"]


# ---------- up ordering + health gating ----------


def test_up_starts_stack_before_wiring_agents(
    with_coder: Path, cfg: AgentsConfig, mocker: Any, vm_fs_mocks: dict[str, Any]
) -> None:
    """compose up (and the health probe) must come BEFORE touching the
    agents' config — a failed up leaves their config.yaml alone.
    """
    order: list[str] = []

    def tracked_up(*a: Any, **k: Any) -> MpResult:
        order.append("up")
        return _ok()

    mocker.patch("agx_cli.compose_runner.up", side_effect=tracked_up)
    mocker.patch(
        "agx_cli.firecrawl_cmd._drop_legacy_passthrough_all",
        side_effect=lambda *a, **k: order.append("wire"),
    )
    mocker.patch("agx_cli.mp.exec_in_vm", side_effect=_firecrawl_runner(vm_fs_mocks))

    firecrawl_cmd.up(config_path=with_coder)

    assert order == ["up", "wire"]


def test_up_failed_compose_up_raises_exit2_and_wires_nothing(
    with_coder: Path, cfg: AgentsConfig, mocker: Any, vm_fs_mocks: dict[str, Any]
) -> None:
    """A failed `compose up` must RAISE RuntimeFailure (exit 2 per the
    documented exit-code contract — shell scripts must not sail past a
    stack that never started), wire no agents, emit no payload (the
    error handler emits the single JSON error object), and keep the
    resolved digests in state (flagged degraded) so a retry doesn't
    re-resolve floating tags — the unintended-upgrade trap.
    """
    from agx_cli.errors import RuntimeFailure

    mocker.patch(
        "agx_cli.compose_runner.up",
        side_effect=RuntimeFailure("compose up failed (exit 1)"),
    )
    wire_spy = mocker.patch("agx_cli.firecrawl_cmd._drop_legacy_passthrough_all")
    mocker.patch("agx_cli.mp.exec_in_vm", side_effect=_firecrawl_runner(vm_fs_mocks))
    emit_spy = mocker.spy(firecrawl_cmd.ui, "emit")

    with pytest.raises(RuntimeFailure, match="firecrawl did not start") as excinfo:
        firecrawl_cmd.up(config_path=with_coder)

    assert excinfo.value.exit_code == 2
    # Full recovery guidance travels in the exception message.
    assert "compose up failed" in str(excinfo.value)
    assert "re-run `agx firecrawl up`" in str(excinfo.value)
    # One-JSON-object stdout contract: no payload emitted alongside the
    # raise — ui.handle_cli_errors emits the single error object.
    emit_spy.assert_not_called()
    wire_spy.assert_not_called()
    doc = hermes_config.load(hermes_config.config_path(cfg, "coder"))
    passthrough = (doc.get("terminal") or {}).get("env_passthrough") or []
    assert "FIRECRAWL_API_KEY" not in passthrough
    # Digests are pinned for retry, but flagged degraded.
    state = firecrawl_cmd.read_state(cfg)
    assert "images" in state
    assert state["degraded"] is True


def test_up_unhealthy_probe_raises_and_wires_nothing(
    with_coder: Path, cfg: AgentsConfig, mocker: Any, vm_fs_mocks: dict[str, Any]
) -> None:
    """`up -d` exiting 0 is NOT success — the api fragment has no
    healthcheck and `up -d` doesn't wait on health anyway. Only a
    passing probe earns running:True + wiring; a timed-out probe raises.
    """
    from agx_cli.errors import RuntimeFailure

    mocker.patch("agx_cli.compose_runner.up", return_value=_ok())
    mocker.patch("agx_cli.firecrawl_cmd._wait_api_healthy", return_value=False)
    wire_spy = mocker.patch("agx_cli.firecrawl_cmd._drop_legacy_passthrough_all")
    mocker.patch("agx_cli.mp.exec_in_vm", side_effect=_firecrawl_runner(vm_fs_mocks))

    with pytest.raises(RuntimeFailure, match="did not become healthy") as excinfo:
        firecrawl_cmd.up(config_path=with_coder)

    assert excinfo.value.exit_code == 2
    wire_spy.assert_not_called()
    assert firecrawl_cmd.read_state(cfg)["degraded"] is True


def test_up_retry_after_failure_reuses_digests_and_clears_degraded(
    with_coder: Path, cfg: AgentsConfig, mocker: Any, vm_fs_mocks: dict[str, Any]
) -> None:
    """The recovery path: first up fails (degraded state written with
    the pinned digests), the retry succeeds WITHOUT re-pulling floating
    tags and clears the degraded flag.
    """
    from agx_cli.errors import RuntimeFailure

    in_vm_spy = mocker.patch("agx_cli.mp.exec_in_vm", side_effect=_firecrawl_runner(vm_fs_mocks))
    mocker.patch(
        "agx_cli.compose_runner.up",
        side_effect=RuntimeFailure("compose up failed"),
    )
    with pytest.raises(RuntimeFailure, match="firecrawl did not start"):
        firecrawl_cmd.up(config_path=with_coder)
    pull_count_before = sum(
        1 for c in in_vm_spy.call_args_list if c.args[1:3] == ("docker", "pull")
    )

    mocker.patch("agx_cli.compose_runner.up", return_value=_ok())
    second = firecrawl_cmd.up(config_path=with_coder)
    assert second["running"] is True

    pull_count_after = sum(1 for c in in_vm_spy.call_args_list if c.args[1:3] == ("docker", "pull"))
    assert pull_count_after == pull_count_before  # no re-resolution
    state = firecrawl_cmd.read_state(cfg)
    assert "degraded" not in state
    assert "coder" in second["wired_agents"]


def test_up_success_commit_aborts_when_destroy_interleaves(
    with_coder: Path, cfg: AgentsConfig, mocker: Any, vm_fs_mocks: dict[str, Any]
) -> None:
    """The up/probe window runs lock-free — a concurrent
    `firecrawl destroy` can tear the stack down after the health check
    passes. Committing the stale local state would resurrect the state
    file and wire agents to a nonexistent stack; the success commit must
    revalidate under the lock and abort instead.
    """
    from agx_cli.errors import RuntimeFailure

    def destroy_during_up(*a: Any, **k: Any) -> MpResult:
        # What `firecrawl destroy` leaves behind: no state file, no
        # firecrawl compose services.
        firecrawl_cmd.clear_state(cfg)
        doc = compose.read_compose_doc(cfg)
        services = doc.get("services") or {}
        for svc in [s for s in services if s.startswith(FIRECRAWL_SERVICE_PREFIX)]:
            del services[svc]
        compose.write_compose_atomically(cfg, doc)
        return _ok()

    mocker.patch("agx_cli.compose_runner.up", side_effect=destroy_during_up)
    wire_spy = mocker.patch("agx_cli.firecrawl_cmd._drop_legacy_passthrough_all")
    mocker.patch("agx_cli.mp.exec_in_vm", side_effect=_firecrawl_runner(vm_fs_mocks))

    with pytest.raises(RuntimeFailure, match="concurrent command tore") as excinfo:
        firecrawl_cmd.up(config_path=with_coder)

    assert excinfo.value.exit_code == 2
    wire_spy.assert_not_called()
    # State file NOT resurrected — the destroy's outcome stands.
    assert firecrawl_cmd.read_state(cfg) == {}
    doc = hermes_config.load(hermes_config.config_path(cfg, "coder"))
    passthrough = (doc.get("terminal") or {}).get("env_passthrough") or []
    assert "FIRECRAWL_API_KEY" not in passthrough


def test_up_success_commit_keeps_concurrent_repin(
    with_coder: Path, cfg: AgentsConfig, mocker: Any, vm_fs_mocks: dict[str, Any]
) -> None:
    """A concurrent `firecrawl up --upgrade` can re-resolve the digest
    pins during our lock-free window. The success commit must prefer the
    CURRENT (newer) state file's pins instead of clobbering them with
    our stale in-memory copy — wiring still proceeds (the stack is
    healthy and installed, just on newer pins).
    """
    newer_images = {
        "api": "ghcr.io/firecrawl/firecrawl@sha256:" + "9" * 64,
        "playwright": "ghcr.io/firecrawl/playwright-service@sha256:" + "9" * 64,
        "postgres": "ghcr.io/firecrawl/nuq-postgres@sha256:" + "9" * 64,
        "redis": "redis@sha256:" + "9" * 64,
        "rabbitmq": "rabbitmq@sha256:" + "9" * 64,
    }

    def repin_during_up(*a: Any, **k: Any) -> MpResult:
        firecrawl_cmd.write_state(
            cfg, {"images": newer_images, "api_url": "http://firecrawl-api:3002"}
        )
        return _ok()

    mocker.patch("agx_cli.compose_runner.up", side_effect=repin_during_up)
    mocker.patch("agx_cli.mp.exec_in_vm", side_effect=_firecrawl_runner(vm_fs_mocks))

    payload = firecrawl_cmd.up(config_path=with_coder)

    assert payload["running"] is True
    # The concurrent run's pins won — reported AND on disk.
    assert payload["images"] == newer_images
    assert firecrawl_cmd.read_state(cfg)["images"] == newer_images
    # Wiring still happened (healthy, installed stack).
    assert "coder" in payload["wired_agents"]


def test_wait_api_healthy_polls_until_healthy(cfg: AgentsConfig, mocker: Any) -> None:
    probe = mocker.patch(
        "agx_cli.firecrawl_cmd._api_health",
        side_effect=["unknown", "unhealthy", "healthy"],
    )
    assert firecrawl_cmd._wait_api_healthy(cfg, timeout_s=5.0, interval_s=0.0) is True
    assert probe.call_count == 3


def test_wait_api_healthy_gives_up_after_window(cfg: AgentsConfig, mocker: Any) -> None:
    mocker.patch("agx_cli.firecrawl_cmd._api_health", return_value="unhealthy")
    assert firecrawl_cmd._wait_api_healthy(cfg, timeout_s=0.05, interval_s=0.01) is False


# ---------- down ----------


def test_down_records_the_stop_and_up_clears_it(
    with_coder: Path, cfg: AgentsConfig, mocker: Any, vm_fs_mocks: dict[str, Any]
) -> None:
    """doctor's firecrawl_running check tells a deliberate `down` from a
    stack lost in a VM migration by this flag (the agents stay wired:
    their container env still carries the settings)."""
    mocker.patch("agx_cli.compose_runner.up", return_value=_ok())
    mocker.patch("agx_cli.compose_runner.stop", return_value=_ok())
    mocker.patch("agx_cli.compose_runner.rm", return_value=_ok())
    mocker.patch("agx_cli.mp.exec_in_vm", side_effect=_firecrawl_runner(vm_fs_mocks))

    firecrawl_cmd.up(config_path=with_coder)
    _seed_legacy_passthrough(cfg)
    firecrawl_cmd.down(config_path=with_coder)

    assert firecrawl_cmd.read_state(cfg)["stopped"] is True
    assert _passthrough(cfg) == ["GITHUB_TOKEN"]
    assert "coder" in firecrawl_cmd._list_wired_agents(cfg)

    firecrawl_cmd.up(config_path=with_coder)
    assert "stopped" not in firecrawl_cmd.read_state(cfg)


def test_list_wired_agents_empty_without_project_key(with_coder: Path, cfg: AgentsConfig) -> None:
    """Fragments always interpolate the firecrawl env; without a key in
    the project .env (never up, or destroyed) nothing is wired."""
    assert firecrawl_cmd._list_wired_agents(cfg) == []


def test_down_keeps_compose_entries(
    with_coder: Path, cfg: AgentsConfig, mocker: Any, vm_fs_mocks: dict[str, Any]
) -> None:
    """`down` is reversible — compose entries stay so a subsequent
    `up` can bring the same digests back without re-resolving.
    """
    mocker.patch("agx_cli.compose_runner.up", return_value=_ok())
    mocker.patch("agx_cli.compose_runner.stop", return_value=_ok())
    mocker.patch("agx_cli.compose_runner.rm", return_value=_ok())
    mocker.patch("agx_cli.mp.exec_in_vm", side_effect=_firecrawl_runner(vm_fs_mocks))

    firecrawl_cmd.up(config_path=with_coder)
    firecrawl_cmd.down(config_path=with_coder)

    doc = compose.read_compose_doc(cfg)
    services = doc.get("services") or {}
    assert any(s.startswith(FIRECRAWL_SERVICE_PREFIX) for s in services)
    # State file still present (digests preserved for next up).
    assert "images" in firecrawl_cmd.read_state(cfg)


def test_down_refuses_when_not_installed(saved_config: Path) -> None:
    with pytest.raises(UserError, match="not installed"):
        firecrawl_cmd.down(config_path=saved_config)


# ---------- destroy ----------


def test_destroy_strips_everything(
    with_coder: Path, cfg: AgentsConfig, mocker: Any, vm_fs_mocks: dict[str, Any]
) -> None:
    mocker.patch("agx_cli.compose_runner.up", return_value=_ok())
    mocker.patch("agx_cli.compose_runner.stop", return_value=_ok())
    mocker.patch("agx_cli.compose_runner.rm", return_value=_ok())
    mocker.patch("agx_cli.mp.exec_in_vm", side_effect=_firecrawl_runner(vm_fs_mocks))

    firecrawl_cmd.up(config_path=with_coder)
    firecrawl_cmd.destroy(yes=True, config_path=with_coder)

    doc = compose.read_compose_doc(cfg)
    services = doc.get("services") or {}
    assert not any(s.startswith(FIRECRAWL_SERVICE_PREFIX) for s in services)
    assert firecrawl_cmd.read_state(cfg) == {}

    env_text = (cfg.paths.host_data_dir / ".env").read_text(encoding="utf-8")
    assert "FIRECRAWL_API_KEY" not in env_text
    assert "FIRECRAWL_API_URL" not in env_text
    assert "FIRECRAWL_BULL_AUTH_KEY" not in env_text


def test_destroy_aborts_without_yes(
    with_coder: Path, cfg: AgentsConfig, mocker: Any, vm_fs_mocks: dict[str, Any]
) -> None:
    mocker.patch("agx_cli.compose_runner.up", return_value=_ok())
    mocker.patch("agx_cli.mp.exec_in_vm", side_effect=_firecrawl_runner(vm_fs_mocks))
    mocker.patch("agx_cli.ui.confirm", return_value=False)
    firecrawl_cmd.up(config_path=with_coder)

    with pytest.raises(UserError, match="aborted by user"):
        firecrawl_cmd.destroy(yes=False, config_path=with_coder)


# ---------- agx create auto-wiring ----------


def test_agent_created_after_up_is_wired_without_passthrough(
    saved_config: Path, cfg: AgentsConfig, mocker: Any, vm_fs_mocks: dict[str, Any]
) -> None:
    """A Hermes agent created AFTER `firecrawl up` gets the settings from
    its fragment's env interpolation; create writes no passthrough."""
    mocker.patch("agx_cli.compose_runner.up", return_value=_ok())
    mocker.patch("agx_cli.mp.exec_in_vm", side_effect=_firecrawl_runner(vm_fs_mocks))

    firecrawl_cmd.up(config_path=saved_config)
    create(name="newbie", agent_type="hermes", config_path=saved_config)

    assert "newbie" in firecrawl_cmd._list_wired_agents(cfg)
    assert not any(k.startswith("FIRECRAWL_") for k in _passthrough(cfg, "newbie"))


def test_agents_create_skips_wiring_when_firecrawl_is_down(
    saved_config: Path, cfg: AgentsConfig, mocker: Any, vm_fs_mocks: dict[str, Any]
) -> None:
    """No firecrawl installed → no passthrough wired (clean baseline)."""
    mocker.patch("agx_cli.compose_runner.up", return_value=_ok())
    create(name="solo", agent_type="hermes", config_path=saved_config)

    config_path_file = hermes_config.config_path(cfg, "solo")
    if config_path_file.exists():
        doc = hermes_config.load(config_path_file)
        passthrough = (doc.get("terminal") or {}).get("env_passthrough") or []
        assert "FIRECRAWL_API_KEY" not in passthrough


# ---------- compose fragment shape ----------


def test_firecrawl_fragments_use_only_digest_pinned_images() -> None:
    """The compose fragments must never reference a floating tag —
    every image must be ``<repo>@sha256:…``. Reflects the toolkit's
    locked "no :latest outside canary" rule.
    """
    digest_images = {
        "api": DIGEST_FOR["ghcr.io/firecrawl/firecrawl:linux-amd64"],
        "playwright": DIGEST_FOR["ghcr.io/firecrawl/playwright-service:latest"],
        "postgres": DIGEST_FOR["ghcr.io/firecrawl/nuq-postgres:latest"],
        "redis": DIGEST_FOR["redis:alpine"],
        "rabbitmq": DIGEST_FOR["rabbitmq:3-management"],
    }
    fragments = compose.firecrawl_service_fragments(images=digest_images)
    for svc_name, fragment in fragments.items():
        assert "@sha256:" in fragment["image"], f"{svc_name} not digest-pinned"


def test_firecrawl_postgres_bind_mounts_data_dir() -> None:
    """Postgres data must live on the host-mount (covered by duplicity)
    via a bind mount, NOT a docker-managed volume.
    """
    digest_images = {
        "api": DIGEST_FOR["ghcr.io/firecrawl/firecrawl:linux-amd64"],
        "playwright": DIGEST_FOR["ghcr.io/firecrawl/playwright-service:latest"],
        "postgres": DIGEST_FOR["ghcr.io/firecrawl/nuq-postgres:latest"],
        "redis": DIGEST_FOR["redis:alpine"],
        "rabbitmq": DIGEST_FOR["rabbitmq:3-management"],
    }
    fragments = compose.firecrawl_service_fragments(images=digest_images)
    volumes = fragments["firecrawl-postgres"]["volumes"]
    assert any("./firecrawl/postgres" in v for v in volumes)


def test_firecrawl_api_not_exposed_on_host() -> None:
    """The api service must only `expose:` the internal port, never
    publish it via `ports:`. Reach it from sibling containers via the
    docker network.
    """
    digest_images = {
        "api": DIGEST_FOR["ghcr.io/firecrawl/firecrawl:linux-amd64"],
        "playwright": DIGEST_FOR["ghcr.io/firecrawl/playwright-service:latest"],
        "postgres": DIGEST_FOR["ghcr.io/firecrawl/nuq-postgres:latest"],
        "redis": DIGEST_FOR["redis:alpine"],
        "rabbitmq": DIGEST_FOR["rabbitmq:3-management"],
    }
    fragments = compose.firecrawl_service_fragments(images=digest_images)
    api = fragments["firecrawl-api"]
    assert "ports" not in api
    assert "3002" in api["expose"]


# ---------- status ----------


def test_status_when_not_installed(saved_config: Path) -> None:
    info = firecrawl_cmd.status(config_path=saved_config)
    assert info["installed"] is False
    assert info["running"] is False


def test_status_reports_wired_agents(
    with_coder: Path, cfg: AgentsConfig, mocker: Any, vm_fs_mocks: dict[str, Any]
) -> None:
    mocker.patch("agx_cli.compose_runner.up", return_value=_ok())
    mocker.patch("agx_cli.compose_runner.ps", return_value=_ok(""))
    mocker.patch("agx_cli.mp.exec_in_vm", side_effect=_firecrawl_runner(vm_fs_mocks))

    firecrawl_cmd.up(config_path=with_coder)
    info = firecrawl_cmd.status(config_path=with_coder)
    assert info["installed"] is True
    assert "coder" in info["wired_agents"]


def test_status_includes_containers_and_api_health(
    with_coder: Path, cfg: AgentsConfig, mocker: Any, vm_fs_mocks: dict[str, Any]
) -> None:
    """The richer status surface should include per-container state +
    api health, even when the simulator returns generic ok for
    docker stats / nc probes.
    """
    mocker.patch("agx_cli.compose_runner.up", return_value=_ok())
    mocker.patch("agx_cli.compose_runner.ps", return_value=_ok(""))
    mocker.patch("agx_cli.mp.exec_in_vm", side_effect=_firecrawl_runner(vm_fs_mocks))

    firecrawl_cmd.up(config_path=with_coder)
    info = firecrawl_cmd.status(config_path=with_coder)
    assert "containers" in info
    # All five firecrawl services accounted for, even if the simulator
    # returned no stats per-container (default `state: "absent"`).
    expected_services = {
        "firecrawl-api",
        "firecrawl-playwright",
        "firecrawl-redis",
        "firecrawl-rabbitmq",
        "firecrawl-postgres",
    }
    assert expected_services.issubset(info["containers"].keys())
    assert info["api_health"] in {"healthy", "unhealthy", "unknown"}
    assert "rate_limits" in info
    assert "queues" in info


def test_queue_stats_parses_rabbitmqctl_and_redis(cfg: AgentsConfig, mocker: Any) -> None:
    """Direct unit test of `_queue_stats` parsing logic — feed it
    realistic rabbitmqctl + redis-cli outputs and verify the dict
    shape.
    """

    # Live `rabbitmqctl list_queues --quiet` is TSV.
    rmq_output = (
        "extract.jobs\t0\t0\t0\t1\n"
        "nuq.queue_scrape.prefetch\t0\t0\t0\t0\n"
        "extract.dlq\t2\t1\t1\t1\n"
        "nuq.queue_crawl_finished.prefetch\t0\t0\t0\t0\n"
    )

    def runner(vm_name: str, *cmd: str, check: bool = True) -> MpResult:
        # `rabbitmqctl list_queues ...`
        if "rabbitmqctl" in cmd:
            return _ok(rmq_output)
        # `redis-cli LLEN bull:{<queue>}:<state>`
        if "redis-cli" in cmd and "LLEN" in cmd:
            key = cmd[-1]
            # Fixture: precrawlQueue has 5 completed jobs, others empty.
            if key == "bull:{precrawlQueue}:completed":
                return _ok("5\n")
            return _ok("0\n")
        # `redis-cli ZCARD ...` fallback path
        if "redis-cli" in cmd and "ZCARD" in cmd:
            return _ok("0\n")
        return _ok("")

    mocker.patch("agx_cli.mp.exec_in_vm", side_effect=runner)

    stats = firecrawl_cmd._queue_stats(cfg)

    # RabbitMQ: prefetch queues are filtered out of the human-relevant list.
    rmq_names = [q["name"] for q in stats["rabbitmq"]]
    assert "extract.jobs" in rmq_names
    assert "extract.dlq" in rmq_names
    assert all("prefetch" not in n for n in rmq_names)

    dlq = next(q for q in stats["rabbitmq"] if q["name"] == "extract.dlq")
    assert dlq == {
        "name": "extract.dlq",
        "total": 2,
        "pending": 1,
        "in_flight": 1,
        "consumers": 1,
    }

    # Bull: all four queues listed; precrawlQueue has completed=5.
    bull_names = [q["name"] for q in stats["bull"]]
    assert bull_names == [
        "precrawlQueue",
        "billingQueue",
        "generateLlmsTxtQueue",
        "deepResearchQueue",
    ]
    precrawl = next(q for q in stats["bull"] if q["name"] == "precrawlQueue")
    assert precrawl["completed"] == 5
    assert precrawl["active"] == 0


@pytest.mark.parametrize(
    "worst_mem_pct,expected_level",
    [
        (45.0, "ok"),
        (79.9, "ok"),
        (80.0, "warn"),
        (90.0, "warn"),
        (95.0, "critical"),
        (99.9, "critical"),
    ],
)
def test_saturation_classifies_worst_container(worst_mem_pct: float, expected_level: str) -> None:
    """The classifier picks the WORST container's mem_pct as the signal.
    Fixture: api gets the test value, others are intentionally lower.
    """
    containers = {
        "firecrawl-api": {"state": "running", "mem_pct": f"{worst_mem_pct}%"},
        "firecrawl-playwright": {"state": "running", "mem_pct": "10%"},
        "firecrawl-redis": {"state": "running", "mem_pct": "5%"},
    }
    sat = firecrawl_cmd._saturation(containers)
    assert sat["level"] == expected_level
    assert sat["worst_service"] == "firecrawl-api"
    assert sat["worst_mem_pct"] == worst_mem_pct


def test_saturation_handles_missing_mem_pct() -> None:
    """Containers with no mem_pct field (e.g. simulator returning bare
    state) shouldn't crash the classifier — they get treated as 0.
    """
    containers = {"firecrawl-api": {"state": "absent"}}
    sat = firecrawl_cmd._saturation(containers)
    assert sat["level"] == "unknown"


def test_queue_stats_handles_rabbitmq_unavailable(cfg: AgentsConfig, mocker: Any) -> None:
    """If rabbitmqctl can't be exec'd (container down, image lacks the
    tool, etc.), we still return a well-formed dict with empty
    rabbitmq list and best-effort Bull stats.
    """

    def runner(vm_name: str, *cmd: str, check: bool = True) -> MpResult:
        if "rabbitmqctl" in cmd:
            return MpResult(stdout="", stderr="not running", returncode=1)
        if "redis-cli" in cmd:
            return _ok("0\n")
        return _ok("")

    mocker.patch("agx_cli.mp.exec_in_vm", side_effect=runner)
    stats = firecrawl_cmd._queue_stats(cfg)
    assert stats["rabbitmq"] == []
    # Bull still gets a slot per queue even when redis returns 0.
    assert len(stats["bull"]) == 4


# ---------- progress narration ----------


def test_up_narrates_pulls_compose_up_and_health_wait(
    with_coder: Path, cfg: AgentsConfig, mocker: Any, vm_fs_mocks: dict[str, Any]
) -> None:
    """First `firecrawl up` runs five multi-GB pulls plus a bounded
    health probe — each stage gets an always-on progress line so the
    terminal never reads as hung."""
    mocker.patch("agx_cli.compose_runner.up", return_value=_ok())
    mocker.patch("agx_cli.mp.exec_in_vm", side_effect=_firecrawl_runner(vm_fs_mocks))
    spy = mocker.spy(firecrawl_cmd.ui, "progress")

    firecrawl_cmd.up(config_path=with_coder)

    lines = [c.args[0] for c in spy.call_args_list]
    # One numbered pull line per image role.
    for i in range(1, 6):
        assert any(ln.startswith(f"[{i}/5] pulling") for ln in lines), f"no [{i}/5] pull line"
    assert any("starting firecrawl stack" in ln for ln in lines)
    assert any("waiting for firecrawl-api" in ln and "60s" in ln for ln in lines)


def test_up_reuses_pins_without_pull_narration(
    with_coder: Path, cfg: AgentsConfig, mocker: Any, vm_fs_mocks: dict[str, Any]
) -> None:
    """Re-running `up` with pins on file resolves nothing — no pull
    narration should promise work that won't happen."""
    mocker.patch("agx_cli.compose_runner.up", return_value=_ok())
    mocker.patch("agx_cli.mp.exec_in_vm", side_effect=_firecrawl_runner(vm_fs_mocks))
    firecrawl_cmd.up(config_path=with_coder)

    spy = mocker.spy(firecrawl_cmd.ui, "progress")
    firecrawl_cmd.up(config_path=with_coder)
    assert not any("pulling" in c.args[0] for c in spy.call_args_list)
