---
title: "Data layout"
description: "What lives where in the data dir, and which agent changes survive restarts, recreates, upgrades and rollbacks."
sidebar:
  order: 3
---

Everything agx manages lives under one host directory, the data dir (`<data-dir>`), chosen at `agx vm init --data-dir`; [Why a single mount](/agx/concepts/architecture/#why-a-single-mount) explains the design.

## What lives where

| Path | Role |
|---|---|
| `<data-dir>/docker-compose.yml` | Managed by the CLI — do not hand-edit. Use `docker-compose.override.yml` for overrides. |
| `<data-dir>/.env` | Project-level values for compose `${VAR}` interpolation (`HERMES_UID` / `HERMES_GID`, `OLLAMA_API_KEY`, Firecrawl). Per-agent secrets go in `<name>/.env`. |
| `<data-dir>/<name>/.data/` | Each Hermes agent's `$HERMES_HOME` (auth, sessions, skills, memories, state.db). |
| `<data-dir>/<name>/.openclaw/` | Each OpenClaw agent's persistent dir. |
| `<data-dir>/<name>/.env` | Per-agent secrets (API keys for skills). Managed via `agx secret …`. Wired into the container via compose `env_file:`. |
| `<data-dir>/.firecrawl-state.json` | Captured image digests for the self-hosted Firecrawl stack (managed by `agx firecrawl …`). |
| `<data-dir>/firecrawl/postgres/` | Postgres data for self-hosted Firecrawl. Bind-mounted, duplicity-friendly. |
| `<data-dir>/honcho/` | The Honcho memory server (`agx honcho …`): `secrets.json` (signing secret, database password, provider key; 0600 — keep it in the host backup), generated config/env files, and `postgres/<cluster>/` (the live database; tagged `CACHEDIR.TAG` because a file copy of a running database isn't consistent), and `tokenizer/` (cached tokenizer files, rebuildable). A connected agent's own settings and key are in its `.data/honcho.json`. |
| `<data-dir>/.honcho-state.json`, `<data-dir>/.honcho-snapshots.json` | Honcho's image pins, database identity and embedding model; the Honcho versions each VM snapshot carries. |
| `<data-dir>/backups/honcho/` | Verified Honcho backup generations (dump + manifest, 0600). Never deleted by agx except routine ones beyond `[honcho].keep_backups`. |
| `<data-dir>/<name>/.openviking/` | OpenViking sidecar's per-agent data (when `agx memory enable openviking <name>`). |
| `<data-dir>/.codex/` | Toolkit-scoped Codex auth (separate from your personal `~/.codex/`). |
| `<data-dir>/.memory-state/` | Per-agent record of which memory backend the toolkit enabled; `.honcho/registry.json` maps agents to their Honcho workspaces (no keys). |
| `<data-dir>/models/` | Local model weights for `agx inference` / `agx model` (Ollama blobs, llama.cpp GGUFs). |
| `<data-dir>/backups/` | Output of `agx export`. Host backup (e.g. duplicity) picks this up. Pruned to the newest `keep_last` archives per agent. |
| `~/.config/agx/config.toml` | CLI config — VM name, sizes, pinned image tags, captured VM runtime fields. |

## What survives restarts, recreates and upgrades

Agents modify themselves: they write skills, memories, config, cron jobs, plugins, and install tools. Whether such a change survives depends only on **where** it lands:

| Event | Bind-mounted state (below) | Container writable layer |
|---|---|---|
| `agx restart` / `stop` + `start`, VM or host reboot | kept | kept |
| any recreate — `upgrade`, `reseat`, `fix-perms`, `secret set`, `mount --restart`, `memory`, `codex skill-*`, `vm rebuild` | kept | **lost** |
| `agx rollback` | replaced by the snapshot — current state saved to `backups/pre-rollback/` first | lost |

What is bind-mounted:

- **Hermes:** all of `/opt/data` (`$HERMES_HOME`): `config.yaml`, `SOUL.md`, `skills/`, `memories/`, `plugins/`, `cron/`, `hooks/`, sessions, `auth.json`, `installs/` (dependencies Hermes installs on demand), `home/` (HOME of the agent's tool subprocesses — `git`, `gh`, `npm`, skill CLIs). The gateway always ran with HOME=`/opt/data`; `agx exec` sessions do too for agents created or `reseat`ed since 2026-10 (before that they got the ephemeral `/home/hermes`), so `agx exec <name> -- gh auth login` and friends persist.
- **OpenClaw:** `/home/node/.openclaw` (`openclaw.json`, SQLite state, agents, downloaded plugins, skills), `/home/node/.openclaw/workspace`, `/home/node/.config` (incl. the auth-profile key in `.config/openclaw`), `/home/node/.local` (`~/.local/bin` is on the image PATH; pnpm's global dir). The toolkit hands these dirs to the image's `node` user (uid 1000) at create and reseat — without that, OpenClaw cannot write its own state under rootless Docker.

Lost on recreate, by design: anything installed into the image (`apt`, `pip` into the image venv, edits under `/opt/hermes` — Hermes' `hermes update` refuses in Docker anyway; replace the image with `agx upgrade`), caches outside the mounts (OpenClaw `~/.cache`, Playwright browsers, `/tmp/openclaw` logs). For tools an agent needs permanently, have it use `npx`/`uvx` and remember that in its memory, or bake them into a derived image.

**Agents created before 2026-10:** run `agx reseat <name>` once to pick up the Hermes HOME change and OpenClaw's new mounts. OpenClaw's own config and skills edits are safe as-is; the toolkit's own `config.yaml` writes (`secret`, `model use`, `memory`, `firecrawl`) refuse instead of overwriting when the agent changed the file in the meantime — re-run the command.

`agx doctor` also reports each agent's version: the `<agent>.version` check shows the running tag and warns when the compose pin and the live container's image diverge (e.g. a hand-edited compose file without a restart) — the fix is `agx restart <name>`.
