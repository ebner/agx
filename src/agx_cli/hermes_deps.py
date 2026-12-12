"""Optional Hermes dependencies an agent needs for what agx wires into it.

agx turns off Hermes' unattended installs (``HERMES_DISABLE_LAZY_INSTALLS=1``
in the fragment), so nothing lands in an agent unless someone installs it.
That includes the SDKs of features agx itself connects: Hermes' Firecrawl web
backend imports ``firecrawl-py`` (the ``firecrawl`` extra) lazily, and the
image doesn't carry it. For an agent wired to agx's Firecrawl stack, agx
installs that extra explicitly (``hermes pm install --extra firecrawl``,
allowed under the opt-out) and restarts the agent so the gateway runs on the
new dependency environment.

"Present" is judged where the gateway runs: Hermes keeps the selected
dependency environment under ``$HERMES_HOME/installs/<id>/`` and records its
extras in ``facts.json``; an extra the image already bakes in is importable
by the image's own Python.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Final

from agx_cli import compose_runner, mp, ui
from agx_cli.config import AgentsConfig
from agx_cli.errors import RuntimeFailure

FIRECRAWL_EXTRA: Final = "firecrawl"

# As the runtime user. Prints one JSON object: whether the container env
# wires Firecrawl, and whether the extra is in the image or the selected
# dependency environment.
_PROBE: Final = """\
import glob, importlib.util, json, os
extra = "firecrawl"
selected = False
for path in glob.glob("/opt/data/installs/*/facts.json"):
    try:
        with open(path, encoding="utf-8") as f:
            facts = json.load(f)
        extras = ((facts.get("packages") or {}).get("venv") or {}).get("extras") or []
        selected = selected or extra in extras
    except Exception:
        pass
print(json.dumps({
    "wired": bool(os.environ.get("FIRECRAWL_API_URL")),
    "in_image": importlib.util.find_spec("firecrawl") is not None,
    "selected": selected,
}))
"""


@dataclass(frozen=True)
class FirecrawlSdk:
    wired: bool
    present: bool


def firecrawl_sdk(cfg: AgentsConfig, svc: str) -> FirecrawlSdk | None:
    """The agent's Firecrawl wiring and SDK state; ``None`` when the
    container isn't running."""
    from agx_cli.ops import _compose_exec_in_vm_argv

    result = mp.exec_in_vm(
        cfg.vm.name,
        *_compose_exec_in_vm_argv(cfg, svc, "python3", "-c", _PROBE, no_tty=True),
        check=False,
    )
    if result.returncode != 0:
        if compose_runner.container_down(result.stderr):
            return None
        raise RuntimeFailure(
            f"could not check {svc}'s optional dependencies: "
            f"{(result.stderr or '').strip() or 'rc=' + str(result.returncode)}"
        )
    lines = (result.stdout or "").strip().splitlines()
    try:
        probe = json.loads(lines[-1]) if lines else {}
    except ValueError:
        probe = {}
    if not isinstance(probe, dict):
        probe = {}
    return FirecrawlSdk(
        wired=bool(probe.get("wired")),
        present=bool(probe.get("in_image") or probe.get("selected")),
    )


def install_command(agent_name: str) -> str:
    return f"agx exec {agent_name} -- hermes pm install --extra {FIRECRAWL_EXTRA}"


def ensure_firecrawl_sdk(cfg: AgentsConfig, name: str, svc: str) -> bool:
    """Install the ``firecrawl`` extra into a Hermes agent wired to agx's
    Firecrawl that doesn't have it, then restart the agent and wait for
    its gateway. Returns whether it installed. The caller holds the lock
    and has waited for the gateway (the container is past its init)."""
    from agx_cli import ops

    state = firecrawl_sdk(cfg, svc)
    if state is None or not state.wired or state.present:
        return False
    ui.progress(
        f"installing Hermes' Firecrawl SDK into {name!r} (web search through agx's "
        "Firecrawl needs it; a dependency environment of several hundred MB)..."
    )
    result = mp.exec_in_vm(
        cfg.vm.name,
        *ops._compose_exec_in_vm_argv(
            cfg, svc, "hermes", "pm", "install", "--extra", FIRECRAWL_EXTRA, no_tty=True
        ),
        check=False,
    )
    if result.returncode != 0:
        err_lines = (result.stderr or result.stdout or "").strip().splitlines()
        raise RuntimeFailure(
            f"`hermes pm install --extra {FIRECRAWL_EXTRA}` failed in {name!r}: "
            f"{err_lines[-1] if err_lines else 'rc=' + str(result.returncode)}"
        )
    ui.progress(f"restarting {svc} so its gateway uses the new dependency environment...")
    compose_runner.restart(cfg, svc)
    ops.wait_for_hermes_gateway(cfg, svc, name)
    return True
