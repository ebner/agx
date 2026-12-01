"""ui.sanitize_terminal + the line-streaming exec primitive that
`agx logs -f` uses to filter agent-written output."""

from __future__ import annotations

import importlib
import subprocess
import sys
import time
from typing import Any

import pytest

from agx_cli import ui
from agx_cli.backends import exit_with_client, stream_lines


@pytest.mark.parametrize(
    ("raw", "kept_sgr", "plain"),
    [
        ("\x1b[31mred\x1b[0m ok", "\x1b[31mred\x1b[0m ok", "red ok"),
        ("a\x1b]52;c;ZXZpbA==\x07b", "ab", "ab"),  # OSC 52 clipboard write (BEL)
        ("\x1b]8;;http://example.com\x1b\\link\x1b]8;;\x1b\\", "link", "link"),  # OSC 8, ST
        ("\x1b]0;title\x07x", "x", "x"),
        ("x\x1b[2Ay", "xy", "xy"),  # cursor move (non-SGR CSI)
        ("safe\rHIDDEN", "safeHIDDEN", "safeHIDDEN"),  # CR overwrite
        ("a\x9b31mb", "a31mb", "a31mb"),  # 8-bit CSI (C1)
        ("\x1bP+q\x1b\\z", "z", "z"),  # DCS
        ("\x1b(Bq", "q", "q"),  # charset select
        ("end\x1b", "end", "end"),  # lone ESC
        # An unterminated OSC must not swallow the following lines.
        ("a\x1b]52;c;ZXZp\nnext line\nlast", "a\nnext line\nlast", "a\nnext line\nlast"),
        ("a\tb\nc", "a\tb\nc", "a\tb\nc"),
        ("räksmörgås ✓", "räksmörgås ✓", "räksmörgås ✓"),
    ],
)
def test_sanitize_terminal(raw: str, kept_sgr: str, plain: str) -> None:
    assert ui.sanitize_terminal(raw) == kept_sgr
    assert ui.sanitize_terminal(raw, keep_sgr=False) == plain


def test_stream_lines_hands_over_each_line_and_returns_rc() -> None:
    lines: list[str] = []
    rc = stream_lines(
        [sys.executable, "-c", "import sys; print('a'); print('b', file=sys.stderr); sys.exit(4)"],
        lines.append,
    )
    assert rc == 4
    assert sorted(lines) == ["a", "b"]  # stderr merged into the stream


@pytest.mark.parametrize("backend", ["multipass", "libvirt", "bare_metal"])
def test_every_backend_streams_through_the_shared_helper(backend: str, mocker: Any) -> None:
    """Rule 0: a new VM-host primitive exists in ALL backends."""
    # Resolve at call time: other tests reload backend modules, and a stale
    # module object would dodge the patch and run the real ssh/multipass.
    mod = importlib.import_module(f"agx_cli.backends.{backend}")
    helper = mocker.patch.object(mod, "stream_lines", return_value=0)
    if backend == "libvirt":
        mocker.patch.object(mod, "_require_linux_host")
        mocker.patch.object(mod, "_vm_ip", return_value="192.168.122.10")
        mocker.patch.object(mod, "_ssh_opts", return_value=["-o", "BatchMode=yes"])
    sink = mocker.Mock()
    assert mod.exec_in_vm_stream("agents", "docker", "compose", "logs", "-f", on_line=sink) == 0
    argv = helper.call_args.args[0]
    assert argv[-4:] == ["docker", "compose", "logs", "-f"]
    assert helper.call_args.args[1] is sink
    if backend == "libvirt":
        assert "-t" not in argv  # no TTY: output is piped through the filter


def test_exit_with_client_keeps_the_exit_code() -> None:
    lines: list[str] = []
    rc = stream_lines(exit_with_client(("sh", "-c", "echo hi; exit 3")), lines.append)
    assert (rc, lines) == (3, ["hi"])


def test_exit_with_client_kills_the_command_when_stdin_closes() -> None:
    """The VM side of `logs -f` must not outlive the host client (ssh and
    multipass exec don't signal it without a TTY)."""
    proc = subprocess.Popen(exit_with_client(("sleep", "30")), stdin=subprocess.PIPE)
    time.sleep(0.3)
    assert proc.poll() is None  # still streaming while the client is there
    assert proc.stdin is not None
    proc.stdin.close()
    assert proc.wait(timeout=5) != 0
