---
title: "Command overview"
description: "Every agx command family in one table, with the guide that covers it."
sidebar:
  order: 1
---

The task-oriented map of the CLI. The full options of every command are in the generated [CLI reference](/agx/reference/cli/).

| Command | What it does | Docs |
|---|---|---|
| `agx vm init/start/stop/status/shell/resize/rebuild/snapshot/snapshots/restore/migrate-data/destroy` | Runtime lifecycle for the selected backend (`--backend multipass\|libvirt\|bare_metal`) | [backends](/agx/how-to/backends/) |
| `agx create/list/remove/rename` | Agent CRUD (`remove --export-first` bags a final archive) | [first agent](/agx/get-started/first-agent/) |
| `agx start/stop/restart/logs/exec/setup` | Day-2 container ops | [first agent](/agx/get-started/first-agent/#day-to-day-commands) |
| `agx doctor [name]` | Layered health checks: VM, mount, docker, per-agent probes, version pin-drift | [doctor checks](/agx/reference/doctor-checks/) |
| `agx outdated [name]` | Which agents are behind upstream (GitHub Releases) | [upgrade](/agx/how-to/upgrade-rollback-prune/) |
| `agx upgrade [name]` / `rollback` / `pull` | Bare `upgrade` implicitly targets the latest upstream tag; `--tag` pins, `--recreate` force-refreshes; two-snapshot rollback safety | [upgrade](/agx/how-to/upgrade-rollback-prune/) |
| `agx prune [name]` | Delete old upgrade artifacts (archives, VM snapshots, superseded images); also runs after every successful upgrade | [upgrade](/agx/how-to/upgrade-rollback-prune/) |
| `agx reseat <name>` | Rewrite an agent's compose block from the current template after toolkit upgrades | [reseat](/agx/how-to/reseat/) |
| `agx fix-perms <name>` | Remediate the recurring `/opt/data` permission-drift bug (Hermes) | [troubleshooting](/agx/how-to/troubleshooting/#optdata-permission-drift-and-how-agx-fix-perms-resolves-it) |
| `agx export/import` / `export-cron` | Archives into `<data-dir>/backups/` + host-cron scheduling; auto-prunes to `keep_last` | [backups](/agx/how-to/backups-export/) |
| `agx secret set/unset/list/clear` | Per-agent API keys via compose `env_file:` | [secrets](/agx/how-to/secrets/) |
| `agx mount add/remove/list` | Share specific host folders with an agent (override-file volumes + ACLs) | [files](/agx/how-to/files/#sharing-host-folders-with-an-agent-agx-mount) |
| `agx edit <name> <path>` | Edit one of a Hermes agent's text files (`SOUL.md`, skills, `config.yaml`) in `$EDITOR` via the container — no sudo, no host access to the data dir | [files](/agx/how-to/files/#editing-an-agents-files-agx-edit) |
| `agx access mount/unmount/list` | Host view of an agent's subuid-owned state dir (idmapped bind mount under `~/agents-view/`; read-only by default) | [files](/agx/how-to/files/#reading-agent-files-from-the-host-agx-access) |
| `agx codex login/status/skill-enable/skill-disable` | Toolkit-scoped Codex auth for the Codex coding *skill* (sandbox; `skill-enable` currently refused). Provider auth is `hermes auth add openai-codex` in-container | [Codex](/agx/how-to/codex-auth/) |
| `agx doctor-cron install/uninstall/status/run` | Host cron: run doctor every N min, mail on state change via the host's `sendmail` (catches expired Codex credentials within one interval); also mails once per new upstream release, with condensed release notes | [doctor-cron](/agx/how-to/doctor-cron/) |
| `agx memory list/enable/disable/status` | Managed memory backends for Hermes | [memory](/agx/how-to/memory/) |
| `agx ollama configure/status/clear` | Point the toolkit at an **external** Ollama / OpenAI-compatible endpoint | [memory](/agx/how-to/memory/) |
| `agx inference up/down/status/load/unload` | **In-VM** local inference (Ollama, llama.cpp) as sibling services | [local inference](/agx/how-to/local-inference/) |
| `agx model pull/list/rm/use` | Local model lifecycle + wiring an agent to an engine | [local inference](/agx/how-to/local-inference/) |
| `agx firecrawl up/down/status/logs/destroy` | Project-scoped self-hosted Firecrawl stack, digest-pinned | [Firecrawl](/agx/how-to/firecrawl/) |
| `agx honcho set-key/up/down/status/logs/backup/restore/destroy` | Project-scoped Honcho memory server: verified backup generations, quiesced upgrades (libvirt with the data dir on the host) | [Honcho](/agx/how-to/honcho/) |
| `agx honcho workspaces list/purge/forget` | Workspaces of disconnected or removed agents: list, delete in Honcho, drop agx's record | [Honcho](/agx/how-to/honcho/#workspaces-of-disconnected-or-removed-agents) |
| `agx profile list <name>` | List a Hermes agent's profiles; most Hermes commands take `--profile` | [profiles](/agx/concepts/agents-profiles-skills/#working-with-hermes-profiles-inside-one-container) |
| `agx tailscale up/down/status/upgrade` | Put the VM on your tailnet, e.g. to reach a dashboard from your phone (VM backends only) | [Tailscale](/agx/setups/remote-tailscale/) |
| `agx conversations status/export` | Session stats + Markdown transcript export (Hermes) | [migration](/agx/how-to/migrate-hermes-openclaw/) |
| `agx config` | Print the resolved toolkit config | — |

Every command supports `--json` (machine-readable output) and `--yes` (skip confirmations); exit codes are 0 success / 1 user error / 2 runtime failure / 3 health-check failure (see [Exit codes](/agx/reference/exit-codes/)).
