"""Private files for secrets: atomic, 0600, never through argv or logs.

Two layers:

- :func:`write_private` — atomic write of a host file with mode 0600 in a
  0700 directory: temp created ``O_EXCL`` with 0600 from the first byte,
  fsync, ``os.replace``, fsync of the directory. A crash leaves either the
  old file or the new one, never a partial or world-readable one.
- :func:`render_env` — dotenv text for a compose ``env_file``. Values are
  restricted to a conservative character set (no whitespace, quotes,
  backslash, ``$`` or ``#``) so compose's env-file parser and its ``${VAR}``
  interpolation can never change or truncate a value. A value outside the
  set is refused, never escaped.

Callers decide where the file goes; this module never prints a value.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
from pathlib import Path
from typing import Any, Final

from agx_cli.errors import UserError

_KEY_RE: Final = re.compile(r"^[A-Z][A-Z0-9_]*$")
_VALUE_RE: Final = re.compile(r"^[A-Za-z0-9._~:/@+=%,-]+$")


def generate_token(nbytes: int = 48) -> str:
    """URL-safe random token (``[A-Za-z0-9_-]``), valid in :func:`render_env`."""
    return secrets.token_urlsafe(nbytes)


def check_value(name: str, value: str) -> None:
    """Refuse values compose could misread. The message names the variable,
    never the value."""
    if not value:
        raise UserError(f"{name} is empty")
    if not _VALUE_RE.fullmatch(value):
        raise UserError(
            f"{name} contains characters agx does not write into an env file "
            "(whitespace, quotes, backslash, '$', '#' or non-ASCII). "
            "Check that the key was pasted completely and without surrounding text."
        )


def render_env(values: dict[str, str]) -> str:
    """``KEY=VALUE`` lines, sorted, for a compose ``env_file``."""
    lines = []
    for key in sorted(values):
        if not _KEY_RE.fullmatch(key):
            raise UserError(f"invalid env variable name {key!r}")
        check_value(key, values[key])
        lines.append(f"{key}={values[key]}")
    return "\n".join(lines) + "\n"


def ensure_private_dir(path: Path) -> None:
    """Create ``path`` (and parents) and force mode 0700 on it."""
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_private(path: Path, data: bytes) -> None:
    """Atomically replace ``path`` with ``data`` at mode 0600.

    A missing parent is created 0700; an existing parent keeps its mode.
    Never chmod a directory the caller doesn't own exclusively: the parent
    can be the data dir itself, which libvirt-qemu must traverse (0755) —
    forcing it to 0700 made the VM unstartable after the next host reboot
    (2026-12-06). Callers that own their directory call
    :func:`ensure_private_dir` on it explicitly."""
    if not path.parent.is_dir():
        path.parent.mkdir(mode=0o700, parents=True)
    tmp = path.parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise
    os.chmod(path, 0o600)
    _fsync_dir(path.parent)


def read_private_json(path: Path) -> dict[str, Any] | None:
    """Read a JSON object written by :func:`write_private`. None if absent;
    a corrupt or wrongly-typed file raises (fail closed — never "empty")."""
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    try:
        data = json.loads(raw)
    except ValueError as e:
        raise UserError(f"{path} is not valid JSON; refusing to treat it as empty") from e
    if not isinstance(data, dict):
        raise UserError(f"{path} does not contain a JSON object")
    return data


def write_private_json(path: Path, data: dict[str, Any]) -> None:
    write_private(path, (json.dumps(data, indent=2, sort_keys=True) + "\n").encode("utf-8"))


def remove_stale_temps(directory: Path) -> None:
    """Delete leftover ``.<name>.<pid>.<hex>.tmp`` files from a crashed write."""
    if not directory.is_dir():
        return
    for p in directory.glob(".*.tmp"):
        with contextlib.suppress(OSError):
            p.unlink()
