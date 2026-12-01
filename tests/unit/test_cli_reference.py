"""The generated CLI reference page must match the click tree.

The page lives at ``site/src/content/docs/reference/cli.md`` and is
written by ``scripts/gen_cli_reference.py``; this test regenerates it in
memory so ``pytest`` catches drift without Node or a site build.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]

# The sdist leaves out site/; there is nothing to compare against then.
pytestmark = pytest.mark.skipif(
    not (REPO_ROOT / "site").is_dir(), reason="docs site sources not present"
)


def _load_generator() -> ModuleType:
    path = REPO_ROOT / "scripts" / "gen_cli_reference.py"
    spec = importlib.util.spec_from_file_location("gen_cli_reference", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_cli_reference_is_current() -> None:
    gen = _load_generator()
    page = gen.render()
    current = gen.OUTPUT.read_text(encoding="utf-8")
    assert current == page, (
        "site/src/content/docs/reference/cli.md is stale: "
        "run `uv run python scripts/gen_cli_reference.py`"
    )


def test_cli_reference_skips_hidden_commands() -> None:
    import click

    from agx_cli.cli import main

    gen = _load_generator()
    page = gen.render()
    hidden = []
    ctx = click.Context(main, info_name="agx")
    for name in main.list_commands(ctx):
        cmd = main.get_command(ctx, name)
        if cmd is not None and cmd.hidden:
            hidden.append(name)
        if isinstance(cmd, click.Group):
            sub_ctx = click.Context(cmd, info_name=name, parent=ctx)
            for sub_name in cmd.list_commands(sub_ctx):
                sub = cmd.get_command(sub_ctx, sub_name)
                if sub is not None and sub.hidden:
                    hidden.append(f"{name} {sub_name}")
    for path in hidden:
        assert f"\n## agx {path}\n" not in page
