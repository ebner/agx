---
title: "Backends"
description: "Choosing between libvirt, Multipass and bare metal, switching backends, and running on arm64 / Raspberry Pi 5."
sidebar:
  order: 1
---

## Choosing a backend

All three backends run the same compose project through the same commands — `create`, `start`/`stop`, `logs`, `exec`, `setup`, `doctor`, `upgrade`/`rollback`, `export`/`import`, `reseat`, `secret`, `firecrawl`, `inference`, `model`, `memory`, `profile`, `edit` behave identically. What differs:

| | `multipass` | `libvirt` | `bare_metal` |
|---|---|---|---|
| Host OS | macOS (default), Linux | Linux (default) | Linux |
| Outer trust boundary | VM | VM | **none — the host** |
| Bootstrap | installs rootless Docker in the VM | same | **verify-only**: you install the prerequisites, the toolkit checks them |
| Container-log rotation | written by the bootstrap | same | **you** write `~/.config/docker/daemon.json` (`vm init` and `doctor` warn until you do) |
| GPU | none | vfio-pci passthrough | native (device flags via `docker-compose.override.yml`) |
| `--data-dir-in-vm` | yes | yes | n/a — state is always on the host fs |
| `vm stop`/`resize`/`rebuild` | yes | yes | no-op / refused |
| `vm snapshot`/`restore` | yes | yes (stop-cycle while the data dir is host-mounted) | refused — `agx export` + a host snapshot tool |
| Upgrade rollback point | VM snapshot + data tarball | same | data tarball only |
| `vm migrate-data` | yes | yes | refused |
| `tailscale` | yes (in the VM) | yes | refused — install Tailscale on the host yourself |
| `mount add` | VM share (multipass: ~30 s VM restart) + bind | virtiofs hot-attach + bind | direct bind of the host folder |
| `access mount` | yes (not with `--data-dir-in-vm`) | same | yes |

Pick `bare_metal` only where the host is already trusted (single-user workstation, dedicated LLM box) — see the [threat model](/agx/concepts/threat-model/). Setup guides: [libvirt](/agx/setups/linux-libvirt/), [Multipass](/agx/setups/macos-multipass/), [bare-metal](/agx/setups/bare-metal-llm-box/).

**One backend per host user.** `~/.config/agx/config.toml` selects exactly one backend, and the cron entries (`export-cron`, `doctor-cron`) are per-user singletons, so one user cannot run a VM deployment and a bare-metal deployment side by side. Two separate Linux users (each with its own config, data dir, crontab and rootless Docker) can — see [below](#running-a-vm-deployment-and-bare-metal-side-by-side).

## Migration between backends

Not automated. If you want to switch backends on an existing deployment:

1. `agx export --all` to capture every agent's data dir into `<data-dir>/backups/`.
2. `agx vm destroy --yes`.
3. `agx vm init --backend <new-backend> --data-dir <same-path>`.
4. `agx import <name> <archive>` for each archived agent.

The host data dir is backend-agnostic; only the VM provisioning changes.

**Sidecar stacks don't cross the migration.** Firecrawl (and in-VM
inference) containers live only in the *old* VM's Docker engine; the
compose blocks, project `.env`, postgres data, and per-agent wiring all
survive in the data dir, but the containers themselves don't — wired
agents' scrape calls fail connection-refused until you re-run
`agx firecrawl up` (and `agx inference up …`) in the new VM.
`agx doctor`'s `firecrawl_running` check flags exactly this state.
`up` reuses the digests pinned in `.firecrawl-state.json`; if the
state file was lost in the move, `up` reconstructs the pins from the
`@sha256:…` digests still in the compose `firecrawl-*` service blocks
rather than re-resolving upstream floating tags — a plain `up` never
turns into an unintended upgrade. (`agx vm rebuild` automates all
of this via its `sidecars_started` phase.)

## Running a VM deployment and bare-metal side by side

Not as one user. The toolkit reads exactly one config (`~/.config/agx/config.toml`, one `vm.backend`), and the `export-cron` / `doctor-cron` entries are per-user singletons in that user's crontab — a second install would replace the first.

Two Linux users on the same host can each run one deployment, because everything the toolkit owns is per-user: config, data dir, crontab, host view dir, and the rootless Docker daemon (each user has its own socket under `/run/user/<uid>/` and its own subuid range). Things to watch, none of which the toolkit coordinates across users:

- **Loopback ports.** Bare-metal agents publish dashboard/API ports on the host's `127.0.0.1`; the port allocator only knows its own compose file. Keep tunnels/forwards from the VM deployment off those ports.
- **Disk and RAM.** The VM's disk image, the bare-metal Docker image cache, and both sets of containers share the host. `agx doctor` in each deployment only sees its own share.
- **multipass VM name.** Only relevant if both users run a VM backend: `vm.name` (default `agents`) must differ.

This layout is not covered by the test suite.

## Running on arm64 / Raspberry Pi 5

The toolkit works on arm64 Linux hosts (RPi5, Apple Silicon under Multipass, generic arm64 servers), but a few upstream images need awareness.

### What works natively on arm64

- `nousresearch/hermes-agent` — multi-arch manifest. Hermes itself is fully native.
- The Hermes sandbox image `nikolaik/python-nodejs:python3.11-nodejs20` — multi-arch.
- `redis:alpine`, `rabbitmq:3-management`, Firecrawl `playwright-service` — multi-arch.

### What runs under qemu-user emulation on arm64

- `ghcr.io/firecrawl/nuq-postgres:latest` — Firecrawl publishes amd64-only for this one. Postgres runs fine under emulation, just slower at init and on heavy queries. `agx doctor` flags this with an `arm64_emulation=warn` check when firecrawl is installed.

The toolkit auto-detects host arch at `agx firecrawl up` time and picks `ghcr.io/firecrawl/firecrawl:linux-arm64` (the api image ships per-arch tags, not a multi-arch manifest). No flag needed.

If `nuq-postgres` performance bites, override it via `docker-compose.override.yml` with a stock `postgres:16` and run Firecrawl's schema migrations against it. Out of scope for the toolkit to automate; document if you do this so the next maintainer knows why the override exists.

### Recommended VM sizing on RPi5

The toolkit defaults (4 CPU, 8 GiB RAM, 25 GiB disk) assume a workstation host. On RPi5 you'll want to scale down — the VM competes with everything else on the host.

| RPi5 board | Recommended `agx vm init` flags |
|---|---|
| RPi5 8 GiB | `--cpus 3 --memory 5 --disk 25` (leaves 3 GiB for host) |
| RPi5 4 GiB | Don't. The VM defaults eat too much of the board; run Hermes directly on the host instead. |

Resize an existing VM with `agx vm resize --cpus N --memory NG --disk NG` rather than reinstalling.

### `--data-dir-in-vm` is strongly recommended on arm64

The default mount layout puts the agent data dir on the host filesystem, shared into the VM via Multipass's 9p mount. This is fine on workstations with NVMe and fast 9p drivers, but on RPi5:

- microSD cards are slow at random I/O (the dominant pattern for SQLite WAL mode).
- 9p over QEMU on arm64 is measurably slower than on amd64.
- Hermes' `state.db` (sessions/messages), `kanban.db`, and any memory-backend SQLite use WAL mode, which interacts poorly with 9p.

The opt-out keeps agent state on the VM's ext4 filesystem and exposes it to host backups via the `agx export-cron` archive flow:

```bash
agx vm init --data-dir /data/agents --data-dir-in-vm
agx export-cron install --time 02:30,08:30,14:30,20:30
```

duplicity (or whatever you back up with) picks up the 6-hourly archives natively. You lose direct host-side inspection of the data dir but gain measurably better DB performance.

### What about NVMe-on-RPi5?

If your RPi5 has an NVMe HAT and you're booting from NVMe, microSD considerations don't apply — but the 9p mount perf is still slower on arm64. `--data-dir-in-vm` is still recommended; the gain from native ext4 access to SQLite is independent of the underlying physical disk.

### Limitations

- **OpenViking memory sidecar** — `volcengine/openviking` arm64 status not verified by the toolkit; manifest fetch failed during investigation. If you need OpenViking memory on arm64, check that the image actually ships your arch before enabling the backend. `holographic` and `mem0` memory backends are pure-Python and arch-agnostic.
- **OpenClaw image registry** — pull access denied at investigation time (the public registry path may differ from what the toolkit's allowlist expects). Verify OpenClaw publishes arm64 builds before relying on it on RPi5; Hermes-only deployments are unaffected.
