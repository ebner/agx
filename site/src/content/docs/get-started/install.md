---
title: "Install agx"
description: "Requirements, installing the host CLI, and bringing up the VM and a first agent."
sidebar:
  order: 1
---

agx is a host-side Python CLI. You install it on the machine that will run the agents; it then creates the VM (or, on `bare_metal`, uses the host's rootless Docker) and everything inside it. Which backend you get, and why, is covered in [Backends](/agx/how-to/backends/) and the [recommended setups](/agx/setups/linux-libvirt/).

## Requirements

- A Linux or macOS host with Python 3.11+.
- **Linux** (default backend `libvirt`): the KVM/libvirt stack, and your user in the `libvirt` group (log in again afterwards). `agx vm init` checks all of this and names whatever is missing.
  ```bash
  sudo apt install libvirt-clients libvirt-daemon-system virtinst genisoimage \
                   cloud-image-utils openssh-client qemu-utils qemu-system-x86 ovmf virtiofsd
  sudo usermod -aG libvirt $USER
  ```
- **macOS** (default backend `multipass`): [Multipass](https://canonical.com/multipass) (`brew install --cask multipass`).
- The VM defaults to 4 vCPUs, 8 GB RAM and a 25 GB disk (`agx vm init --cpus/--memory/--disk`). For `bare_metal`, see the [bare-metal setup](/agx/setups/bare-metal-llm-box/).

## Quickstart

```bash
# 1. Install the host-side CLI. pipx puts `agx` on your PATH in an isolated
#    environment (macOS: `brew install pipx` first if missing).
pipx install git+https://github.com/ebner/agx.git
# For development: git clone https://github.com/ebner/agx.git && cd agx && pipx install -e .

# 2. (Optional) Install Codex CLI on the host if you want a toolkit-scoped Codex account
npm install -g @openai/codex

# 3. Bring up the VM. Pick a host path for all agent state — duplicity or whatever
#    host backup you run will back this up directly.
#
#    Without --backend, Linux gets libvirt and macOS gets multipass.
#
#    For SQLite-heavy use (Hermes' kanban/sessions/insights stores use SQLite
#    WAL, which doesn't work reliably across the VM's shared folder — virtiofs
#    or 9p), pass --data-dir-in-vm so per-agent state lives on the VM's ext4
#    disk where WAL is native. The host then sees agent state only via
#    `agx export` archives (next step below shows how to schedule those for
#    multi-times-a-day backups).
agx vm init --data-dir /data/agents                      # files live on the host
agx vm init --data-dir /data/agents --data-dir-in-vm     # SQLite WAL works; files visible only via archives
agx vm init --backend bare_metal --data-dir /data/agents # Linux only: no VM — see the Backends guide

# 4. (Optional) Authenticate a toolkit-scoped Codex account for the Codex *sandbox skill*, separate from your personal ~/.codex/
#    (a Hermes agent's openai-codex LLM provider is authenticated inside the container instead — see Codex integration on the docs site)
agx codex login

# 5. Create your first Hermes agent and run the setup wizard. `create` starts on
#    the newest upstream release (offline: the configured default; --pinned /
#    --image-tag to choose) and pins that exact tag.
agx create coder --type hermes --setup

# 6. Create an OpenClaw agent
agx create personal --type openclaw --setup

# 7. Schedule host-side backups. One crontab entry per time; replaces
#    any prior toolkit-managed entries on re-install.
agx export-cron install --time 02:30                     # once a day
agx export-cron install --time 02:30,14:30               # twice a day
agx export-cron install --time 02:30,08:30,14:30,20:30   # 6-hourly
agx export-cron status

# 8. Day-to-day
agx list
agx doctor
agx logs coder -f
agx exec coder -- hermes chat
```

For the full lifecycle — Hermes profiles vs. personalities vs. skills, connecting to Slack / WhatsApp / Mattermost / Matrix, and the OpenClaw flow — continue with [Your first agent](/agx/get-started/first-agent/).

## From a source checkout

Working on agx itself, or installing from a clone:

```bash
# Install the host CLI (PEP 668-aware; works on Homebrew / Debian / Ubuntu 24+).
pipx install -e .                 # macOS: brew install pipx first if missing
# or use a venv: python3 -m venv .venv && source .venv/bin/activate && pip install -e .

# (Optional) Codex CLI on host — only needed for `agx codex login` (the Codex sandbox skill)
npm install -g @openai/codex

# Bring up the VM (libvirt on Linux, multipass on macOS; --backend overrides).
# Pick any path your duplicity (or other host backup) covers.
agx vm init --data-dir /data/agents

# (Optional) Authenticate the toolkit-scoped Codex account (only for the Codex sandbox skill;
# an agent's openai-codex LLM provider is authenticated in-container with `hermes auth add`)
agx codex login

# Create your first Hermes agent, run the wizard
agx create coder --type hermes --setup
```
