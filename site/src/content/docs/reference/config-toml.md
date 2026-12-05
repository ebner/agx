---
title: config.toml
description: Every section and key of ~/.config/agx/config.toml, with defaults.
sidebar:
  order: 3
---

`~/.config/agx/config.toml` is owned by the CLI: `agx vm init` writes it, other commands update
it (pinned image tags, captured runtime values, cron settings), and comments you add survive those
writes. It is validated on every load, and unknown keys are rejected. `agx config` prints the
resolved configuration. One config means one deployment per host user; see
[Backends](/agx/how-to/backends/).

Most keys are set through commands (`vm init` flags, `export-cron install`, `doctor-cron install`,
`ollama configure`); the ones you might edit by hand are the retention knobs.

## `[vm]`

| Key | Default | Meaning |
|---|---|---|
| `name` | `"agents"` | Name of the VM (and libvirt domain). |
| `cpus` | `4` | vCPUs (≥ 1). `vm init --cpus`, `vm resize`. |
| `memory_gb` | `8` | RAM in GB (≥ 2). |
| `disk_gb` | `25` | VM disk in GB (≥ 10). |
| `ubuntu_release` | `"24.04"` | Ubuntu release of the VM image. |
| `backend` | `"multipass"` | `multipass`, `libvirt` or `bare_metal`. `vm init` without `--backend` picks `libvirt` on Linux and `multipass` on macOS and writes it here; a file without the key is read as `multipass`, because it predates the libvirt backend. |
| `gpu_passthrough` | `[]` | PCI IDs passed through to the VM (libvirt only), form `0000:01:00.0`. Set by `vm init --gpu`. |

## `[paths]`

| Key | Default | Meaning |
|---|---|---|
| `host_data_dir` | (required) | The data dir on the host; absolute. Paths under `/var/snap` or `/home/*/snap` are refused. |
| `vm_agents_root` | `"/home/ubuntu/agents"` | Where the data dir appears in the VM (on `bare_metal`: the host data dir itself). |
| `data_dir_in_vm` | `false` | Agent state on the VM disk instead of the host share (`vm init --data-dir-in-vm`, `vm migrate-data`). |
| `host_view_dir` | unset (`~/agents-view`) | Root for `agx access mount` views. |

## `[host]`

| Key | Default | Meaning |
|---|---|---|
| `uid`, `gid` | your uid / gid | Host user the data-dir mount maps to. |

## `[vm_runtime]`

Captured by `vm init` from the VM bootstrap; don't edit.

| Key | Meaning |
|---|---|
| `docker_socket_path` | Path of the rootless Docker socket. |
| `ubuntu_uid`, `ubuntu_gid` | The VM user that runs rootless Docker. |

## `[defaults]`

| Key | Default | Meaning |
|---|---|---|
| `hermes_image_tag`, `openclaw_image_tag` | set by `vm init` | Baseline image tags. `agx create` and successful upgrades re-baseline them. |
| `hermes_base_port` | `8642` | First port the allocator tries for Hermes agents. |
| `openclaw_base_port` | `18789` | Same for OpenClaw agents. |
| `hermes_mem_limit` | `"2g"` | Memory limit of a Hermes container. |
| `hermes_cpus` | `1.5` | CPU limit of a Hermes container. |
| `agent_pids_limit` | `4096` | Process/thread cap (`pids_limit`) of every agent container, Hermes and OpenClaw. Existing agents pick up a change with `agx reseat <name>`. |

## `[ollama]`

An **external** Ollama or OpenAI-compatible endpoint, used by the memory backends; set with
`agx ollama configure` (see [Memory backends](/agx/how-to/memory/)).

| Key | Default | Meaning |
|---|---|---|
| `url` | `""` | `http(s)://…`, reachable from inside the VM; `localhost`, `127.0.0.1`, `::1` and `0.0.0.0` are refused. |
| `api_key_env` | `""` | Name of the key in `<data-dir>/.env` that holds the token; the token itself never goes into this file. |
| `embed_model` | `"nomic-embed-text"` | Embedding model. |
| `llm_model` | `"qwen2.5:7b-instruct"` | LLM for fact extraction. |

## `[inference]`

The **in-VM** engines managed by `agx inference` (see [Local inference](/agx/how-to/local-inference/)).

| Key | Default | Meaning |
|---|---|---|
| `ollama_enabled` | `false` | Set after the first successful `agx inference up ollama`. |
| `ollama_port` | `11434` | Port of the in-VM Ollama. |
| `ollama_image`, `llamacpp_image` | `""` | Digest-pinned image refs, written on first `up`. |

## `[honcho]`

The Honcho memory server (see [Honcho](/agx/how-to/honcho/)). Changes take effect with the next
`agx honcho up`; `image_tag` with `agx honcho up --upgrade`.

| Key | Default | Meaning |
|---|---|---|
| `image_tag` | `"v3.8.0"` | Honcho release; pinned to its digest on the first `up`. |
| `llm_base_url` | `"https://openrouter.ai/api/v1"` | OpenAI-compatible endpoint for every LLM role. An `http://` URL counts as local and needs no key. No credentials or query string in the URL (keys go through `agx honcho set-key`). |
| `keep_backups` | `28` | Routine backup generations kept in `backups/honcho/`; manual, pre-upgrade and pre-destroy ones are never pruned. |
| `backup_max_age_hours` | `26` | `agx doctor` warns when the newest generation is older. |

`[honcho.models]` — model ids on the LLM endpoint:

| Key | Default | Meaning |
|---|---|---|
| `deriver` | `"z-ai/glm-5.3-flash"` | Conclusions from new messages, and the session summaries. |
| `dialectic` | `"z-ai/glm-5.3-flash"` | Answers about a person (all reasoning levels). |
| `dream` | `"z-ai/glm-5.3-flash"` | Consolidation and peer cards. |

`[honcho.embedding]` — fixed once the database is initialised:

| Key | Default | Meaning |
|---|---|---|
| `model` | `"baai/bge-m3"` | Embedding model. |
| `dims` | `1024` | Vector size (≤ 2000). |
| `base_url` | `""` | Empty = `llm_base_url`. Same URL rules. |
| `separate_key` | `false` | `true`: embeddings use their own key (`agx honcho set-key --embedding`). |

`[honcho.limits]` — output-token caps per call:

| Key | Default | Meaning |
|---|---|---|
| `deriver_max_output` | `4000` | Deriver (summaries keep Honcho's own limits). |
| `dialectic_max_output` | `3000` | Dialectic levels above the lowest (which has 250). |
| `dream_max_output` | `4096` | Both dream specialists. |

## `[export_cron]`

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `false` | Set by `agx export-cron install`. |
| `time` | `"02:30"` | Zero-padded `HH:MM`, or a comma-separated list for several runs a day. |
| `keep_last` | `14` | Archives kept per agent in `<data-dir>/backups/` after each export; `0` disables pruning. See [Backup retention](/agx/how-to/backups-export/#backup-retention). |

## `[doctor_cron]`

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `false` | Set by `agx doctor-cron install`. |
| `every_minutes` | `15` | Poll interval, 1–59. |
| `mail_to` | `[]` | Recipients. |
| `update_check_hours` | `24` | Hours between upstream release checks, 0–168; `0` turns them off. |

## `[upgrades]`

| Key | Default | Meaning |
|---|---|---|
| `keep_generations` | `2` | Upgrade artifacts kept per agent after each successful upgrade; `0` turns the automatic prune off (`agx prune` still works). |
