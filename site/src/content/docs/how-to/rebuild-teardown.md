---
title: "Rebuild or tear down the VM"
description: "Recreate the VM without losing agent state (disk shrink, Ubuntu bump, a wedged VM), or remove it."
sidebar:
  order: 13
---

## Rebuilding the VM (disk shrink, Ubuntu bump, wedged-VM recovery)

`agx vm resize` handles grow operations in place. The cases it can't:

- **Disk shrink** — multipass refuses; the only way to a smaller disk is destroy + re-init.
- **Bump the Ubuntu release** (e.g. 24.04 → 26.04 once Docker CE supports it).
- **The VM is wedged** — bootstrap stuck, kernel borked, network plumbing wrong — and you want a clean slate without losing agent state.

`agx vm rebuild` is the journaled, non-destructive flow for all three:

```bash
agx vm rebuild --disk 30                         # shrink (or grow) disk; keep other sizing
agx vm rebuild --ubuntu-release 26.04            # try a newer release
agx vm rebuild --cpus 4 --memory 4               # downsize the whole VM
agx vm rebuild                                   # same sizing as today (effectively a clean-room reboot)
```

Phases (each idempotent, journaled at `<data-dir>/.journal/rebuild-<vm>-<utc>.json`):

| phase | what it does |
|---|---|
| `staged_exports` | `agx export` every agent into `<data-dir>/.rebuild-staging/` |
| `vm_destroyed` | `multipass delete --purge` the old VM |
| `vm_initted` | fresh `agx vm init` with the (overridden or kept) sizing |
| `state_restored` | `agx import` each agent from its staging archive |
| `honcho_reattached` | if [Honcho](/agx/how-to/honcho/) is installed: bring it up on the new VM (its data stayed on the host) through the usual checks, before the agents start. Required: a failure leaves the rebuild resumable |
| `services_started` | `docker compose up -d` each service |
| `sidecars_started` | re-up the project-scoped sidecar stacks (firecrawl, ollama, llama-cpp model services) — their containers lived only in the old VM's engine. Best-effort: a sidecar that fails to come back warns with the manual command and never fails the rebuild |

If something crashes mid-rebuild, re-running `agx vm rebuild` picks up where the journal left off. The staging dir is left in place after success so you can inspect; safe to `rm -rf <data-dir>/.rebuild-staging/` once `agx doctor` is green.

## Tearing down

```bash
agx export --all               # bag everything
agx vm destroy                 # prompts to run `export --all` first unless --yes
agx vm destroy --yes           # skip both the export offer and the destroy prompt
agx vm destroy --export-first  # always export before destroying
```

`vm destroy` does not touch `<data-dir>` or `~/.codex`. Honcho's database, secrets and backups stay
in the data dir; after `agx vm init`, `agx honcho up` brings the stack back. To reset completely, manually `rm -rf <data-dir>` afterward (irreversible).
