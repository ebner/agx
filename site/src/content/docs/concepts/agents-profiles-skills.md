---
title: "Agents, profiles and skills"
description: "What one toolkit agent is, how Hermes profiles, personalities and skills differ, and how profiles work inside one container."
sidebar:
  order: 4
---

## The model

One toolkit-managed *agent* = one Docker container = one Hermes (or OpenClaw) installation with its own `$HERMES_HOME` bind-mounted at `<data-dir>/<name>/.data/`. The host CLI never talks to the in-VM Docker daemon directly — it goes through the configured VM backend (`libvirt` by default on Linux, driving the VM via `virsh` + ssh/scp; `multipass` by default on macOS; `bare_metal` skips the VM entirely — see [Backends](/agx/how-to/backends/)).

```
host                       Multipass VM                     container
─────────────────────────  ──────────────────────────────   ──────────────────────────
<data-dir>/coder/.data/ ↔  /home/ubuntu/agents/coder/.data ↔ /opt/data   ($HERMES_HOME)
```

## Three concepts that are easy to confuse

Hermes uses three terms that all sound related but aren't. Get this straight up front and the rest is easy.

| Concept | What it is | Where it lives | How you change it |
|---|---|---|---|
| **Profile** | A state-isolated Hermes instance — its own `$HERMES_HOME` with its own auth, sessions, skills, config, memories, cron jobs. Isolates *state*, not *privileges* — see [below](#working-with-hermes-profiles-inside-one-container) | `$HERMES_HOME/profiles/<name>/` inside the container | `hermes profile {list,create --clone,use,delete,rename,export,import,install}` |
| **Personality** | The agent's persistent voice / identity — slot #1 of the system prompt | `$HERMES_HOME/SOUL.md` | Edit `SOUL.md` directly, or `hermes setup --section agent` |
| **Skill** | A folder of procedural knowledge an agent loads on demand (Anthropic's open Agent-Skills format) | `$HERMES_HOME/skills/<skill-id>/SKILL.md` | `hermes skills {browse,install,update,uninstall}` |

Also: `/personality <name>` inside an interactive Hermes session is a **temporary** overlay (preset like `concise`, `technical`, `kawaii`, … or a custom one defined in `config.yaml`). It doesn't modify `SOUL.md`.

How many agents to run, and when a profile or a second container earns its keep, is the subject of [A family assistant](/agx/setups/family-assistant/).

## Working with Hermes profiles inside one container

Upstream Hermes treats profiles as full production agents — each one a complete `$HERMES_HOME` with its own `config.yaml`, `.env`, `SOUL.md`, sessions, memories, skills, and cron jobs. Within this toolkit, use them freely for **interactive** work: scratch personas, A/B tests, state-contained experiments, trying profile distributions (see [A family assistant](/agx/setups/family-assistant/) for when each earns its keep). Profiles can run their own messaging gateways too; the last subsection below covers how the toolkit supports that.

```bash
# create a profile that clones the default's config, .env, SOUL.md and skills, then diverges
agx exec coder hermes profile create scratch --clone default

# use it
agx exec coder hermes -p scratch chat
agx exec coder hermes -p scratch skills install official/codereview/standards
agx exec coder hermes -p scratch setup --section agent      # different SOUL.md

# day-to-day
agx exec coder hermes profile list
agx exec coder hermes profile rename scratch reviewer
agx exec coder hermes profile export reviewer -o /opt/data/reviewer.zip
agx exec coder hermes profile delete reviewer
```

Worth knowing before you lean on them:

- **Backups cover profiles automatically.** Profile data lives at `<data-dir>/coder/.data/profiles/<profile-name>/` on the host, so `agx export coder` and your host backup cover all profiles inside that container.
- **Two clone flavors.** `--clone` copies config, `.env`, `SOUL.md`, and skills. `--clone-all` additionally copies memories, cron jobs, and plugins — but never per-profile history (`state.db`, `backups/`, `checkpoints/`), which can reach tens of GB. Because `--clone` copies `.env`, a cloned profile inherits the default's bot token — harmless, since Hermes refuses to start a second gateway on a token already in use.
- **Toolkit commands target the default profile unless you pass `--profile`.** `agx secret set/unset/clear` (the `terminal.env_passthrough` half — the `.env` half is container-wide), `agx model use`, `agx memory enable/disable` (holographic and mem0; openviking is per agent) and `agx conversations` all take `--profile <name>`; `agx profile list <agent>` shows what exists. Doctor's `web_access` check covers every profile's Webapp (any listener outside loopback must require sign-in), and doctor sweeps all profile configs. Creating and deleting profiles stays with Hermes: `agx exec <agent> hermes profile create <name>`.
- **No privilege isolation between profiles.** Same container, same uid, same filesystem access; tool subprocesses share the real `HOME` across profiles by default (`terminal.home_mode: profile` opts a profile's tools into `$HERMES_HOME/home` instead). The container is the security boundary, not the profile.
- **`hermes update` upgrades all profiles at once.** Profiles share the installation, so there's no per-profile version pinning or canarying — that's a per-container property ([criterion 3](/agx/setups/family-assistant/#earn-a-separate-toolkit-agent-container-when)).

### Profile + gateway: works, with tier-1 toolkit guardrails

Upstream supports concurrent per-profile gateways — in the official image each profile's gateway is a dynamically registered, s6-supervised service (each bound to its own bot token, enforced), and upstream's default topology is one container running all of them.

A 2026-07 spike (Hermes v2026.7.7.2, libvirt backend, virtiofs-mounted data dir) verified the mechanics work in this toolkit's containers too: `hermes profile create` registers the s6 slot live and pre-creates the gateway log dir (`/opt/data/logs/gateways/<profile>/`) as the `hermes` user — defusing the rootless root-`mkdir`-on-shared-mount class that bit the default gateway — the profile gateway and its cron scheduler run supervised, and the running set auto-resumes after container restarts and recreates via each profile's `gateway_state.json`.

The toolkit backs this with two guardrails (GH #6 tier 1):

- The cont-init hook pre-creates **every existing profile's** gateway log dir on each container boot, not just the default's. This covers restored or imported data dirs, which arrive without the log tree and would otherwise hot-loop the log service. Restart the agent after restoring an archive (or after creating a profile you plan to gateway-expose) so the hook runs.
- `agx doctor` warns when a profile whose `gateway_state.json` wants `running` has its s6 service down or its log service flapping, with the remediation in the message.

Management goes through the same commands as for the default profile, with `--profile <name>` (see the list above). Two things to keep in mind:

1. **Bot tokens.** Independent profile gateways need one bot account each; Hermes' multiplexed mode (`profile_routes`) lets one token serve several profiles instead.
2. **Web UI.** One web UI — the default profile's Webapp, or on older setups the dashboard slot (`HERMES_DASHBOARD=1`) — serves all profiles in the container, switching per request; no extra ports needed.

If a second gateway-exposed persona is worth a bot token, it's usually worth a container: `agx create <name> --type hermes` buys full doctor coverage, independent upgrade/rollback, resource caps, and a real isolation boundary. The sweet spot for profile gateways is a **pod**: several same-trust-domain personas sharing one container, with containers still separating trust domains.

## Common questions

**Q: I want a different LLM provider per persona — separate agent or profile?**
Separate toolkit agent. The provider is per-`$HERMES_HOME` and lives in `config.yaml`, so profiles technically support it, but providers usually come with different cost/privacy/upgrade profiles you'll want to track separately anyway.

**Q: Can one Mattermost bot route incoming messages to different personas based on channel or sender?**
Yes, since Hermes v2026.8: the multiplexed gateway's `profile_routes` let one bot token serve several profiles, routed by guild, chat or thread id (one unsafe security setting in any routed profile stops the whole multiplexer). Independent profile gateways, by contrast, each need their own bot token. The options:
1. **One bot, topical skills** (simplest): the bot has one neutral voice and loads finance/family/health skills as the conversation calls for them.
2. **One bot, `/personality` overlay**: interactive users can switch the bot's voice mid-session with `/personality <name>` — but it doesn't auto-switch by channel.
3. **One bot, several profiles, multiplexed routing** (`profile_routes`): a profile per channel or chat, each with its own state and secrets, all at the same trust level.
4. **One bot per persona, one toolkit agent per bot**: real separation, real cost (multiple bot users).

**Q: Where does Codex auth live for a Hermes agent that uses Codex as its LLM?**
In Hermes' own pooled auth store at `<data-dir>/coder/.data/auth.json` (`/opt/data/auth.json` in the container), written by `agx exec coder -- hermes auth add openai-codex --type oauth --no-browser`. The toolkit-scoped `<data-dir>/.codex/` is NOT involved any more — it used to be bind-mounted as an "import bridge", which tied the agent's credential to the host file's single-use OAuth refresh chain and got agents' tokens invalidated whenever the host copy refreshed. The subscription chain still dies every few weeks on its own (upstream Hermes #65346): set `fallback_providers` in the agent's `config.yaml` so it keeps answering, and `agx doctor-cron install --mail you@…` so you hear about it within 15 minutes; re-auth is the same one-liner, from any device with a browser (phone + `agx tailscale` + SSH works).

**Q: My agent needs an inbound webhook for Slack/Discord/Mattermost.**
Prefer the platform's outbound mode (Slack Socket Mode, Discord gateway, Mattermost websocket) — no inbound port required. If you truly need a webhook, terminate it on the host with a tunnel (Cloudflare Tunnel, tailscale-funnel) that forwards to `127.0.0.1:<vm-forwarded-port>`. Avoid binding `0.0.0.0` directly on the VM.

**Q: I broke `SOUL.md` and want the default back.**
`agx exec coder -- rm /opt/data/SOUL.md` — Hermes auto-creates a fresh one on next start. Existing files are never overwritten.

**Q: How do I migrate from a stand-alone Hermes install into a toolkit agent?**
Inside the agent: `hermes import <path-to-backup.zip>`. Put the backup somewhere visible to the container — e.g. through a read-write host view (`agx access mount coder --rw`, then copy it to `~/agents-view/coder/backup.zip`), then `agx exec coder hermes import /opt/data/backup.zip`.
