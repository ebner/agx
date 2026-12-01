---
title: Exit codes
description: The exit codes every agx command uses, and the JSON output contract.
sidebar:
  order: 5
---

Exit codes are part of the CLI's contract, so scripts and cron jobs can rely on them:

| Code | Meaning | Examples |
|---|---|---|
| `0` | Success | The command did what it was asked, or there was nothing to do (`agx upgrade` on an agent already at the target tag). |
| `1` | User error | Bad arguments, conflicting state, a refused dangerous operation, a missing prerequisite you control. |
| `2` | Runtime failure | The VM is unreachable, a Docker or network call failed. |
| `3` | Health-check failure | `agx doctor` found a failing check; an `agx upgrade` whose doctor phase failed. |
| `130` | Interrupted | Ctrl-C, or end of input at a prompt. |

## Machine-readable output

Every command accepts the global `--json` flag (before the subcommand: `agx --json list`) and then
prints one JSON document on stdout; progress messages and warnings go to stderr. Errors are
JSON too, with an `error` message and its `kind`. That contract covers the ordinary
result-producing commands. It does not cover:

- **interactive commands**, which hand the terminal to another program: `agx exec` (passes the
  command's own stdout and exit code through unwrapped), `agx vm shell`, `agx setup`, `agx edit`;
- **streaming output**: `agx logs --follow` prints a line stream (sanitized log lines), not JSON;
- **a failing `agx doctor`**: it prints its checks array and then an error document (exit `3`), so
  read stdout as a stream of documents there. `--yes` skips confirmation prompts, which every
destructive command has.

`agx doctor-cron` relies on this: a red doctor does not make its cron line exit non-zero, only a
failed run of the cron job itself does (see [Health checks and alerts](/agx/how-to/doctor-cron/)).
