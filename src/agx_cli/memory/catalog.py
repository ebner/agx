"""Install a Hermes memory provider from the plugin catalog.

Hermes v0.22.0 (2026-10-14) moved every memory provider except the
unsupported ``retaindb``/``byterover`` out of the image into the plugin
catalog. Setting ``memory.provider`` only *selects* a provider; on a
current image ``hermes memory status`` then reports ``Plugin: NOT
installed`` and the agent runs on built-in memory alone, while the
toolkit claimed the backend was enabled.

:func:`ensure_installed` closes that gap: it leaves an image-bundled
provider (older images) alone, skips one already installed in the
HERMES_HOME, and otherwise runs ``hermes plugins install <name>
--yes-deps --enable`` in the container as the runtime user. The plugin
code lands in ``$HERMES_HOME/plugins/<name>`` and its Python
dependencies under ``$HERMES_HOME/installs/`` — both on the bind mount,
so they survive recreates (verified on v0.23.4).

Catalog providers are community-tier code that runs INSIDE the agent
process, with access to everything the agent can read (credentials,
platform sessions). Installing one is a trust decision, so it is
confirmed (``--yes`` skips the prompt). The catalog pins each entry to
a commit SHA, so what gets installed is the reviewed revision.

Only holographic is installed this way: its catalog plugin still reads
the ``plugins.hermes-memory-store`` block agx writes. The catalog mem0
and openviking plugins read different settings (``$HERMES_HOME/mem0.json``
+ ``MEM0_*``, defaulting to Mem0's cloud "platform" mode; and
``memory.openviking.*`` + ``OPENVIKING_*``), so agx's wiring for them
only fits the bundled plugins of images before v0.22.0 —
:func:`require_bundled` refuses rather than installing a provider that
would ignore its configuration.
"""

from __future__ import annotations

import json
import re

from agx_cli import compose_runner, hermes_config, mp, ui
from agx_cli.agents_cmd import service_name
from agx_cli.config import AgentsConfig
from agx_cli.errors import RuntimeFailure, UserError
from agx_cli.ops import _compose_exec_in_vm_argv

BUNDLED_DIR = "/opt/hermes/plugins/memory"
CATALOG_DIR = "/opt/hermes/plugin-catalog"
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


def _exec(cfg: AgentsConfig, svc: str, profile: str | None, *cmd: str) -> mp.MpResult:
    env = {"HERMES_HOME": hermes_config.profile_home(profile)} if profile else None
    argv = _compose_exec_in_vm_argv(cfg, svc, *cmd, no_tty=True, env=env)
    return mp.exec_in_vm(cfg.vm.name, *argv, check=False)


def plugin_state(
    cfg: AgentsConfig, agent_name: str, plugin: str, profile: str | None = None
) -> str:
    """``bundled`` | ``installed`` | ``missing`` | ``unknown`` (probe failed,
    e.g. the container is down)."""
    if not _NAME_RE.match(plugin):
        raise UserError(f"invalid plugin name {plugin!r}")
    home = hermes_config.profile_home(profile)
    script = (
        f"if [ -d {BUNDLED_DIR}/{plugin} ]; then echo bundled; "
        f"elif [ -d {home}/plugins/{plugin} ]; then echo installed; "
        "else echo missing; fi"
    )
    result = _exec(cfg, service_name(agent_name, "hermes"), None, "sh", "-c", script)
    answer = result.stdout.strip().splitlines()[-1:] if result.returncode == 0 else []
    return answer[0] if answer and answer[0] in ("bundled", "installed", "missing") else "unknown"


def catalog_pin(cfg: AgentsConfig, agent_name: str, plugin: str) -> tuple[str, str] | None:
    """``(repo, sha)`` the image's plugin catalog pins ``plugin`` to, or
    None when the entry can't be read — shown in the install prompt so
    the trust decision names exactly what gets installed."""
    if not _NAME_RE.match(plugin):
        raise UserError(f"invalid plugin name {plugin!r}")
    result = _exec(
        cfg,
        service_name(agent_name, "hermes"),
        None,
        "sh",
        "-c",
        f"grep -E '^(repo|sha):' {CATALOG_DIR}/{plugin}.yaml",
    )
    fields: dict[str, str] = {}
    for line in result.stdout.splitlines() if result.returncode == 0 else []:
        key, _, value = line.partition(":")
        # Container-supplied text, shown in the host's trust prompt.
        fields[key.strip()] = ui.sanitize_terminal(value.strip().strip("'\""), keep_sgr=False)
    repo, sha = fields.get("repo", ""), fields.get("sha", "")
    return (repo, sha) if repo and sha else None


def plugin_enabled(
    cfg: AgentsConfig, agent_name: str, plugin: str, profile: str | None = None
) -> bool | None:
    """Status from ``hermes plugins list --json``: True/False, or None when
    the plugin isn't listed or the listing can't be read."""
    result = _exec(
        cfg, service_name(agent_name, "hermes"), profile, "hermes", "plugins", "list", "--json"
    )
    try:
        rows = json.loads(result.stdout) if result.returncode == 0 else None
    except ValueError:
        rows = None
    for row in rows if isinstance(rows, list) else []:
        if isinstance(row, dict) and row.get("name") == plugin:
            return row.get("status") == "enabled"
    return None


def _ensure_enabled(cfg: AgentsConfig, agent_name: str, plugin: str, profile: str | None) -> None:
    """An installed catalog plugin may be disabled (installed with
    ``--no-enable``, or disabled since): enable it, then verify."""
    if plugin_enabled(cfg, agent_name, plugin, profile):
        return
    svc = service_name(agent_name, "hermes")
    result = _exec(
        cfg, svc, profile, "hermes", "plugins", "enable", plugin, "--no-allow-tool-override"
    )
    status = plugin_enabled(cfg, agent_name, plugin, profile)
    if status is None and result.returncode == 0:
        # Not in the listing (format change?) but the enable succeeded.
        ui.warn(f"could not confirm that memory plugin {plugin!r} is enabled in {svc}")
        return
    if not status:
        raise RuntimeFailure(
            f"memory plugin {plugin!r} is installed in {svc} but could not be enabled "
            f"(exit {result.returncode}):\n{_tail(result)}"
        )


def _tail(result: mp.MpResult) -> str:
    text = "\n".join((result.stdout + result.stderr).strip().splitlines()[-8:])
    return ui.sanitize_terminal(ui.redact_secrets(text), keep_sgr=False)


def ensure_installed(
    cfg: AgentsConfig, agent_name: str, plugin: str, profile: str | None = None
) -> str:
    """Make ``plugin`` loadable for the agent (profile). Returns the state
    found (``bundled`` / ``installed``) or ``installed-now``."""
    svc = service_name(agent_name, "hermes")
    # The probe and the install exec into the container: make sure it exists.
    compose_runner.up(cfg, svc)
    state = plugin_state(cfg, agent_name, plugin, profile)
    if state == "bundled":
        return state
    if state == "installed":
        _ensure_enabled(cfg, agent_name, plugin, profile)
        return state
    if state == "unknown":
        raise RuntimeFailure(
            f"could not check whether memory plugin {plugin!r} is installed in {svc} "
            f"— is the container running? (`agx logs {agent_name}`)"
        )
    target = agent_name if profile is None else f"{agent_name} (profile {profile!r})"
    pin = catalog_pin(cfg, agent_name, plugin)
    source = f" ({pin[0]} @ {pin[1][:12]})" if pin else ""
    if not ui.confirm(
        f"Install the community memory plugin {plugin!r}{source} from the Hermes plugin "
        f"catalog into {target}? It runs inside the agent process with access to the "
        "agent's data and credentials.",
        default=False,
    ):
        raise UserError(f"memory plugin {plugin!r} not installed; nothing changed")
    ui.info(f"installing memory plugin {plugin!r} in {svc} (resolves Python deps)...")
    result = _exec(
        cfg, svc, profile, "hermes", "plugins", "install", plugin, "--yes-deps", "--enable"
    )
    if result.returncode != 0 or plugin_state(cfg, agent_name, plugin, profile) != "installed":
        raise RuntimeFailure(
            f"`hermes plugins install {plugin}` failed in {svc} "
            f"(exit {result.returncode}):\n{_tail(result)}"
        )
    _ensure_enabled(cfg, agent_name, plugin, profile)
    return "installed-now"


def require_bundled(
    cfg: AgentsConfig, agent_name: str, plugin: str, profile: str | None = None
) -> None:
    """Refuse unless the image bundles ``plugin`` (Hermes < v0.22.0): agx's
    config for it doesn't match the catalog plugin's settings."""
    compose_runner.up(cfg, service_name(agent_name, "hermes"))
    state = plugin_state(cfg, agent_name, plugin, profile)
    if state == "bundled":
        return
    if state == "unknown":
        raise RuntimeFailure(
            f"could not check for the {plugin!r} memory plugin in {agent_name!r} "
            f"— is the container running? (`agx logs {agent_name}`)"
        )
    raise UserError(
        f"agx can't wire {plugin!r} on this image: Hermes v0.22.0+ ships it as a catalog "
        "plugin that reads its own settings, not the config agx writes. Configure it in "
        f"the agent instead (`agx exec {agent_name} -- hermes memory setup {plugin}`), "
        "or use `agx memory enable holographic`."
    )
