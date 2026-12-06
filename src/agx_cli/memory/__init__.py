"""Memory backend plugins for Hermes agents.

The toolkit exposes ``agx memory {enable,disable,status,list} ...`` as
a unified surface; per-backend logic lives in ``memory/<plugin>.py``.
Each plugin module implements three callables — :func:`enable`,
:func:`disable`, :func:`status` — and is registered by name in
:data:`PLUGINS`.

Tiers
-----

- **In-process** (``holographic``, ``mem0``): no sibling docker service.
  Enabling them is a config flip on the agent's ``config.yaml`` plus a
  restart. Mem0 also wires Ollama endpoints when configured.
- **Sibling-service** (``openviking``, ``hindsight``): adds a second
  compose service alongside the Hermes container, on the same docker
  network. The toolkit owns the lifecycle (image pinning, compose
  fragment, volume layout, .env entries).

Implementation contract for each plugin
---------------------------------------

The :class:`MemoryPlugin` protocol below documents the shape every
plugin must satisfy. The CLI dispatches through :func:`enable` /
:func:`disable` / :func:`status` here; those funnel into the registered
plugin module.

Common invariants
-----------------

- All mutations hold ``<data-dir>/.agents.lock`` via
  :func:`compose.acquire_lock`.
- Plugin state lives at ``<data-dir>/.memory-state/<agent>.json`` so it
  survives ``--data-dir-in-vm`` exports (under the host data dir, not the
  in-VM agent dir).
- Hermes ``config.yaml`` writes go through
  :func:`hermes_config.write_atomically` — dashboard-binding refusal +
  ``hermes config validate`` apply automatically.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Protocol

from agx_cli import compose, hermes_config, secretfile, ui
from agx_cli import config as cfg_mod
from agx_cli.agents_cmd import _detect_type_from_compose
from agx_cli.config import AgentsConfig
from agx_cli.errors import UserError


class MemoryPlugin(Protocol):
    """Surface every plugin module exposes.

    Implementations live in sibling modules (``memory/holographic.py``
    etc.) and the registry keys them by short name.
    """

    name: str

    def enable(
        self, cfg: AgentsConfig, agent_name: str, profile: str | None = None, **opts: Any
    ) -> dict[str, Any]: ...

    def disable(self, cfg: AgentsConfig, agent_name: str, profile: str | None = None) -> None: ...

    def status(
        self, cfg: AgentsConfig, agent_name: str, profile: str | None = None
    ) -> dict[str, Any]: ...


def state_path(cfg: AgentsConfig, agent_name: str, profile: str | None = None) -> Path:
    """Where the toolkit records which memory backend is enabled for an
    agent. Sits under the host data-dir so it works in both modes (the
    per-agent data dir doesn't exist on the host under ``--data-dir-in-vm``).
    Named profiles get their own record (``<agent>@<profile>.json``) —
    memory enablement is per-HERMES_HOME (GH #6 tier 2).
    """
    profile = hermes_config.normalize_profile(profile)
    stem = agent_name if profile is None else f"{agent_name}@{profile}"
    return cfg.paths.host_data_dir / ".memory-state" / f"{stem}.json"


def read_state(
    cfg: AgentsConfig, agent_name: str, profile: str | None = None
) -> dict[str, Any] | None:
    """The agent's record, or None. A corrupt record raises (fail closed):
    treating it as "nothing enabled" would let a second backend be enabled
    on top of the first, or a new Honcho workspace be minted."""
    return secretfile.read_private_json(state_path(cfg, agent_name, profile))


def write_state(
    cfg: AgentsConfig, agent_name: str, payload: dict[str, Any], profile: str | None = None
) -> None:
    """Atomic (temp + fsync + rename): a crash leaves the old or the new record."""
    secretfile.write_private_json(state_path(cfg, agent_name, profile), payload)


def clear_state(cfg: AgentsConfig, agent_name: str, profile: str | None = None) -> None:
    p = state_path(cfg, agent_name, profile)
    p.unlink(missing_ok=True)


def _honcho_owner(cfg: AgentsConfig, agent_name: str) -> str | None:
    """'honcho' when the agent is connected to Honcho or an enable/disable of
    it is pending (the registry and journals know even when the per-agent
    record doesn't yet)."""
    from agx_cli.memory import honcho

    found = honcho.entry_for(honcho.read_registry(cfg), agent_name)
    if (found and found[1].get("status") in ("pending", "enabled")) or honcho.memory_journals(
        cfg, agent_name
    ):
        return "honcho"
    return None


def _refuse_if_honcho_owns(cfg: AgentsConfig, agent_name: str, plugin_name: str) -> None:
    if plugin_name != "honcho" and _honcho_owner(cfg, agent_name):
        raise UserError(
            f"{agent_name!r} is connected to Honcho (or a change is pending); "
            f"`agx memory disable {agent_name}` first"
        )


def _require_hermes(cfg: AgentsConfig, agent_name: str) -> None:
    agent_type = _detect_type_from_compose(cfg, agent_name)
    if agent_type is None:
        raise UserError(f"agent {agent_name!r} not in compose")
    if agent_type != "hermes":
        raise UserError(
            f"agx memory only applies to Hermes agents — "
            f"{agent_name!r} is type {agent_type!r}. "
            "OpenClaw uses OpenViking via its own bundled memory layer."
        )


# ---------- registry ----------


def _load_plugins() -> dict[str, Any]:
    """Import plugin modules lazily to keep the package import cost flat
    and to let plugins fail-import without breaking the whole CLI.
    """
    from agx_cli.memory import holographic, honcho, mem0, openviking

    return {
        holographic.NAME: holographic,
        mem0.NAME: mem0,
        openviking.NAME: openviking,
        honcho.NAME: honcho,
    }


def list_plugins() -> list[dict[str, Any]]:
    plugins = _load_plugins()
    return [
        {
            "name": p.NAME,
            "tier": p.TIER,
            "summary": p.SUMMARY,
        }
        for p in plugins.values()
    ]


def _get_plugin(plugin_name: str) -> Any:
    plugins = _load_plugins()
    if plugin_name not in plugins:
        raise UserError(f"unknown memory plugin {plugin_name!r}; known: {sorted(plugins)}")
    return plugins[plugin_name]


# ---------- CLI entry points ----------


def enable(
    plugin_name: str,
    agent_name: str,
    *,
    profile: str | None = None,
    config_path: Path = cfg_mod.DEFAULT_CONFIG_PATH,
    **opts: Any,
) -> dict[str, Any]:
    cfg = cfg_mod.load(config_path)
    _require_hermes(cfg, agent_name)
    profile = hermes_config.normalize_profile(profile)
    plugin = _get_plugin(plugin_name)
    honcho_only = {k for k in ("peer_name", "replace") if opts.get(k)}
    if plugin_name != "honcho" and honcho_only:
        raise UserError(
            f"{', '.join('--' + k.replace('_', '-') for k in honcho_only)}: Honcho only"
        )
    if hasattr(plugin, "prepare"):  # consent and validation, never inside the lock
        opts.update(plugin.prepare(cfg, agent_name, profile, **opts))
    opts.pop("yes", None)
    with compose.acquire_lock(cfg.paths.host_data_dir):
        _refuse_if_honcho_owns(cfg, agent_name, plugin_name)
        result: dict[str, Any] = plugin.enable(cfg, agent_name, profile=profile, **opts)
    ui.emit(
        {"plugin": plugin_name, "agent": agent_name, "profile": profile, **result},
        human=f"memory[{plugin_name}] enabled for {agent_name!r}"
        + (f" (profile {profile!r})" if profile else ""),
    )
    return result


def disable(
    agent_name: str,
    *,
    profile: str | None = None,
    purge: bool = False,
    config_path: Path = cfg_mod.DEFAULT_CONFIG_PATH,
) -> None:
    cfg = cfg_mod.load(config_path)
    _require_hermes(cfg, agent_name)
    profile = hermes_config.normalize_profile(profile)
    if purge and not ui.confirm(  # never inside the lock
        f"Delete {agent_name!r}'s Honcho workspace and everything Honcho knows from it? "
        "Backups in backups/honcho/ keep it.",
        default=False,
    ):
        raise UserError("aborted")
    with compose.acquire_lock(cfg.paths.host_data_dir):
        # resolved under the lock: another command may have changed the slot
        state = read_state(cfg, agent_name, profile)
        plugin_name = _honcho_owner(cfg, agent_name) or (state or {}).get("plugin")
        if plugin_name is None and profile is None:
            from agx_cli.memory import honcho as memory_honcho

            # selected by hand (no agx record), or a detached workspace to purge:
            # Honcho is still disabled the safe way
            live = (hermes_config.read_doc(cfg, agent_name).get("memory") or {}).get("provider")
            detached = memory_honcho.entry_for(memory_honcho.read_registry(cfg), agent_name)
            if live == "honcho" or (purge and detached):
                plugin_name = "honcho"
        if plugin_name is None:
            target = agent_name if profile is None else f"{agent_name} (profile {profile!r})"
            raise UserError(f"no memory backend enabled for {target}; nothing to disable")
        if purge and plugin_name != "honcho":
            raise UserError("--purge applies to Honcho only")
        state = {"plugin": plugin_name}
        plugin = _get_plugin(plugin_name)
        if plugin_name == "honcho":
            plugin.disable(cfg, agent_name, profile=profile, purge=purge)
        else:
            plugin.disable(cfg, agent_name, profile=profile)
    ui.emit(
        {"plugin": state["plugin"], "agent": agent_name, "profile": profile, "status": "disabled"},
        human=f"memory[{state['plugin']}] disabled for {agent_name!r}"
        + (f" (profile {profile!r})" if profile else ""),
    )


def status(
    agent_name: str | None = None,
    *,
    config_path: Path = cfg_mod.DEFAULT_CONFIG_PATH,
) -> list[dict[str, Any]]:
    cfg = cfg_mod.load(config_path)
    targets: list[str]
    if agent_name is not None:
        _require_hermes(cfg, agent_name)
        targets = [agent_name]
    else:
        doc = compose.read_compose_doc(cfg)
        targets = [
            s[len("hermes-") :] for s in (doc.get("services") or {}) if s.startswith("hermes-")
        ]

    rows: list[dict[str, Any]] = []
    for name in targets:
        state = read_state(cfg, name)
        if state is None:
            doc = hermes_config.read_doc(cfg, name)
            provider = (doc.get("memory") or {}).get("provider")
            rows.append(
                {
                    "agent": name,
                    "plugin": provider or "(none)",
                    "managed_by_toolkit": False,
                    "detail": "config-only" if provider else "no memory configured",
                }
            )
            continue
        plugin = _get_plugin(state["plugin"])
        info = plugin.status(cfg, name)
        rows.append(
            {
                "agent": name,
                "plugin": state["plugin"],
                "managed_by_toolkit": True,
                **info,
            }
        )

    ui.table(
        rows,
        ["agent", "plugin", "managed_by_toolkit", "detail"]
        if rows and "detail" in rows[0]
        else ["agent", "plugin", "managed_by_toolkit"],
    )
    return rows
