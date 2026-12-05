---
title: "Honcho memory server"
description: "One self-hosted Honcho per VM: setup, models, costs, backups, upgrades and how it fits rollback and rebuild."
sidebar:
  order: 9
---

[Honcho](https://github.com/plastic-labs/honcho) is a memory server for agents: it reads the
conversations it is given, derives conclusions about the people in them, consolidates them while
idle ("dreams") and answers questions about them later. `agx honcho` runs one self-hosted Honcho
per VM, shared by the agents in it.

This release sets up and operates the server. Connecting agents to it (`agx memory enable
honcho`) comes in a later release; until then nothing sends Honcho any data.

```bash
agx honcho set-key            # store the LLM provider key (stdin or hidden prompt)
agx honcho up                 # install and start (first run: database + schema)
agx honcho status             # containers, versions, schema, backups
agx honcho backup             # a verified backup generation now
agx honcho up --upgrade       # move to [honcho].image_tag (or --tag vX.Y.Z)
agx honcho restore latest     # restore a generation into a new database directory
agx honcho logs honcho-api
agx honcho down               # stop (data and backups stay)
agx honcho destroy            # remove the stack; a final backup is taken first
```

## Where it runs

Three containers: `honcho-db` (Postgres with pgvector), `honcho-api` and `honcho-deriver`. The api
is reachable inside the VM at `http://honcho-api:8000`; nothing is published outside the VM. The
database sits on an internal Docker network that only the two Honcho services join.

**Supported: libvirt with the data dir on the host** (the Linux default). On multipass,
`bare_metal` and with `--data-dir-in-vm`, `agx honcho up` refuses. The reason is the database:
agx verified that Postgres on the libvirt share is crash-safe (every acknowledged write survived a
`kill -9`, fsync throughput on par with the VM disk) and how its file permissions behave. The other
combinations have not been verified yet, and with `--data-dir-in-vm` the database and its secrets
would live on the VM disk, which snapshots, rollback and `vm rebuild` reset.

The database lives in `<data-dir>/honcho/postgres/` on the host, like every other piece of agent
state, so VM snapshots, rollback and rebuild don't touch it.

## Set it up

1. **Get a provider key.** The defaults use [OpenRouter](https://openrouter.ai). Create a key for
   Honcho alone and give it a guardrail with:
   - **Zero Data Retention** on for every model group, and **Safety Retention** set to "ZDR only"
     for both Google and other models (ZDR alone still allows providers that keep prompts for abuse
     review);
   - a **monthly budget** and a **daily budget**, so a runaway caps itself within a day;
   - no provider allowlist (ZDR does that job).

   The guardrail also covers embedding calls. Don't reuse a key another tool spends from.
2. **Store it**: `agx honcho set-key` reads the key from stdin or a hidden prompt; it never
   appears in argv, output or logs. It lands in `<data-dir>/honcho/secrets.json` (mode 0600).
3. **Start**: `agx honcho up`. The first run pulls and pins the images, generates the signing
   secret and the database password, initialises the database, sets the vector columns to the
   embedding model's size and starts everything.
4. **Back up once** (`agx honcho backup`) and keep [`agx export-cron`](/agx/how-to/backups-export/)
   on: every `agx export --all` takes a Honcho backup too.

### What `up` checks

`up` runs in journaled phases; an interrupted run resumes when you run it again.

- **Image pins** are resolved once (`ghcr.io/plastic-labs/honcho` for api and deriver, one digest;
  `pgvector/pgvector:pg15` for the database) and reused on every later `up`.
- **The database directory is checked before the database starts.** An initialised deployment
  refuses a missing, empty or different database cluster instead of letting Postgres create an
  empty one in its place (the bind mount also never creates a missing directory).
- **Migrations run only in agx's own jobs**, never when a container starts.
- **The configuration Honcho actually loaded is compared with what agx rendered**, in both the api
  and the deriver: models, endpoints, thinking settings, output caps, authentication on,
  webhooks/telemetry/metrics/experimental features off. Any difference stops the service.
- **An unauthenticated write must be refused** before the api counts as up.

## Choosing models

`[honcho.models]` picks a model per role on the LLM endpoint; `[honcho.embedding]` picks the
embedding model.

| Role | Default | What it does |
|---|---|---|
| `deriver` | `z-ai/glm-5.3-flash` | Extracts conclusions from new messages; also writes the session summaries |
| `dialectic` | `z-ai/glm-5.3-flash` | Answers questions about a person (all five reasoning levels) |
| `dream` | `z-ai/glm-5.3-flash` | Consolidates conclusions and keeps the peer cards current |
| embedding | `baai/bge-m3`, 1024 dims | Searches conclusions and messages |

The defaults come from a benchmark agx keeps in the repository,
[`bench/honcho`](https://github.com/ebner/agx/tree/main/bench/honcho): a synthetic, multilingual
family chat history (Swedish, German, English; invented people) run through a real Honcho, with
facts about the person asking, about other people, facts that changed later, and questions nobody
answered. Each model was tested with its best settings (thinking on/off, free or forced first
search), chosen on half of the questions and scored on the other half, twice. Results (December
2026, Honcho v3.8.0, via OpenRouter with Zero Data Retention):

| Dialectic model | Accuracy | Answer time (median / 90th pct) | Cost per 117 questions |
|---|---|---|---|
| DeepSeek V4.1 Flash | 98.7 % | 4.3 s / 8–9.5 s | $0.19–0.22 |
| GLM 5.3 Flash | 96.1 % | 3.6 s / 7 s | $0.18–0.19 |
| gemma4:26b (local, integrated GPU) | 94.8 % | 18 s / 42 s | — |
| Claude Haiku 5.5 | 89.8 % | 6.6 s / 10 s | $0.18–0.19 |

GLM 5.3 Flash and DeepSeek V4.1 Flash are tied within the noise; GLM is the default because it is
slightly faster and cheaper. Every candidate found all 45 planted facts as deriver. For dreams,
GLM 5.3 Flash and Claude Haiku 5.5 improved hard questions most; a local gemma4 didn't help. With
the recommended configuration end to end, Honcho v3.8.0 answered 98.2 % correctly with no wrong
answers and abstained on every question nobody had answered.

For embeddings, `bge-m3` was as good as the best within the noise, gives the same results locally
(Ollama) and through OpenRouter, and is cheap. Qwen3-Embedding without its query prefix (Honcho
doesn't send one) and OpenAI's embedding models did worse, especially on German.

### Thinking models

Thinking models need explicit settings in Honcho: the deriver has a small output budget, and if the
reasoning uses it up, the structured answer comes back empty and the batch is lost. agx carries
presets for the models it tested:

| Model | Deriver / summary | Dialectic / dream |
|---|---|---|
| GLM 5.3 (Flash) | `minimal` (reasoning can't be switched off) | `medium` |
| DeepSeek V4.1 Flash | `none` | `medium` |

For any other model agx sets no thinking option and warns at `up`. The lowest dialectic level
always runs with the deriver's setting, because it has only 250 output tokens. Dialectic levels
other than the lowest force one memory search before answering.

### The embedding model is fixed

The vectors Honcho stores have the embedding model's exact shape. Once the database is initialised,
agx refuses a different `model`, `dims` or endpoint in `[honcho.embedding]`; changing it would mean
re-embedding everything.

## Costs and limits

At a few hundred messages a month, the defaults cost about **$0.30 a month** (measured): deriver
≈ $0.03, dreams ≈ $0.10, dialectic ≈ $0.17 at one question every third agent turn, embeddings
under a cent. Honcho also adds context to every agent turn, which counts against the agent's own
model usage.

Output caps (`[honcho.limits]`) bound the cost of a single call: models occasionally loop until the
cap (about 2 % of dialectic calls in the benchmark, almost all inside the hidden reasoning). A
capped call costs well under a cent; even a model that looped on every call would stay below the
key's budget, which is the hard stop. Timeouts don't save money: the provider keeps generating after
a client gives up.

## Backups and restore

Backups are **generations** in `<data-dir>/backups/honcho/<generation>/`: a `pg_dump` taken as the
database's own user, decoded completely after writing, checksummed across the copy to the host,
and a `manifest.json` written last (images, schema revision, embedding model, row counts). Only a
generation with a manifest counts.

- `agx honcho backup` takes a manual generation; `agx export --all` (and therefore `export-cron`)
  takes a routine one. With the stack stopped, only the database is started for the dump.
- `[honcho].keep_backups` (default 28) routine generations are kept. Manual, pre-upgrade and
  pre-destroy generations are never deleted by agx.
- The live database directory carries a `CACHEDIR.TAG`, so `borg`/`restic`/`tar` with
  `--exclude-caches` skip it: a file copy of a running database isn't consistent. Back up
  `backups/honcho/` and `honcho/secrets.json` instead.
- `agx honcho restore <generation|latest>` stops the stack, restores into a **new** database
  directory, checks schema and row counts, and starts everything at the generation's image
  versions. The previous directory stays (`status` lists it under `retired_clusters`).
- A generation only restores into the deployment it came from: it needs the same
  `honcho/secrets.json` (signing secret, database password). Keep that file in your host backup.

## Upgrading

`agx honcho up --upgrade` moves to `[honcho].image_tag` (or `--tag vX.Y.Z`, which also updates the
config). It stops the api and deriver, takes a verified pre-upgrade backup **and restores it into a
scratch database** as proof, migrates with the new image, and starts everything through the usual
checks. If anything fails, the api and deriver stay stopped, `up` refuses, and the message names the
generation to restore: `agx honcho restore <generation>` brings back the old version and data.

## With rollback, snapshots and rebuild

- **Agent rollback** restores an old `docker-compose.yml` from its snapshot; agx merges today's
  Honcho services back in before writing it.
- **VM snapshots** contain Docker's container state. agx records the Honcho versions each snapshot
  carries, and refuses to restore a VM snapshot whose Honcho containers don't match the current
  database (taken before an upgrade, or before Honcho was installed). After an allowed restore the
  stack is recreated with the current settings.
- **`agx vm rebuild`** brings Honcho back on the new VM before the agents start.
- **`agx vm destroy`** leaves Honcho's data, secrets and backups on the host; `agx honcho up`
  after `agx vm init` brings the stack back.
- **`agx vm migrate-data`** refuses while Honcho is installed.

## Removing it

`agx honcho destroy` takes a verified final backup (also with `--yes`; skip it with `--no-backup`),
removes the services, their network and the database directories, and keeps `honcho/secrets.json`
and every backup generation. `--purge` also removes the secrets. agx never deletes
`backups/honcho/`.

## Security

- Authentication is always on; agx generates the signing secret and never regenerates it for an
  existing database (that would lock agx out of its own database).
- The database container gets only its own password; the LLM key and signing secret reach only the
  api and deriver, through generated env files (mode 0600).
- Honcho's experimental ingest features, webhooks, telemetry, metrics and error reporting are off.
- Backup generations contain everything Honcho knows about everyone; they are written with mode
  0600 in a 0700 directory. Treat them like the people's messages themselves.

## Troubleshooting

`agx doctor` shows four Honcho rows (all warnings, never failures, so a memory-server problem can't
roll back an unrelated agent upgrade): `honcho_running`, `honcho_config`, `honcho_backup` and
`honcho_journal`.

| Symptom | Cause and fix |
|---|---|
| `up`: "resolved a different config than agx rendered" | Something overrides agx's rendered config (an extra env var, a changed default upstream). The message names the field. |
| `up`: "Refusing to start an empty database in its place" | The database directory is missing or empty although the deployment was initialised (data dir not mounted, directory deleted). Bring it back or restore a generation. |
| `up`: "the last Honcho upgrade failed" | Restore the named pre-upgrade generation. |
| `up`: "no LLM API key stored" | `agx honcho set-key`. |
| `docker-compose.override.yml reaches into the Honcho stack` | agx never edits the override file; remove the listed entries. |
