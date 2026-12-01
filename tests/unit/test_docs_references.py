"""The docs moved from ``docs/*.md`` to the site (``site/src/content/docs/``).

Code, error messages and the repo's top-level guides must point at the
published site (https://ebner.github.io/agx/...), never at the old
``docs/<name>.md`` paths, which no longer exist.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
OLD_DOC_REF = re.compile(r"\bdocs/[A-Za-z0-9_-]+\.md\b")
CHECKED_FILES = ["AGENTS.md", "README.md", "SECURITY.md", "CONTRIBUTING.md"]


def _hits(path: Path) -> list[str]:
    text = path.read_text(encoding="utf-8")
    return [
        f"{path.relative_to(REPO_ROOT)}:{lineno}: {line.strip()}"
        for lineno, line in enumerate(text.splitlines(), start=1)
        if OLD_DOC_REF.search(line)
    ]


def test_no_old_docs_paths_in_source() -> None:
    hits: list[str] = []
    for path in sorted((REPO_ROOT / "src").rglob("*.py")):
        hits.extend(_hits(path))
    assert not hits, "old docs/*.md references (use the site URL):\n" + "\n".join(hits)


def test_no_old_docs_paths_in_top_level_guides() -> None:
    hits: list[str] = []
    for name in CHECKED_FILES:
        hits.extend(_hits(REPO_ROOT / name))
    assert not hits, "old docs/*.md references (use the site URL):\n" + "\n".join(hits)


def test_old_docs_dir_holds_only_the_pointer() -> None:
    docs = REPO_ROOT / "docs"
    assert sorted(p.name for p in docs.iterdir()) == ["README.md"]
