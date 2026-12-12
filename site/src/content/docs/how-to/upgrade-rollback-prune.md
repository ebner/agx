---
title: "Upgrade, roll back, prune"
description: "Bring agents to a new upstream release with two snapshots and automatic rollback, roll back by hand, and clean up old upgrade artifacts."
sidebar:
  order: 2
---

`agx outdated` shows which agents are behind upstream; `agx upgrade` moves an agent to a new image tag after snapshotting its data (and the VM), and rolls back when the health checks fail afterwards. The steps are drawn in [How an upgrade runs](#how-an-upgrade-runs) below.

```bash
# Who's behind upstream? Read-only, no lock, safe any time.
agx outdated                        # every agent: current / outdated / unknown
agx outdated coder
agx outdated --include-prerelease   # compare against beta/rc tags too

# Bring one agent to the latest upstream release. Bare `upgrade`
# implicitly resolves the newest tag from GitHub Releases (same
# convention as `apt upgrade` / `brew upgrade`) and no-ops — no
# snapshots, no downtime — when the agent is already there.
agx upgrade coder

# Pin an explicit tag instead (skips the upstream check). Auto-rollback
# on doctor failure.
agx upgrade coder --tag v1.2.4

# Force-refresh at the current pin (no version change): full
# snapshot + recreate + doctor cycle. Picks up env-file edits,
# recovers a wedged container.
agx upgrade coder --recreate

# Upgrade everything; canary first
agx upgrade --all --canary coder

# Restore from the latest pre-upgrade snapshot if something went sideways
agx rollback coder --yes

# Or pick a specific snapshot id (filename, suffix-match, or pre-upgrade-*
# multipass snapshot name to restore only the VM):
agx rollback coder --snapshot coder-20260512T120000Z.tar.zst
agx rollback coder --snapshot pre-upgrade-coder-20260512T120000Z

# Restore only the host archive, leave the VM disk alone
agx rollback coder --no-vm-snapshot
```

Semantics worth knowing:

- **Bare `agx upgrade <name>` needs network** (GitHub Releases API). It *refuses* — rather than silently no-oping — when the latest tag can't be resolved; pass `--tag <T>` to pin explicitly or `--recreate` to refresh at the current pin. `--latest` is the explicit spelling of the same default behavior.
- **No-op short-circuit**: when the target tag equals the current pin (and `--recreate` isn't set), the command reports "already at X — nothing to do" and exits without snapshots or downtime.
- **Successful upgrades re-baseline `defaults.<type>_image_tag`** in `~/.config/agx/config.toml`. A failed-and-rolled-back upgrade never re-baselines.
- **`agx create` also starts on the newest upstream release** (GitHub's "latest", never a pre-release) and re-baselines the default once the agent is up. Offline, it falls back to the configured default with a warning; `--pinned` uses the default without asking GitHub, `--image-tag <T>` names one. Tags are always pinned concretely in compose — never `:latest`.
- **Release tag ≠ image tag.** Hermes images carry the release tag verbatim (`v0.21.6`); OpenClaw images drop the `v` (release `v2026.10.1` → `openclaw/openclaw:2026.10.1`). The toolkit converts automatically, including tags you pass with `--image-tag` / `--tag`, and ignores non-version release tags such as OpenClaw's `linux-stable` desktop channel.
- **A release without an image is skipped.** Upstream sometimes publishes a GitHub release before (or without) an image under that version tag — Hermes v0.21.7 shipped only as `:stable` / `:latest`. `create` then stays on the configured default with a warning, and `upgrade` refuses before taking any snapshot; pin an existing tag with `--tag` if you need it.
- **Old upgrade artifacts are pruned automatically.** After every successful upgrade, `agx prune` keeps the newest `[upgrades].keep_generations` (default 2) generations of host archives, `pre-upgrade-*` VM snapshots and superseded image tags per agent. The image each kept archive would roll back to is always kept too, whatever newer images are in the cache. Run `agx prune [name] --dry-run` to see what it would delete; `keep_generations = 0` turns the automatic pass off.
- **The restored `docker-compose.yml` goes through the same validation as every compose change.**
  agx extracts the rest of the archive first (the old compose may need files only the archive
  holds, such as a removed agent's `.env`), then replaces the compose's
  [Honcho](/agx/how-to/honcho/) services with today's (or drops them when Honcho is gone) and writes
  it. If it doesn't validate, the rollback fails and the current compose stays in place.
- **Honcho stays consistent.** A VM-snapshot restore is refused when the snapshot's Honcho
  containers don't match the current database (agx records them per snapshot), while a Honcho
  upgrade has failed, or while a Honcho command is unfinished — before anything is stopped.
  `--no-vm-snapshot` restores the agent's archive only, which with the data dir on the host is all
  of the agent's state: the restored compose names the old image, and Docker pulls it again if the
  VM no longer has it. (With `--data-dir-in-vm` the state lives in the VM snapshot, so the flag is
  refused there.)
- **Rollback never silently discards the present.** It overwrites the agent's data dir with the pre-upgrade snapshot, so everything the agent learned or changed since (skills, memories, sessions, config) would be lost. Before overwriting, the current state is exported to `<data-dir>/backups/pre-rollback/` (never auto-pruned; restore with `agx import`); the rollback aborts if that export fails. Under `--data-dir-in-vm` a VM-snapshot restore rewinds *every* agent's data, so every agent is exported first. The prompt shows the snapshot's age. Restored credentials may be stale — OAuth refresh tokens are single-use, so expect to re-authenticate providers that rotated since the snapshot.
- **A Hermes upgrade waits for the agent to answer.** Before the health checks, `agx upgrade` waits up to 6 minutes for the gateway to answer on its `/health` endpoint inside the container; if it doesn't, the upgrade rolls back like any failed check. Without the wait, the checks passed as soon as the container existed, even while it was still booting (the first boot of a Hermes v1.0 image spends about 40 s in its startup scripts). A gateway you stopped on purpose (`hermes gateway stop`) isn't waited for.
- **Interrupted upgrades resume faithfully.** The journal records the original old→new tags at begin time; re-running `agx upgrade <name>` completes *that* upgrade (skipping done phases) instead of re-resolving latest — a release that appeared upstream mid-crash can't silently retarget the resume.

`agx upgrade` takes two snapshots before touching anything: a host-data `.tar.zst` at `<data-dir>/.upgrades/<name>-<utc>.tar.zst` and a multipass VM snapshot `pre-upgrade-<name>-<utc>`. Both are listed in the upgrade outcome JSON / human output.

## Plugins Hermes installs on its own

Since v0.23.5, Hermes installs the plugin catalog's "default" plugins into every profile by itself: at
every container start, when a profile is created, and from CLI runs. On v1.0.0 those are `google` (the
Gemini provider), `hermes-mobile-app-connector` (phone pairing and push notifications), `qqbot` and
`weixin` (messaging adapters). Hermes reads the list from its online catalog, so it can grow without a
new image. It also installs optional Python packages the first time a feature needs them.

agx turns both off: every Hermes container gets `HERMES_DISABLE_LAZY_INSTALLS=1`, so an agent only
carries what you install. Agents created before this change get it with `agx reseat <name>`; do that
**before** their first Hermes v1.0 start, or the four plugins are already there. What you install
explicitly still works, dependencies included: `agx memory enable`, `hermes plugins install <name>
--yes-deps`, `hermes plugins enable <name>`, `hermes pm install`. What agx connects itself is installed explicitly too: an agent wired to
[Firecrawl](/agx/how-to/firecrawl/) gets Hermes' Firecrawl SDK at `agx create`, `agx reseat` and `agx firecrawl up`.

`agx doctor` lists default plugins Hermes already installed (`<name>.default_plugins`), per profile, with
the command to remove each:

```bash
agx exec coder -- hermes plugins remove google
agx exec coder -- hermes -p work plugins remove google   # a named profile
```

A removed default stays removed. To get Hermes' behaviour back, set the variable to `0` for the agent in
`docker-compose.override.yml`:

```yaml
services:
  hermes-coder:
    environment:
      HERMES_DISABLE_LAZY_INSTALLS: "0"
```

## How an upgrade runs

Each step is a phase in the upgrade's journal (see
[Recovery from a crashed operation](/agx/how-to/troubleshooting/#recovery-from-a-crashed-operation)),
so an interrupted upgrade resumes where it stopped. On `bare_metal` there is no VM snapshot; the
data tarball is the only rollback point.

```mermaid
flowchart TD
  A["agx upgrade coder"] --> B{"target tag = current pin<br/>and no --recreate?"}
  B -- yes --> Z["already at the target:<br/>nothing to do"]
  B -- no --> C["host_data_snapshot<br/>data tarball in .upgrades/"]
  C --> D["vm_snapshot<br/>pre-upgrade VM snapshot"]
  D --> E["tag_pinned<br/>new tag written to compose"]
  E --> F["pulled"]
  F --> G["recreated"]
  G --> H["config_migrated<br/>hermes config migrate"]
  H --> I{"doctor_passed?<br/>gateway answers, then doctor"}
  I -- yes --> J["re-baseline the default tag,<br/>prune old generations"]
  I -- no --> K["automatic rollback:<br/>compose tag reverted"]
```

Which agent state survives an upgrade, a recreate or a rollback is described in [What survives restarts, recreates and upgrades](/agx/concepts/data-layout/#what-survives-restarts-recreates-and-upgrades).
