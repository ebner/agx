---
title: "Doctor checks"
description: "Every check agx doctor runs, what it looks at, and when it warns or fails."
sidebar:
  order: 4
---

`agx doctor [name]` runs every check below and prints one line per check with its status: `ok`,
`warn` or `fail`. With a name, the per-agent checks run for that agent only. It exits 0 when
nothing failed and 3 when any check failed (warnings don't change the exit code); `agx --json doctor`
returns the same results as one JSON document (when a check fails, an error document follows it and the exit code is `3`). To run it on a schedule and get mail when the result
changes, see [Health checks and alerts](/agx/how-to/doctor-cron/).

Per-agent checks are named after the agent, for example `coder.version`. Checks for opt-in features
(Firecrawl, local inference, Honcho, Tailscale, host views) only appear once the feature is in use.

## Deployment checks

| Check | What it looks at |
|---|---|
| `vm_reachable` | The VM is running. |
| `data_dir_exists` | `fail` when the host data dir is missing; the deployment checks below it are then skipped. |
| `mount_round_trip` | A write/read probe through the data-dir share in the VM (skipped on `bare_metal`). |
| `override_mirror` | `--data-dir-in-vm` only: the host `docker-compose.override.yml` has its in-VM mirror. |
| `user_docker_service` | The rootless Docker user service is active. |
| `disk_space` | Free space on the host data dir: `warn` below 15 %, `fail` below 5 %. |
| `vm_disk` | Free space on the VM root disk (on `bare_metal`: the host root fs), which holds the Docker image cache: `warn` below 15 %, `fail` below 5 %. Superseded image tags from past upgrades are the usual culprit. |
| `container_logs` | Container-log rotation is configured in the Docker daemon, and no container of the project still logs without a size limit (those need a recreate). |
| `vm_memory` | `MemAvailable` in the VM: `warn` below 1 GiB, `fail` below 256 MiB. |
| `vm_load` | 1-minute load per CPU: `warn` above 1.0, `fail` above 2.0. |
| `journals` | `warn` when a phase journal is older than 24 hours (an interrupted operation). |
| `port_conflicts` | `fail` when two services publish the same host port. |
| `codex_auth` | The toolkit-scoped Codex login used only by the Codex sandbox skill: `ok` when absent, `warn` when it expires within 7 days, `fail` when expired or unreadable. |
| `arm64_emulation` | On arm64 with Firecrawl installed: `warn` that `nuq-postgres` runs under emulation. |
| `firecrawl_running` | `warn` when agents are wired to Firecrawl but its containers aren't running (quiet after `agx firecrawl down`). |
| `inference_ollama`, `inference_llamacpp` | Health of the in-VM inference engines, once installed. |
| `honcho_running` | Once Honcho is installed: `warn` when one of its containers isn't running or healthy (quiet after `agx honcho down`). |
| `honcho_config` | `warn` when the configuration Honcho loaded differs from what agx rendered from `[honcho]` (names the field). |
| `honcho_backup` | `warn` when there is no backup generation yet, or the newest is older than `[honcho].backup_max_age_hours`. |
| `honcho_journal` | `warn` on an interrupted Honcho operation, an unreadable Honcho journal, or a failed upgrade (names the generation to restore). |
| `<name>.honcho_memory` | One per agent connected to Honcho. `warn` when its memory provider isn't Honcho, the pinned plugin isn't installed and enabled, its `honcho.json` doesn't name its workspace, `HONCHO_*` variables override the settings, Honcho doesn't accept its key, or Honcho isn't running; `agx memory enable honcho <name>` repairs the agent side. The key is only sent when `honcho.json` points at `honcho-api`. Also `warn`s when the agent's compose service has no fixed `hostname` (`agx reseat <name>`). `agx doctor <name>` checks only that agent. Details carry no peer names. |
| `tailscale` | After `agx tailscale up`: `warn` when the VM isn't connected to the tailnet. |
| `web_proxy`, `web_cert`, `web_dns`, `web_serve` | Once [`agx web`](/agx/how-to/https/) is set up: the proxy runs; the certificate has 14+ days left, the last renewal worked and the daily cron entry exists; the DNS record points at the VM's current tailnet address; the tailnet's port 443 forwards to the proxy. Warnings only. |
| `<name>.host_view` | A registered `agx access mount` view that isn't mounted, or is stale. |

## Per-agent checks

| Check | Agents | What it looks at |
|---|---|---|
| `<name>.container` | all | The container is running. |
| `<name>.version` | all | The running image tag; `warn` when the compose pin and the live container's image differ (fix: `agx restart <name>`). |
| `<name>.docker_socket` | Hermes | `warn` on the Docker socket mount of agents created before 2026-11 (fix: `agx reseat <name>`); `fail` when `terminal.backend` is `docker`. |
| `<name>.data_dir_access` | Hermes | `/opt/data` is accessible to the runtime user (fix: `agx fix-perms <name>`). |
| `<name>.hermes_doctor` | Hermes | Hermes' own `hermes doctor`: `warn` with the issues it reports, `fail` only when it couldn't run. |
| `<name>.model_set` | Hermes | `warn` when a provider is configured but the top-level `model:` in `config.yaml` is empty. |
| `<name>.credential_pool` | Hermes | `fail` when every pooled credential of the primary provider is `exhausted` or `dead`; the detail carries the re-auth one-liner. |
| `<name>.profile_gateways` | Hermes | `warn` when a profile's gateway should be running but its s6 service is down or its log service is flapping. |
| `<name>.default_plugins` | Hermes | `warn` when Hermes installed catalog plugins on its own (its "default" plugins, e.g. `google`, `hermes-mobile-app-connector`, `qqbot`, `weixin` on v1.0), per profile, with the `hermes plugins remove` command for each; agx never removes them itself. Also `warn`s when the container lacks `HERMES_DISABLE_LAZY_INSTALLS` (fix: `agx reseat <name>`). `ok` when you set that variable to something else yourself. See [Plugins Hermes installs on its own](/agx/how-to/upgrade-rollback-prune/#plugins-hermes-installs-on-its-own). |
| `<name>.plugin_loads` | Hermes | `warn` when the running gateway (default profile or a named one) could not load a plugin when it started, with the plugin and Hermes' reason; Hermes carries on without it. Reads Hermes' error log for the start of the live gateway, because a plugin can fail there and still load in `hermes plugins list`. Fix or disable the plugin, then `agx restart <name>`. `ok` with "unknown" when that part of the log has been rotated away. The only warning that [`agx doctor-cron`](/agx/how-to/doctor-cron/) mails on its own. |
| `<name>.web_url` | all | Exposed agents only: through the proxy, the UI answers and refuses anonymous requests; also warns when the UI port is published outside the VM's loopback as well. Warning only. |
| `<name>.firecrawl_sdk` | Hermes | Only for agents wired to agx's Firecrawl: `warn` when Hermes' Firecrawl SDK isn't installed, so web search fails (fix: `agx reseat <name>`). |
| `<name>.web_keyless` | Hermes | `warn` per profile where Hermes' anonymous public web search is on by default (`web.keyless_fallback` unset), with the command to turn it off; `ok` when off or set to `true` by you. See [No anonymous web search](/agx/how-to/firecrawl/#no-anonymous-web-search). |
| `<name>.web_access` | Hermes | Every configured web UI listener outside loopback requires sign-in (`fail` otherwise); `warn` on a listener that doesn't answer, or on the dashboard slot and a Webapp sharing a port. |

## Summary

The doctor surface is binary (ok / warn / fail) — drop it in cron and
alert on warn+ exit codes. Currently checks:

- `vm_reachable`, `mount_round_trip`, `user_docker_service`,
  `port_conflicts`, `data_dir_exists`, `codex_auth`, journals,
  `override_mirror` (`--data-dir-in-vm`: the host override file has its in-VM mirror),
  per-agent container + docker-socket + hermes-doctor + `credential_pool`
  (every pooled credential of the primary provider `exhausted`/`dead` in
  Hermes' auth store — the "Provider authentication failed" class; detail
  carries the in-container re-auth one-liner) +
  data-dir-access + version (compose-pin vs running-image drift) +
  host_view (a registered `agx access mount` view that isn't mounted, or is stale) +
  web_access (every configured web UI listener outside loopback requires sign-in;
  see "The web UI") +
  default_plugins (catalog plugins Hermes installed without being asked) +
  plugin_loads (a plugin the running Hermes gateway could not load at its start) +
  web_keyless (anonymous public web search not turned off in a profile) +
  firecrawl_sdk (a Firecrawl-wired agent without Hermes' Firecrawl SDK) +
  web_url (an exposed agent's route through the HTTPS proxy).
- `web_proxy`, `web_cert`, `web_dns`, `web_serve` once `agx web` is set up (warnings only).
- `firecrawl_running` — warns when firecrawl is defined in compose and
  agents are still wired to it but the containers aren't running (the
  state a VM rebuild/migration leaves behind). A stack stopped with
  `agx firecrawl down` stays quiet.
- `inference_ollama` / `inference_llamacpp` health probes and the
  `arm64_emulation` check fire when the respective stacks are
  installed.
- `honcho_running`, `honcho_config`, `honcho_backup`, `honcho_journal` once
  Honcho is installed. Always `warn`, never `fail`: `agx upgrade` rolls an
  agent back on a failing check, and a memory-server problem must not do that
  (see [Honcho](/agx/how-to/honcho/#troubleshooting)).
- `disk_space` — warn < 15% free, fail < 5%.
- `vm_memory` — warn < 1 GiB available, fail < 256 MiB. Reads
  `MemAvailable` from `/proc/meminfo` (kernel's reclaim-aware
  accounting, not raw `free -used`).
- `vm_load` — warn at load1/cpus > 1.0, fail > 2.0.

Exit codes: 0 (all ok), 3 (any fail).
