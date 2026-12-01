---
title: "Hermes and OpenClaw"
description: "Which agx features apply to Hermes agents, which to OpenClaw agents, and how each uses Codex."
sidebar:
  order: 5
---

agx runs two agent runtimes: [Hermes Agent](https://github.com/NousResearch/hermes-agent) by Nous
Research and [OpenClaw](https://github.com/openclaw/openclaw). The infrastructure features (VM,
containers, upgrades, exports, health checks) work for both. Much of the day-2 tooling is shaped
around Hermes, because agx can safely edit a Hermes agent's `config.yaml`. OpenClaw manages its own
credentials, memory and plugins, and agx deliberately stays out of those layers.

## Feature coverage

| Feature | Hermes | OpenClaw |
|---|---|---|
| VM lifecycle, `create` / `list` / `remove` / `rename` / `start` / `stop` / `restart` / `logs` / `exec` | works | works |
| `agx setup <name>` | runs `hermes setup` | runs `openclaw onboard` |
| `agx upgrade` / `rollback` / `pull`, `agx outdated`, `agx prune`, `agx reseat` | works | works |
| `agx export` / `import` / `export-cron` | works | works |
| `agx doctor` | full surface | partial: VM checks, container, version; the per-agent Hermes probes skip |
| `agx doctor-cron` | works | works (the `credential_pool` check it most often fires on is Hermes-only) |
| `agx secret` | full (`.env` plus `terminal.env_passthrough`) | env only (OpenClaw's tools inherit the container env) |
| `agx firecrawl` | wired through the container env | wired through the container env; enable the Firecrawl plugin in `openclaw configure` |
| `agx tailscale`, `agx inference`, `agx model pull/list/rm` | works | works |
| `agx access mount` | works (`.data`) | works (`.openclaw`; the host-owned `workspace` is skipped) |
| `agx memory`, `agx conversations`, `agx profile list`, `agx edit`, `agx fix-perms` | works | refused |
| `agx model use` | works | refused, with the `base_url` to paste into `openclaw configure` |
| `agx ollama configure` | feeds the Hermes config | not wired |
| `agx codex skill-enable` / `skill-disable` | enable refused for now; disable works | refused by design (OpenClaw has its own Codex plugin) |
| LLM provider credentials | `hermes auth add …` inside the container | managed entirely inside OpenClaw (`openclaw configure`, `models auth login`) |

Creating and running an OpenClaw agent is shown in
[Your first agent](/agx/get-started/first-agent/#openclaw--same-lifecycle-different-commands);
moving an agent between the runtimes in [Migrate Hermes ↔ OpenClaw](/agx/how-to/migrate-hermes-openclaw/).

## Codex paths

Two distinct ways Hermes can use Codex, both supported — but authenticated differently:

1. **As an LLM provider** (`model.provider: openai-codex`): authenticate **inside the container** — `agx exec <name> -- hermes auth add openai-codex --type oauth --no-browser` (device-code flow; open the URL on any browser logged into your ChatGPT account). Hermes owns that credential and its refresh cycle in the agent's `/opt/data/auth.json`. The toolkit no longer mounts `<data-dir>/.codex` into the runtime container: the old "import bridge" shared one single-use OAuth refresh chain between the host file and the agent, so refreshing either invalidated the other. Expect the subscription chain to die every few weeks anyway (upstream bug) — set `fallback_providers` and `agx doctor-cron install --mail …`.
2. **As a coding skill** (the bundled `autonomous-ai-agents/codex` skill): `agx codex skill-enable <name>` would build a sandbox image with Codex CLI baked in and point the agent's `terminal.docker_image` at it, so `codex` runs in Hermes' sandbox container rather than in the agent. **Currently refused:** Hermes' docker sandbox doesn't work under agx (see the [threat model](/agx/concepts/threat-model/#1-no-docker-socket-in-agent-containers)). The skill itself also works without the sandbox, given the `codex` CLI and a login inside the agent's container; agx doesn't set that up.

OpenClaw bundles its own Codex plugin; the toolkit does **not** mount Codex into OpenClaw. Run `openclaw models auth login --provider openai --device-code` inside the container after creation.
