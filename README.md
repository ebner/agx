# `agx` — run AI agents on hardware you own

[![CI](https://github.com/ebner/agx/actions/workflows/ci.yml/badge.svg)](https://github.com/ebner/agx/actions/workflows/ci.yml)
[![Docs](https://img.shields.io/badge/docs-ebner.github.io%2Fagx-0f766e)](https://ebner.github.io/agx/)
[![Python](https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13%20%7C%203.14-blue)](https://github.com/ebner/agx/blob/main/pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](https://github.com/ebner/agx/blob/main/LICENSE)

`agx` runs a few long-lived AI agents — [Hermes Agent](https://github.com/NousResearch/hermes-agent) by Nous Research and [OpenClaw](https://github.com/openclaw/openclaw) — on hardware you own. Each agent gets its own rootless Docker container, all inside one VM, with pinned images, upgrades that can roll back, health checks with mail alerts, and scheduled exports of each agent's state to a directory your regular backup covers.

**Documentation: https://ebner.github.io/agx/**

<p align="center">
  <img src="https://raw.githubusercontent.com/ebner/agx/main/site/src/assets/diagrams/hero.svg" width="900" alt="Architecture: the agx CLI on your host drives one VM, the outer trust boundary. Inside it, rootless Docker runs one container per agent, the inner boundary, plus optional Firecrawl, local inference and Honcho memory services. The host data dir, mounted into the VM, holds all agent state and is covered by your host backup. An optional tailscaled puts the VM on your tailnet.">
</p>

The CLI runs on your host and drives one VM, the outer trust boundary. Inside it, rootless Docker runs one container per agent (the inner boundary), plus optional sibling services such as self-hosted Firecrawl and local inference. All agent state lives in one host directory, mounted into the VM, so your existing backup covers it.

## Why agx

- **Two boundaries, not one.** The VM is the outer boundary and one rootless container per agent the inner one; an agent that escapes its container is still inside the VM.
- **No Docker socket in agents.** No agent container gets the Docker socket, which would hand it the whole daemon and every other agent's data.
- **Pinned images, upgrades that roll back.** Exact image tags, never `:latest`. `agx upgrade` snapshots the agent's data (and the VM) first, runs the health checks, and rolls back on failure.
- **Health checks that mail you.** `agx doctor` checks the VM, the mount, Docker and each agent; `agx doctor-cron` mails you when a check turns red, and when upstream ships a release.
- **Your backup, your disk.** By default all agent state lives in one host directory your backup (borg, restic, duplicity) already covers, and `agx export-cron` adds clean per-agent archives. With `--data-dir-in-vm` the live state is on the VM's disk instead, so scheduled `agx export-cron` archives are what your backup must capture.

## Quickstart

```bash
pipx install git+https://github.com/ebner/agx.git   # the host-side CLI (Python 3.11+)
agx vm init --data-dir /data/agents                 # libvirt VM on Linux, Multipass on macOS
agx create coder --type hermes --setup              # newest Hermes release, then its setup wizard
agx export-cron install --time 02:30                # nightly archives into <data-dir>/backups/
agx doctor                                          # health checks
agx exec coder -- hermes chat                       # talk to it
```

Requirements, the libvirt packages and the full walk-through: [Install agx](https://ebner.github.io/agx/get-started/install/) and [Your first agent](https://ebner.github.io/agx/get-started/first-agent/).

## Backends

| Backend | Host | Outer trust boundary |
|---|---|---|
| `libvirt` | Linux (default) | A KVM/qemu VM, data dir shared over virtiofs; experimental GPU passthrough |
| `multipass` | macOS (default), Linux | A Multipass VM |
| `bare_metal` | Linux, opt-in | **None — the host.** Containers run on the host's rootless Docker; for single-user workstations and dedicated LLM boxes only |

All three run the same commands; the differences are in [Backends](https://ebner.github.io/agx/how-to/backends/).

## Security model

The VM is the outer trust boundary and one rootless container per agent the inner one; under `bare_metal` the host itself is the boundary. Agent containers never get the Docker socket, so Hermes' docker sandbox isn't available and the LLM's tools run inside the agent's own container. The web UI is off by default and, once published beyond loopback, must require sign-in, which `agx doctor` checks. `agx web` serves it over HTTPS under your own domain on the tailnet, behind a proxy that routes an agent only after proving its sign-in works. Details: [threat model](https://ebner.github.io/agx/concepts/threat-model/).

## Start here

| Goal | Page |
|---|---|
| Install and create a first agent | [Install agx](https://ebner.github.io/agx/get-started/install/) |
| A Linux desktop or server | [Linux (libvirt)](https://ebner.github.io/agx/setups/linux-libvirt/) |
| A Mac | [macOS (Multipass)](https://ebner.github.io/agx/setups/macos-multipass/) |
| A dedicated LLM box with a GPU | [Bare metal](https://ebner.github.io/agx/setups/bare-metal-llm-box/) |
| Reach the agents from your phone | [Remote access with Tailscale](https://ebner.github.io/agx/setups/remote-tailscale/) |
| One assistant for a household | [A family assistant](https://ebner.github.io/agx/setups/family-assistant/) |
| Upgrade or roll back | [Upgrade, roll back, prune](https://ebner.github.io/agx/how-to/upgrade-rollback-prune/) |
| Back up | [Backups and exports](https://ebner.github.io/agx/how-to/backups-export/) |
| Every command | [Command overview](https://ebner.github.io/agx/reference/commands/) and [CLI reference](https://ebner.github.io/agx/reference/cli/) |
| How it compares to other ways of running Hermes or OpenClaw | [Landing page](https://ebner.github.io/agx/#how-agx-compares) |

## Status

A personal, single-maintainer project that the author runs daily. The `libvirt` backend (the Linux default) is the most exercised path; `multipass` (the macOS default) has seen less testing, GPU passthrough is still experimental, and `bare_metal` is opt-in. Before 1.0, expect breaking changes — run `agx reseat <name>` after upgrading the toolkit. Issues and pull requests are welcome and handled on a best-effort basis.

Supported agents: Hermes Agent and OpenClaw, from their official images. Most day-2 tooling is Hermes-shaped; see [Hermes and OpenClaw](https://ebner.github.io/agx/concepts/hermes-vs-openclaw/). The architecture rules and their rationale live in the [architecture page](https://ebner.github.io/agx/concepts/architecture/) and [`AGENTS.md`](https://github.com/ebner/agx/blob/main/AGENTS.md) (the engineering guide, also used by AI coding assistants).

## Contributing, security, license

- Contributing: bug reports and feature requests are welcome as [issues](https://github.com/ebner/agx/issues); pull requests are limited to collaborators. See [CONTRIBUTING.md](https://github.com/ebner/agx/blob/main/CONTRIBUTING.md) and the [Code of Conduct](https://github.com/ebner/agx/blob/main/CODE_OF_CONDUCT.md).
- Security issues: please report privately, see [SECURITY.md](https://github.com/ebner/agx/blob/main/SECURITY.md).
- License: [MIT](https://github.com/ebner/agx/blob/main/LICENSE).

agx is an independent project. It is not affiliated with or endorsed by Nous Research, the OpenClaw project, OpenAI, Anthropic, Docker Inc. or Canonical; product names are trademarks of their respective owners.
