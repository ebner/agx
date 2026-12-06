"""Output and prompts.

Every command writes through this module so `--json` and `--yes` work
uniformly. The flags live on the click root context and are read via
``click.get_current_context``.
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Iterable, Mapping
from typing import Any, Final

import click

from agx_cli.errors import CliError, UserError

_SECRET_RES: Final = (
    re.compile(r"(eyJ)[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+"),  # JWTs (Honcho keys)
    re.compile(r"(postgresql(?:\+\w+)?://[^:/\s]+:)[^@\s]+@"),
    re.compile(r"(?<![\w-])(sk-[A-Za-z0-9_-]{6})[A-Za-z0-9_-]{14,}"),
    re.compile(r"(input_value=)(?:'[^']*'|\"[^\"]*\"|[^\s,)]+)"),
    re.compile(r"((?:[Bb]earer|[Tt]oken)\s+)[A-Za-z0-9._~+/=-]{8,}"),  # opaque bearer tokens
    re.compile(
        r"((?:api[_-]?key|apiKey|password|secret)[\"']?\s*[:=]\s*[\"']?)[^\s\"',]{6,}", re.I
    ),
)


def redact_secrets(text: str) -> str:
    """Strip credentials (bearer tokens, DB URLs, API keys) from upstream
    text before it reaches output, errors, doctor rows or mail."""
    for rx in _SECRET_RES:
        text = rx.sub(r"\1<redacted>", text)
    return text


def _flag(name: str) -> bool:
    ctx = click.get_current_context(silent=True)
    return bool(ctx and ctx.obj and ctx.obj.get(name))


def is_json() -> bool:
    return _flag("json")


def is_yes() -> bool:
    return _flag("yes")


def is_verbose() -> bool:
    return _flag("verbose")


def emit(payload: Mapping[str, Any] | str, *, human: str | None = None) -> None:
    """Write a result to stdout.

    Under ``--json`` always emits a single JSON object. Otherwise prefers
    ``human`` (when given) and falls back to a pretty-printed JSON dump.
    """
    if is_json():
        body: dict[str, Any]
        body = {"message": payload} if isinstance(payload, str) else dict(payload)
        click.echo(json.dumps(body, default=str, sort_keys=True))
        return

    if human is not None:
        click.echo(human)
        return

    if isinstance(payload, str):
        click.echo(payload)
        return

    click.echo(json.dumps(payload, indent=2, default=str, sort_keys=True))


def warn(message: str) -> None:
    """Side-channel warning. Goes to stderr; under --json wraps as a warning event."""
    if is_json():
        click.echo(json.dumps({"warning": message}, sort_keys=True), err=True)
    else:
        click.echo(f"warning: {message}", err=True)


def info(message: str) -> None:
    """Verbose-only informational message to stderr."""
    if not is_verbose():
        return
    click.echo(message, err=True)


def progress(message: str) -> None:
    """Always-on progress line for long-running operations.

    Goes to stderr so stdout stays reserved for the final result —
    under ``--json`` stdout still carries exactly one JSON object per
    command, while progress arrives as ``{"progress": ...}`` events on
    stderr that a machine consumer can parse or discard (same channel
    split as :func:`warn`). Unlike :func:`info`, NOT gated on
    ``--verbose``: these lines exist for the default UX of minutes-long
    ops (upgrade's VM snapshot, image pulls), where a silent terminal
    reads as a hang.
    """
    if is_json():
        click.echo(json.dumps({"progress": message}, sort_keys=True), err=True)
    else:
        click.echo(message, err=True)


# Terminal control sequences in AGENT-WRITTEN text (container logs,
# session titles, transcripts) are an attack surface on the host user's
# terminal: OSC 52 writes the clipboard, OSC 8 disguises links, title/
# query sequences can inject input on some emulators, CR/cursor moves can
# hide lines. The agent may be acting on a prompt injection, so its output
# is untrusted. SGR (colours/bold) is kept — logs use it and it can't do
# anything beyond styling; everything else ESC-introduced, C1 controls
# (8-bit CSI/OSC) and C0 controls other than TAB/LF are dropped.
# One pass, so a kept SGR's ESC isn't stripped again as a bare control.
_UNSAFE = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]"  # CSI (SGR is kept by the replacer)
    # OSC / DCS / SOS / PM / APC. Bounded at a newline: an unterminated
    # one must not swallow the following lines (records, messages).
    r"|\x1b[\]PX^_][^\x07\x1b\n]*(?:\x07|\x1b\\)?"
    r"|\x1b[ -/]*[0-~]?"  # other escapes (charset, keypad, lone ESC)
    r"|[\x00-\x08\x0b-\x1a\x1c-\x1f\x7f-\x9f]"  # other C0 (incl. CR), DEL, C1
)
_SGR = re.compile(r"\x1b\[[0-9;:]*m")


def sanitize_terminal(text: str, *, keep_sgr: bool = True) -> str:
    """Strip terminal control sequences from untrusted text, keeping
    TAB/LF and (by default) SGR styling."""

    def _repl(m: re.Match[str]) -> str:
        return m.group(0) if keep_sgr and _SGR.fullmatch(m.group(0)) else ""

    return _UNSAFE.sub(_repl, text)


def echo_human(line: str) -> None:
    """Always-on human-facing stdout line for renderers that build their
    own layout (e.g. doctor's terminal-width-wrapped table).

    Callers gate on :func:`is_json` themselves and use :func:`table` /
    :func:`emit` for the machine form — this helper exists so no module
    outside ``ui`` calls ``click.echo`` directly, keeping every output
    path auditable in one place.
    """
    click.echo(line)


def confirm(prompt: str, *, default: bool = False) -> bool:
    """Prompt for yes/no. Bypassed by --yes. In --json mode without --yes, refuses."""
    if is_yes():
        return True
    if is_json():
        raise UserError(
            f"Confirmation required ({prompt!r}). Re-run with --yes for non-interactive mode."
        )
    return click.confirm(prompt, default=default)


def table(rows: Iterable[Mapping[str, Any]], columns: list[str]) -> None:
    """Print rows as a table (human) or a JSON array (`--json`)."""
    row_list = [dict(r) for r in rows]
    if is_json():
        click.echo(json.dumps(row_list, indent=2, default=str, sort_keys=True))
        return

    widths = {
        c: max(len(c), *(len(str(r.get(c, ""))) for r in row_list)) if row_list else len(c)
        for c in columns
    }
    click.echo("  ".join(c.ljust(widths[c]) for c in columns))
    click.echo("  ".join("-" * widths[c] for c in columns))
    for r in row_list:
        click.echo("  ".join(str(r.get(c, "")).ljust(widths[c]) for c in columns))


def handle_cli_errors(exc: BaseException) -> int:
    """Translate an exception into an exit code with a user-visible message.

    Called from ``cli.main`` (and tests). Returns the exit code; does not
    call ``sys.exit`` itself so callers can chain behavior in tests.
    """
    if isinstance(exc, CliError):
        emit({"error": str(exc), "kind": type(exc).__name__}, human=f"error: {exc}")
        return exc.exit_code
    if isinstance(exc, click.ClickException):
        # Click-raised errors (UsageError from bad flags/missing args,
        # BadParameter, FileError, ...) are always the user's fault →
        # exit 1 per errors.py — NOT click's standalone-mode default of
        # 2 for usage errors, which collides with our runtime-failure
        # code. cli.main runs the group in non-standalone mode and
        # routes these here precisely so the mapping lives in one place.
        emit(
            {"error": exc.format_message(), "kind": type(exc).__name__},
            human=f"error: {exc.format_message()}",
        )
        return 1
    if isinstance(exc, KeyboardInterrupt | click.Abort):
        # click converts Ctrl-C / EOF at its own prompts (click.prompt,
        # click.confirm) into Abort before the prompt call returns — so
        # an interrupted prompt inside a _run-wrapped command body
        # (secret set, mount add --rw, ollama clear) arrives here as
        # Abort, never reaching cli._RootGroup's Abort handler. Same
        # user action, same exit code. Abort subclasses RuntimeError,
        # so without this branch it would fall through to the generic
        # "unexpected error" exit-2 path below.
        emit({"error": "interrupted"}, human="interrupted")
        return 130

    # Any other exception is an unhandled runtime failure.
    emit(
        {"error": str(exc), "kind": type(exc).__name__},
        human=f"unexpected error: {exc} ({type(exc).__name__})",
    )
    if is_verbose():
        import traceback

        traceback.print_exception(exc, file=sys.stderr)
    return 2
