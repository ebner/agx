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

`agx memory enable honcho <agent>` connects a Hermes agent to it (see
[Connect an agent](#connect-an-agent)); until then nothing sends Honcho any data.

:::caution[Measure before you rely on it]
In a pilot with a synthetic family, an agent with Honcho answered *worse* than the same agent with
Hermes' built-in memory and chat search, on a small history and on a year of messages, and it did
not keep secrets better than a one-line instruction in `SOUL.md`. See
[Memory and privacy in a shared agent](/agx/concepts/memory-and-privacy/) before you connect a
family or other shared agent.
:::

```bash
agx honcho set-key            # store the LLM provider key (stdin or hidden prompt)
agx honcho up                 # install and start (first run: database + schema)
agx memory enable honcho coder --peer-name alice   # connect an agent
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

- **Image pins** are resolved once (`ghcr.io/plastic-labs/honcho` for api and deriver, one digest;
  `pgvector/pgvector:pg15` for the database) and reused on every later `up`.
- **The database directory is checked before the database starts.** An initialised deployment
  refuses a missing, empty or different database cluster instead of letting Postgres create an
  empty one in its place (the bind mount also never creates a missing directory). agx reads the
  cluster's identity and Postgres version with a read-only, throwaway container first, so a wrong
  directory is never started (and crash-recovered) as the database. After a `vm rebuild` whose new
  VM maps the database user to a different subuid, agx hands the files over once.
- **Migrations run only in agx's own jobs**, never when a container starts.
- **The configuration Honcho actually loaded is compared with what agx rendered**, in both the api
  and the deriver: models, endpoints, thinking settings, output caps, authentication on,
  webhooks/telemetry/metrics/experimental features off. Any difference stops the service.
- **Authentication must be enforced** before the api counts as up: an anonymous request to a
  protected, read-only route must be refused, and the same request with an admin token must succeed
  (a positive control, so a broken server can't pass by refusing everything).
- **Honcho's tokenizer files are cached** in `honcho/tokenizer/` (fetched once, then loaded without
  network), so the api doesn't need internet access to start.
- **The api starts last.** It is the only way in for clients, so nothing is accepted from one
  before every other check has passed; a service that fails a check (or is interrupted while
  being checked) is stopped again.

### Interrupted commands

The commands that change Honcho (`up`, `backup`, `restore`, `up --upgrade`, `destroy`, and the
backup in `export --all`) record their progress in a journal, and each of them first settles
whatever an earlier one left unfinished (Ctrl-C, a crash, a power cut):

- an unfinished **backup** (no manifest yet) is discarded, so it never counts as a generation;
- an interrupted **restore** is rolled back: the current database was never touched before the
  switch-over, so nothing changed;
- an upgrade interrupted **while migrating** is recorded as failed (see [Upgrading](#upgrading));
- an interrupted **`up`** or **`destroy`** continues when you run it again. Until then the other
  commands refuse; `restore` and `destroy` may replace an unfinished `up`.

## Connect an agent

```bash
agx memory enable honcho coder --peer-name alice     # asks first; --yes skips the question
agx memory status coder
agx memory disable coder            # back to built-in memory; the workspace stays
agx memory disable coder --purge    # also delete the agent's workspace in Honcho (asks first)
```

Each agent gets its own **workspace** (`agx-<12 hex>`), fixed at the first enable and kept when you
rename the agent. `--peer-name` is the person the agent mainly serves: Honcho files turns without a
sender (the command line) under that peer. It is required the first time and can't change later,
because stored memories stay with it. Use a plain name, not a phone number or chat id.

What `enable` does, in this order:

1. Checks that Honcho runs and that nothing else configures Honcho for the agent (an existing
   `honcho.json` block, `HONCHO_*` variables in its environment, another Honcho plugin).
2. Creates the workspace and gives it the language instructions ("Always write in English", for
   conclusions and peer cards).
3. Installs the Hermes plugin **pinned to one commit** of Plastic Labs' `hermes-plugin-honcho`
   (v1.3.0). Hermes' own installer would follow its online catalog, which can move to a newer
   version at any time.
4. Writes the agent's `honcho.json` with the server address (`http://honcho-api:8000`), the
   workspace, the peer names and a key for that workspace alone. The key is created inside
   Honcho and handed straight to the agent; it never reaches the host, agx keeps no copy, and it
   doesn't appear in any output.
5. Checks from the agent that the key reads its own workspace, that requests without a key are
   refused, and that the key is refused by another (throwaway) workspace.
6. Only then switches `memory.provider` to `honcho`, in one write, and restarts the agent once.
   Before that switch the agent keeps its old memory and the installed plugin does nothing, so no
   message ever sees a half-finished setup.

If a step fails before the switch, `enable` puts the agent back as it was; the workspace stays and
the next `enable` reuses it. An interrupted `enable` or `disable` continues when you run it again
(`disable` with the same `--purge` choice). An `enable` that can't finish, for example because
Honcho itself is down, is abandoned by `agx memory disable <agent>`, which doesn't need Honcho.
`agx memory disable <agent> --purge` also deletes the workspace of an agent that is already
disconnected.

Agents created before agx gave Hermes containers a fixed hostname (`hermes-<name>`) should get
`agx reseat <agent>` before you connect them. The plugin files every session under a Honcho
"scope" named after the container's hostname, and Docker's default hostname changes with every
recreate, so each upgrade or reseat would otherwise start a new scope. `agx doctor` points this
out for connected agents.

### Connected agents and the rest of agx

- **`agx rename`** hands the workspace over to the new name. Inside Honcho the agent keeps its old
  peer name, which is part of what Honcho has stored.
- **`agx remove`** asks separately whether to delete the agent's Honcho workspace too (backups in
  `backups/honcho/` keep it), also when an earlier `agx memory disable` left it disconnected. `--purge-memory` deletes it and `--keep-memory` keeps it without
  asking; with `--yes` or `--json` one of them is required, so a script never deletes memories by
  accident. With `--keep-data` the workspace is kept (so `--purge-memory` is refused with it), and
  `agx create --reuse-data` followed by `agx memory enable honcho` reconnects it. An interrupted
  remove continues with the choices it started with. While an `agx memory` change of the agent is
  unfinished, `remove`, `rename`, `import`, `rollback` and `create --reuse-data` refuse.
- **`agx import`, `agx rollback`, `agx create --reuse-data` and `agx start`** can bring back files
  from another time. agx's record wins: Honcho settings that agx wrote but no longer recognises (an old key,
  another agent's workspace) are removed and the agent falls back to built-in memory; an agent agx
  still lists as connected whose restored files lost the connection is marked disconnected, and
  `agx memory enable honcho <agent>` reconnects it to the same workspace. Honcho settings you made
  by hand are left alone. agx says what it changed. Before such an agent starts, agx takes a
  Honcho key that its record doesn't give the agent out of the files, so the agent can't use
  another agent's workspace even briefly. If that check can't run, agx doesn't start the agent
  (`agx vm rebuild` starts the others). An import into a running agent can't be checked before a
  start; there agx removes the key right after unpacking and restarts the agent.
- **`agx honcho restore`** (or `destroy --force` followed by `up`) can lose a connected agent's
  workspace. `up` re-creates a missing one with its instructions and warns: what Honcho knew from
  that agent since the backup is gone. A workspace that is there stays exactly as it is. If the
  agent re-created it without instructions in the seconds before agx got to it, agx sets them
  again; one re-created with other instructions is reported, never taken over.

### Workspaces of disconnected or removed agents

```bash
agx honcho workspaces list               # agent, status, peer, and whether Honcho still has it
agx honcho workspaces purge agx-0123456789ab    # delete it in Honcho (asks first)
agx honcho workspaces forget agx-0123456789ab   # drop agx's record of one that is gone or replaced
```

A connected agent's workspace can't be purged here; use `agx memory disable <agent> --purge`. agx
only deletes a workspace whose identity it recorded, and checks that identity again before every
deletion step.
An agent that uses another memory backend needs `--replace`; `disable` later returns it to built-in
memory and prints the command to turn its previous backend back on.

`disable` switches the provider back **first**, then removes agx's settings from `honcho.json`,
turns the plugin off and restarts the agent. (Hermes reinstalls a selected memory plugin that is
missing, so the selection never outlives the plugin.)

### What Honcho sees, and who sees what

- Every message the agent processes, with the sender's id, and once, when the agent connects, its
  `MEMORY.md` and `USER.md` as messages of the `--peer-name` person (`SOUL.md` is not sent). Honcho
  sends them to the LLM and embedding endpoints in `[honcho]` to derive conclusions.
- **Each person's memory is built only from their own messages**, and the automatic recall the
  agent gets is about whoever is talking. The plugin (v1.3.0) fixes this behaviour; agx has no
  setting for it.
- **It is not a security boundary between people.** The agent's Honcho tools can search and read
  about anyone in its workspace, the agent's own conclusions mention everyone it dealt with, and the
  plugin's scopes keep a combined copy of everything. Anything that controls the agent (a prompt
  injection, say) can reach all of it. Keep people apart who must not see each other's memories
  with separate agents.
- Conclusions appear within about 30 minutes: Honcho collects messages before deriving.
- While Honcho is down, the agent keeps answering at normal speed, but the turns from that time are
  not stored afterwards.

[Memory and privacy in a shared agent](/agx/concepts/memory-and-privacy/) explains every memory
layer of a Hermes agent, Hermes' own chat search (the bigger leak path) and what a pilot with a
synthetic family measured.

### Recall settings

The plugin asks Honcho about the speaker every 2nd turn at reasoning level `medium` (its defaults;
agx doesn't change them). It asks a fixed question about the person, not the user's message, and
adds the answer to a later turn; specific questions are answered through the Honcho tools. A pilot
measured no difference between `low` and `medium` in answer quality, speed or cost, so agx keeps the
defaults. With these defaults the cost estimate below rises to roughly $0.60 a month. Details:
[How the agent gets memory back](/agx/concepts/memory-and-privacy/#how-the-agent-gets-memory-back).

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
database's own user, decoded completely after writing, with its rows counted in the dump itself
(so the counts match the dump exactly, also while Honcho keeps writing), checksummed across the
copy to the host and flushed to disk, and a `manifest.json` written last (images, the database's
schema revision, embedding model, row counts). Only a generation with a manifest counts.

- `agx honcho backup` takes a manual generation; `agx export --all` (and therefore `export-cron`)
  takes a routine one, always into `backups/honcho/`, also with `--to`: a generation restores only
  next to this deployment's `honcho/secrets.json`, and `keep_backups` is counted there. With the
  stack stopped, only the database is started for the dump.
- `[honcho].keep_backups` (default 28) routine generations are kept. Manual, pre-upgrade and
  pre-destroy generations are never deleted by agx.
- The live database directory carries a `CACHEDIR.TAG`, so `borg`/`restic`/`tar` with
  `--exclude-caches` skip it: a file copy of a running database isn't consistent. Back up
  `backups/honcho/` and `honcho/secrets.json` instead.
- `agx honcho restore <generation|latest>` restores into a **new** database directory, in a
  throwaway container without network, while the current stack keeps running. Only when schema
  revision, vector sizes and row counts match the manifest does it stop the stack, switch over and
  start everything at the generation's image versions. The previous directory stays (`status`
  lists it under `retired_clusters`). If anything fails before the switch, nothing changed; the
  unfinished directory is listed under `abandoned_clusters` (`destroy` removes it with the rest).
- After `agx honcho destroy` (which keeps secrets and backups), `restore` brings the data back.
- A generation only restores into the deployment it came from: it needs the same
  `honcho/secrets.json` (signing secret, database password). Keep that file in your host backup.

## Upgrading

`agx honcho up --upgrade` moves to `[honcho].image_tag` (or `--tag vX.Y.Z`, which also updates the
config). It runs the same checks as `up` first (embedding model, override file), stops the api and
deriver, takes a verified pre-upgrade backup **and restores it into a scratch database** as proof,
and migrates with the new image. The new api is then checked in an **isolated container** that only
Honcho's own network reaches (health, loaded configuration, authentication). Only after those checks
does the upgrade count as done and the real api start for agents. So no agent can store anything in
a version that later fails its checks.

If it fails before migrating, nothing changed: `agx honcho up` starts the old version again. If it
fails while migrating or afterwards, or is interrupted there (Ctrl-C, a crash), the database may be
partly migrated: the api and deriver stay stopped, `up` and VM snapshot restores refuse, and the
message names the pre-upgrade generation. Then either

- `agx honcho restore <generation>` brings back the old version and data, or
- `agx honcho up --upgrade` tries again once the cause is fixed, to any version except the one the
  failed upgrade started from (the first failure's generation stays the restore point). Going back
  to that version by tag is refused; that is what the restore is for.

## With rollback, snapshots and rebuild

- **Agent rollback** restores an old `docker-compose.yml` from its snapshot; agx replaces the
  Honcho services in it with today's (or drops them, after a `destroy`) before writing it.
- **VM snapshots** contain Docker's container state. agx records the Honcho versions each snapshot
  carries, and refuses to restore a VM snapshot whose Honcho containers don't match the current
  database (taken before an upgrade, or before Honcho was installed), or any VM snapshot while an
  upgrade has failed or a Honcho command is unfinished. To roll an agent back anyway, restore only
  its archive: `agx rollback <name> --no-vm-snapshot`. After an allowed restore the stack is
  recreated with the current settings; if that fails, the restore still counts and agx tells you
  to run `agx honcho up`.
- **`agx vm rebuild`** brings Honcho back on the new VM before the agents start.
- **`agx vm destroy`** leaves Honcho's data, secrets and backups on the host; `agx honcho up`
  after `agx vm init` brings the stack back.
- **`agx vm migrate-data`** refuses while Honcho is installed.
- **`agx honcho destroy`** refuses while agents are connected (`agx memory disable <agent>` first, or
  `--force`). A destroy that keeps `honcho/secrets.json` does not revoke the agents' keys: after a
  later `agx honcho up` they work again, against empty workspaces.
- **`agx honcho restore`** names the connected agents in its question: their memories go back to the
  backup too.

## Removing it

`agx honcho destroy` takes a verified final backup (also with `--yes`; skip it with `--no-backup`),
removes the services, their network and the database directories, and keeps `honcho/secrets.json`
and every backup generation. `--purge` also removes the secrets; without them no generation can be
restored any more, so keep a copy in your host backup first. agx never deletes `backups/honcho/`.
An interrupted `destroy` continues, with its original options, when you run it again. If
`.honcho-state.json` is lost, agx can't identify the database, so `destroy` needs `--no-backup`.
`destroy` refuses while connected agents remain (`--force` overrides that) and while an
`agx memory enable` or `disable` of an agent is unfinished (run that first). An interrupted
`agx memory disable --purge` that is resumed after Honcho was destroyed finishes without contacting
Honcho: the workspace went with the database.

## Security

- Authentication is always on; agx generates the signing secret and never regenerates it for an
  existing database (that would lock agx out of its own database).
- Each agent's key reaches only its own workspace, and only the agent holds it. There is no way to
  revoke a single key: keys stay valid as long as the signing secret in `honcho/secrets.json`
  stays. Copies of an agent's `honcho.json` (in `agx export` archives, `.upgrades/`, host backups)
  carry its key.
- Endpoint URLs (`llm_base_url`, `[honcho.embedding].base_url`) may not carry credentials or a query
  string: they appear in the state file, backup manifests and `status --json`. Keys go through
  `agx honcho set-key`. Log output and error messages are scrubbed of database passwords and keys.
- The database container gets only its own password; the LLM key and signing secret reach only the
  api and deriver, through generated env files (mode 0600).
- Honcho's experimental ingest features, webhooks, telemetry, metrics and error reporting are off.
- Backup generations contain everything Honcho knows about everyone; they are written with mode
  0600 in a 0700 directory. Treat them like the people's messages themselves.

## Troubleshooting

`agx doctor` shows four Honcho rows (all warnings, never failures, so a memory-server problem can't
roll back an unrelated agent upgrade): `honcho_running`, `honcho_config`, `honcho_backup` and
`honcho_journal`, plus `<agent>.honcho_memory` for each connected agent (provider selected, the
pinned plugin enabled, `honcho.json` naming its workspace, no `HONCHO_*` overrides, and its key
accepted). `agx memory enable honcho <agent>` repairs a drifted agent.

| Symptom | Cause and fix |
|---|---|
| `up`: "resolved a different config than agx rendered" | Something overrides agx's rendered config (an extra env var, a changed default upstream). The message names the field. |
| `up`: "Refusing to start an empty database in its place" | The database directory is missing or empty although the deployment was initialised (data dir not mounted, directory deleted). Bring it back or restore a generation. |
| `up`: "the last Honcho upgrade failed" | Restore the named pre-upgrade generation, or retry with `agx honcho up --upgrade`. |
| "an interrupted `agx honcho up`/`destroy` is pending" | Run that command again to finish it. |
| "the journal … is unreadable" | agx won't guess what an interrupted command did. Check `agx honcho status`, then move the file out of `<data-dir>/.journal/`. |
| `up`: "no LLM API key stored" | `agx honcho set-key`. |
| `docker-compose.override.yml reaches into the Honcho stack` | agx never edits the override file; remove the listed entries. |
