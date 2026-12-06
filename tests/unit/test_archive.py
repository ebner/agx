"""Unit tests for the shared archive helpers (``archive.py``)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from agx_cli import archive, templates


def test_cache_exclude_args_hermes_and_other_types() -> None:
    hermes = archive.cache_exclude_args("coder", "hermes")
    assert hermes.startswith("--anchored ")
    for path in archive.HERMES_CACHE_PATHS:
        assert f"--exclude=coder/{path}" in hermes or f"--exclude='coder/{path}'" in hermes
    # Never the generic flag: uv tags every venv it creates with
    # CACHEDIR.TAG, so --exclude-caches would empty Hermes' installs/.
    assert "--exclude-caches" not in hermes
    # OpenClaw (and unknown types): the toolkit doesn't guess at another
    # runtime's cache layout.
    assert archive.cache_exclude_args("personal", "openclaw") == ""
    assert archive.cache_exclude_args("personal", None) == ""


def test_cont_init_hook_tags_every_untagged_cache_path() -> None:
    """The export excludes and the boot-time CACHEDIR.TAG writer must name
    the same caches, or host backups of the live dir keep storing what
    exports drop. ``cache/uv`` is exempt: uv tags its own cache."""
    hook = templates.HERMES_CONT_INIT_FIXPERMS
    section = hook.split("# --- 4. Backup exclusion tags", 1)[1]
    tagged = set(re.findall(r"/opt/data/(\S+?)(?=\s|;|\\|$)", section.split("; do", 1)[0]))
    expected = {p.removeprefix(".data/") for p in archive.HERMES_CACHE_PATHS} - {"cache/uv"}
    assert tagged == expected
    assert "Signature: 8a477f597d28d172789f06886806bc55" in section
    assert '/command/s6-setuidgid "$HUID:$HGID"' in section  # written as hermes (9p)


@pytest.mark.parametrize(
    ("tar_rc", "script_rc", "after"), [(0, 0, True), (1, 0, True), (2, 2, False)]
)
def test_live_tar_create_tolerates_only_files_changed_during_the_walk(
    tmp_path: Path, tar_rc: int, script_rc: int, after: bool
) -> None:
    """GNU tar exit 1 on create = a file changed or vanished mid-walk (a live
    agent); 2 = a real failure, which must still stop the script."""
    import subprocess

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "sudo").write_text('#!/bin/sh\nexec "$@"\n')
    (bin_dir / "tar").write_text(f'#!/bin/sh\necho "$@" > {tmp_path}/argv\nexit {tar_rc}\n')
    for f in bin_dir.iterdir():
        f.chmod(0o755)
    script = "set -eu\n" + archive.live_tar_create("-cf out.tar.zst coder") + "echo after\n"
    res = subprocess.run(
        ["bash", "-c", script],
        env={"PATH": f"{bin_dir}:/usr/bin:/bin"},
        capture_output=True,
        text=True,
    )
    assert res.returncode == script_rc
    assert ("after" in res.stdout) is after
    argv = (tmp_path / "argv").read_text()
    assert "--warning=no-file-removed" in argv and "--exclude-caches" not in argv
