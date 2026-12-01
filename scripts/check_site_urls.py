#!/usr/bin/env python3
"""Check that every docs-site URL used outside the site resolves in the build.

The site's own links are validated by starlight-links-validator during the
build. URLs into the site from elsewhere — error messages and docstrings in
``src/``, the README (also the PyPI page), AGENTS.md, SECURITY.md,
CONTRIBUTING.md, docs/README.md — are not, so this script checks each one
against ``site/dist``: the page must exist, and a ``#fragment`` must be an
``id`` on that page.

    pnpm --dir site build && python3 scripts/check_site_urls.py
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DIST = REPO_ROOT / "site" / "dist"
SITE = "https://ebner.github.io/agx/"
URL = re.compile(re.escape(SITE) + r"([A-Za-z0-9_./-]*)(?:#([A-Za-z0-9_-]+))?")
SOURCES = [
    *sorted((REPO_ROOT / "src").rglob("*.py")),
    REPO_ROOT / "README.md",
    REPO_ROOT / "AGENTS.md",
    REPO_ROOT / "SECURITY.md",
    REPO_ROOT / "CONTRIBUTING.md",
    REPO_ROOT / "docs" / "README.md",
    REPO_ROOT / "pyproject.toml",
]


def main() -> int:
    if not (DIST / "index.html").is_file():
        print(f"{DIST} has no build; run `pnpm --dir site build` first", file=sys.stderr)
        return 2
    problems: list[str] = []
    checked = 0
    for source in SOURCES:
        text = source.read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), start=1):
            for match in URL.finditer(line):
                checked += 1
                # A sentence may end right after the URL: drop trailing dots.
                path, fragment = match.group(1).rstrip("."), match.group(2)
                where = f"{source.relative_to(REPO_ROOT)}:{lineno}: {match.group(0)}"
                if path and not path.endswith("/"):
                    problems.append(f"{where}: page URLs end with '/'")
                    continue
                page = DIST / path / "index.html"
                if not page.is_file():
                    problems.append(f"{where}: no such page")
                    continue
                if fragment and f'id="{fragment}"' not in page.read_text(encoding="utf-8"):
                    problems.append(f"{where}: no #{fragment} on that page")
    for problem in problems:
        print(problem, file=sys.stderr)
    print(f"checked {checked} site URL(s), {len(problems)} broken")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
