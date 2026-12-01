---
title: "Codex authentication"
description: "Authenticate a Hermes agent's openai-codex provider, handle its expiry, OpenClaw's own Codex login, and the (currently refused) Codex skill."
sidebar:
  order: 7
---

How the two Codex paths work, and why they are authenticated separately, is explained in [Codex integration](/agx/concepts/codex-integration/).

## Codex as a Hermes agent's LLM provider — auth, expiry, recovery

Authenticate the `openai-codex` provider **inside the container**; the toolkit-scoped `.codex` is not involved:

```bash
agx exec coder -- hermes auth add openai-codex --type oauth --no-browser   # prints URL + code
agx exec coder -- hermes auth list openai-codex                            # shows pooled credentials
agx exec coder -- hermes auth remove openai-codex 1                        # drop an exhausted one
```

Symptom of a dead credential: the agent answers *"Provider authentication failed. Check the configured credentials; raw provider details are in the gateway logs."*, `agx logs coder` shows `HTTP 401 … token_expired` / `token_invalidated`, and `agx doctor` reports `coder.credential_pool: fail`. ChatGPT-subscription OAuth chains die every 1–3 weeks (upstream Hermes #65346, unresolved) — plan for it rather than around it:

- **Keep answering:** `fallback_providers` in the agent's `config.yaml` (a cheap OpenRouter model; Hermes fails over immediately on 401/403).
- **Hear about it within 15 min:** `agx doctor-cron install --mail you@example.org` (see [doctor-cron](/agx/how-to/doctor-cron/)).
- **Re-auth from anywhere:** the device-code URL works from a phone browser; with `agx tailscale up` + an SSH app you can run the `hermes auth add` line from the phone too.
- **Never** use `agx codex login` "for the agent": that login only feeds the Codex sandbox skill. The agent's provider credential is a separate login owned by Hermes (see [codex-integration](/agx/concepts/codex-integration/)).

## OpenClaw

OpenClaw bundles its own Codex plugin — run `openclaw models auth login --provider openai --device-code` *inside* the OpenClaw container instead:

```bash
agx exec personal -- openclaw models auth login --provider openai --device-code
```

## Codex skill (Hermes only)

**`skill-enable` currently refuses.** It installs Codex into Hermes' docker sandbox (`terminal.backend: docker`), which doesn't work under agx ([threat model](/agx/concepts/threat-model/#1-no-docker-socket-in-agent-containers)). `skill-disable` still restores the sandbox image of an earlier enable (it leaves `terminal.backend` alone; `agx doctor` says how to switch it back to `local`). What enabling does once the sandbox works:

```bash
agx codex skill-enable coder    # build sandbox image with Codex baked in
agx codex skill-disable coder   # restore original sandbox image
```

The first call slugifies the agent's current `terminal.docker_image` and builds `agents/hermes-sandbox-codex:<sha256[:12]>`. The state file at `<data-dir>/.codex-skill/<name>.json` remembers the original image so `skill-disable` can restore it exactly. The skill reads the toolkit-scoped `<data-dir>/.codex` (`agx codex login`); this is the ONLY thing that file is for.
