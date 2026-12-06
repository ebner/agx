"""Private secret files: mode, atomicity, strict env rendering."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from agx_cli import secretfile as sf
from agx_cli.errors import UserError


def _mode(p: Path) -> int:
    return stat.S_IMODE(p.stat().st_mode)


def test_write_private_mode_and_dir(tmp_path: Path) -> None:
    target = tmp_path / "sec" / "a.env"
    sf.write_private(target, b"X=1\n")
    assert target.read_bytes() == b"X=1\n"
    assert _mode(target) == 0o600
    assert _mode(target.parent) == 0o700


def test_write_private_never_changes_an_existing_parent(tmp_path: Path) -> None:
    """The parent can be the data dir, which libvirt-qemu must traverse: a
    write that chmods it 0700 makes the VM unstartable after a reboot."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    os.chmod(data_dir, 0o755)
    sf.write_private_json(data_dir / ".honcho-state.json", {"version": 1})
    assert _mode(data_dir) == 0o755
    assert _mode(data_dir / ".honcho-state.json") == 0o600


def test_write_private_replaces_and_tightens(tmp_path: Path) -> None:
    target = tmp_path / "a.env"
    target.write_text("old")
    os.chmod(target, 0o644)
    sf.write_private(target, b"new")
    assert target.read_bytes() == b"new"
    assert _mode(target) == 0o600


def test_write_private_leaves_no_temp_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "a.env"
    target.write_text("old")

    def boom(*a: object, **k: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(sf.os, "replace", boom)
    with pytest.raises(OSError):
        sf.write_private(target, b"new")
    assert target.read_text() == "old"
    assert not list(tmp_path.glob(".*.tmp"))


def test_render_env_sorted_and_strict() -> None:
    text = sf.render_env({"B": "two", "A": "postgresql+psycopg://u:p@db:5432/x"})
    assert text == "A=postgresql+psycopg://u:p@db:5432/x\nB=two\n"


@pytest.mark.parametrize(
    "value",
    [
        "has space",
        'quote"',
        "single'",
        "dollar$X",
        "hash#x",
        "back\\slash",
        "tab\tx",
        "nl\nx",
        "ümlaut",
        "",
    ],
)
def test_render_env_refuses_unsafe_values(value: str) -> None:
    with pytest.raises(UserError) as e:
        sf.render_env({"KEY": value})
    assert value not in str(e.value) or value == ""


def test_render_env_refuses_bad_names() -> None:
    with pytest.raises(UserError):
        sf.render_env({"lower": "x"})


def test_generated_tokens_are_env_safe() -> None:
    for _ in range(50):
        sf.check_value("T", sf.generate_token())


def test_private_json_round_trip_and_fail_closed(tmp_path: Path) -> None:
    p = tmp_path / "s.json"
    assert sf.read_private_json(p) is None
    sf.write_private_json(p, {"a": 1})
    assert sf.read_private_json(p) == {"a": 1}
    assert _mode(p) == 0o600
    p.write_text("{broken")
    with pytest.raises(UserError):
        sf.read_private_json(p)
    p.write_text("[1]")
    with pytest.raises(UserError):
        sf.read_private_json(p)


def test_remove_stale_temps(tmp_path: Path) -> None:
    (tmp_path / ".a.env.1.ab.tmp").write_text("x")
    (tmp_path / "keep.env").write_text("x")
    sf.remove_stale_temps(tmp_path)
    assert [p.name for p in tmp_path.iterdir()] == ["keep.env"]
