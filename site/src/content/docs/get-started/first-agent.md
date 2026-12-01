---
title: "Your first agent"
description: "Create a Hermes agent, give it a personality and skills, connect it to a messaging platform, then run, back up and upgrade it."
sidebar:
  order: 2
---

This walks the full lifecycle for one Hermes agent and one OpenClaw agent: create → personality → skills → messaging-platform connection → daily use → upgrade → tear-down. If you just want the cheat sheet, see [runbook.md](/agx/how-to/upgrade-rollback-prune/).

## Create the agent

```bash
agx create coder --type hermes --setup
```

`--setup` chains `hermes setup`, which is the interactive wizard for model provider, terminal backend, gateway, etc. If you pick `openai-codex` as the model provider, authenticate it inside the container afterwards: `agx exec coder -- hermes auth add openai-codex --type oauth --no-browser` (device-code URL + code, any browser logged into your ChatGPT account). `agx codex login` is unrelated — it only feeds the optional Codex *sandbox skill*.

## Customize the personality

The agent's files are owned by a rootless-Docker subuid, so you can't open them from the host directly. Edit `SOUL.md` through the container with `agx edit`:

```bash
agx edit coder SOUL.md
```

To browse the agent's files from the host, `agx access mount coder` mounts a view of them (read-only by default); see [Agent files and host folders](/agx/how-to/files/).

Or run the wizard:

```bash
agx exec coder hermes setup --section agent
```

For a session-only experiment, drop into the agent and use the built-in presets:

```bash
agx exec coder hermes chat
> /personality concise
> /personality technical
```

To define a custom named personality that survives sessions, add it to the agent's `config.yaml` (`agx edit coder config.yaml` validates it before writing):

```yaml
agent:
  personalities:
    codereviewer: |
      You are a meticulous code reviewer. Be specific, cite line numbers, prefer
      small reversible suggestions over rewrites.
```

Then `/personality codereviewer` inside the session.

## Install skills

Browse or search the registry from inside the agent:

```bash
agx exec coder hermes skills browse
agx exec coder hermes skills search kubernetes
```

Install from any of the supported sources:

```bash
# bundled / official
agx exec coder hermes skills install official/security/1password

# GitHub path
agx exec coder hermes skills install openai/skills/k8s

# direct URL
agx exec coder hermes skills install https://example.com/path/SKILL.md
```

Skills land in `<data-dir>/coder/.data/skills/<skill-id>/` on the host, so duplicity backs them up alongside the rest of the agent. List, update, uninstall:

```bash
agx exec coder hermes skills list
agx exec coder hermes skills check        # any upstream changes?
agx exec coder hermes skills update
agx exec coder hermes skills uninstall <skill-id>
```

Skills are **profile-scoped** inside Hermes. With one container per agent you don't have to think about this — each toolkit agent has its own skill set. With several profiles in one container you'd run `hermes -p <profile> skills install ...`.

Most skills that talk to a third-party service need an API key. Wire one in per-agent — never in the project-level `.env`. (Exception: Firecrawl can be self-hosted via `agx firecrawl up` — see [Self-hosted Firecrawl](/agx/how-to/firecrawl/). No per-agent setup needed, every agent picks it up automatically.)

```bash
# prompts for the value (hidden, never printed back)
agx secret set coder FIRECRAWL_API_KEY

# or pass it on the command line (visible in shell history)
agx secret set coder FIRECRAWL_API_KEY fc-xxxxx

agx secret list coder         # names only
agx secret unset coder FIRECRAWL_API_KEY
agx secret clear coder        # wipe all
```

Secrets land in `<data-dir>/coder/.env` and become container env vars on the next restart (which `secret set` handles automatically). The Firecrawl skill — like every skill following the standard convention — reads `os.environ['FIRECRAWL_API_KEY']`, no further configuration needed.

## (Optional) Pick a memory backend

By default Hermes uses built-in memory (`MEMORY.md` / `USER.md`). For
longer-lived semantic recall the toolkit ships three managed backends:

```bash
agx memory list
```

| Plugin       | Tier             | What it needs                                                |
|--------------|------------------|--------------------------------------------------------------|
| `holographic`| in-process       | nothing — works with Codex auth alone, fully local           |
| `mem0`       | in-process       | Ollama (recommended) or an `OPENAI_API_KEY`                  |
| `openviking` | sibling-service  | Ollama (or any OpenAI-compatible endpoint)                   |

`holographic` is the easiest starting point: no extra services, no extra
credentials, no network calls. On Hermes v0.22.0 and later it comes from
the Hermes plugin catalog, so `enable` asks before installing it into
the agent.

```bash
agx memory enable holographic coder
```

The built-in files stay on underneath any backend, and they have size
caps — see [Memory backends](/agx/how-to/memory/) before an agent's memory
fills up.

`mem0` and `openviking` can only be wired by agx on Hermes images before
v0.22.0; on newer images set them up inside the agent with
`agx exec coder -- hermes memory setup mem0` (their catalog plugins read
their own settings). On older images they need an embeddings + LLM provider. The toolkit
talks to whichever **existing** Ollama instance (or OpenAI-compatible
service) you already run — it does not start one for you:

```bash
# point the toolkit at an Ollama you already run (host, LAN, Tailscale,
# or a hosted vendor — but not `localhost`, which the VM can't reach)
agx ollama configure --url http://10.20.30.1:11434

# now use it
agx memory enable mem0 coder           # in-process inside Hermes
agx memory enable openviking coder     # sibling docker service
```

For a hosted OpenAI-compatible endpoint with bearer-token auth, pass
`--api-key` — it lands in `<data-dir>/.env`, never in `config.toml`:

```bash
agx ollama configure --url https://api.groq.example/v1 --api-key gsk_…
```

Switch backends with `agx memory disable coder` followed by another
`enable`. `agx memory status` shows what's wired and (for
holographic) flags the SQLite-on-9p / missing-NumPy risks described in
`AGENTS.md`.

## Connect to a messaging platform

Hermes ships a *messaging gateway* (`hermes gateway`) plus a few platform-specific subcommands. Coverage and the exact flow depend on the platform.

**Slack** (officially supported):

```bash
# generate a Slack app manifest you paste into api.slack.com → Create an app
agx exec coder hermes slack

# configure the gateway with the bot token from your new Slack app
agx exec coder hermes setup --section gateway

# start the gateway as a background service inside the container
agx exec coder hermes gateway start
agx exec coder hermes gateway          # status / live runtime
```

**WhatsApp** (officially supported):

```bash
agx exec coder hermes whatsapp         # pairing code flow
```

**Mattermost, Matrix, Discord, Teams, IRC, email, SMS and more** ship with Hermes as bundled platform plugins (v0.21.6 includes discord, email, google_chat, irc, matrix, mattermost, slack, sms, teams, telegram and whatsapp, among others). Configure them with `agx setup coder` or by following the [Hermes messaging docs](https://hermes-agent.nousresearch.com/docs). For a platform that isn't bundled, search the skill registry (`agx exec coder hermes skills search <platform>`) or write a gateway adapter — see *Adding a platform* in the Hermes developer guide.

### Networking considerations

Ports the toolkit publishes are bound to `127.0.0.1` in the VM; nothing is reachable from outside unless you publish it yourself in the override file. That's fine for:

- Bot integrations using outbound websockets / long-polling (Slack Socket Mode, Discord gateway, Mattermost websocket, Matrix federation client) — no inbound port needed.
- Cloud-hosted webhooks that POST to a public URL — needs a tunnel (Cloudflare Tunnel, ngrok, tailscale-funnel) which terminates on the host and forwards into the VM.

If a connector strictly needs an inbound port on a public interface, expose it via `<data-dir>/docker-compose.override.yml`:

```yaml
services:
  hermes-coder:
    ports:
      - "127.0.0.1:8642:8642"   # Hermes API server — keep on loopback
      - "8765:8765"             # gateway webhook — only if you understand the exposure
```

## Use the agent

```bash
agx exec coder hermes chat                           # interactive
agx exec coder hermes chat -q "summarize today's PRs"  # one-shot, no TTY
agx exec coder -- hermes webapp --status            # where the web UI is served, once enabled
```

The browser UI is the gateway's **Webapp** (Hermes v0.23.4+). It is off by default; turning it on means publishing a port and configuring sign-in — see [The web UI](/agx/how-to/web-ui/). `agx doctor` checks that any web UI reachable beyond loopback requires sign-in.

## Monitor, debug

```bash
agx logs coder -f                  # follow container stdout/stderr
agx doctor coder                   # health: VM, mount, socket, Hermes itself
agx exec coder hermes status       # Hermes' own view of auth, gateway, model
agx exec coder hermes doctor       # Hermes' deeper diagnostics
agx exec coder hermes sessions     # list / export / delete past chats
agx exec coder hermes insights     # token/cost/activity report
```

## Back up

If you trust your host backup (duplicity, restic, …) over `<data-dir>`, you're already covered. For an explicit crash-consistent point-in-time:

```bash
agx export coder                    # → <data-dir>/backups/coder-<utc>.tar.zst
agx export --all
agx export-cron install --time 02:30
```

Heads-up on retention: the default backups dir is a rolling window — each export prunes the agent's archives down to the newest `[export_cron].keep_last` (default 14). Long-term history is your host backup's job; see the [runbook's retention section](/agx/how-to/backups-export/#backup-retention).

## Upgrade

```bash
agx outdated                  # who's behind upstream? (read-only)
agx upgrade coder             # bring coder to the latest upstream release
agx upgrade coder --tag v1.2.4   # or pin an explicit tag
agx upgrade coder --recreate  # force-refresh at the current pin (no version change)
```

Bare `agx upgrade <name>` implicitly resolves the latest upstream tag from GitHub Releases (like `apt upgrade`) and no-ops — no snapshots, no downtime — when the agent is already there. When there is work to do, it takes both a VM snapshot and a host-side `.tar.zst` of the agent's state before touching anything, then pulls, recreates, runs `hermes config migrate`, and runs `agx doctor`. If doctor fails, the toolkit auto-rolls-back. An interrupted upgrade resumes on re-run from its journal, targeting the tags recorded when it began. To roll back manually later:

```bash
agx rollback coder --yes
agx rollback coder --snapshot coder-20260512T120000Z.tar.zst
```

## Rename, remove, tear down

```bash
agx rename coder reviewer           # container + data-dir move atomically
agx remove coder                    # prompts; --export-first to bag it first
agx vm destroy --yes                # whole VM gone; <data-dir> on host untouched
```

`vm destroy` is intentionally non-destructive of host state — `<data-dir>` and your personal `~/.codex/` survive. If you want to wipe everything, `rm -rf <data-dir>` after destroying the VM.

## Day-to-day commands

```bash
agx list                      # what's running
agx doctor                    # health
agx logs coder -f             # follow logs
agx exec coder                # TTY shell in the container
agx exec coder hermes chat    # straight into Hermes
agx export coder              # archive into <data-dir>/backups/
```

## OpenClaw — same lifecycle, different commands

OpenClaw uses its own bundled Codex plugin and onboarding flow:

```bash
agx create personal --type openclaw --setup
agx exec personal openclaw models auth login --provider openai --device-code
agx exec personal openclaw chat
agx logs personal -f
agx remove personal
```

The toolkit does **not** mount Codex auth into OpenClaw — OpenClaw's plugin manages it itself. Don't try to "share" your toolkit-scoped Codex with OpenClaw via mounts; you'll end up with two managers fighting over the same `auth.json`.
