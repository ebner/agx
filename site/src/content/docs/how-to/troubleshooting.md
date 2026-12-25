---
title: "Troubleshooting"
description: "Common symptoms and fixes, recovering from an interrupted operation, and two Hermes failure classes worth knowing."
sidebar:
  order: 16
---

## Symptoms and fixes

| Symptom | Likely cause | Fix |
|---|---|---|
| `agx vm init` errors with `bootstrap failed: docker_host=fail` | Rootless Docker setup didn't finish (often a transient network issue mid-install) | Re-run `agx vm init` — it's idempotent. |
| `agx create` fails with `operation not supported` on container start | The host data-dir mount is a `classic` (fuse.sshfs) multipass mount; rootless Docker can't bind-mount from sshfs. Pre-v0.1.2 VMs are affected. | Stop the VM, drop the classic mount, let `agx vm start` re-create it as native: `agx vm stop && multipass umount agents:/home/ubuntu/agents && agx vm start`. |
| `agx doctor` reports `user_docker_service=fail` | systemd-user died (lingering disabled, OOM, …) | `agx vm shell` then `loginctl enable-linger ubuntu && systemctl --user start docker.service`. |
| `agx doctor` reports `<agent>.docker_socket=warn` ("unused Docker socket mount") | The agent was created before 2026-11, when every Hermes container got the Docker socket | `agx reseat <agent>` removes it. |
| `agx doctor` reports `<agent>.docker_socket=fail` ("terminal.backend is 'docker'") | Hermes' docker sandbox doesn't work under agx, so the agent's terminal tools fail | Set `terminal.backend: local` with `agx edit <agent> config.yaml`, then `agx restart <agent>`. |
| `agx doctor` reports `<agent>.plugin_loads=warn` | The running Hermes gateway could not load a plugin when it started and works without it. "load timed out after 10s" often means that the plugin imports `gateway.run` while it loads, which waits for the gateway's own start | Fix the plugin (import gateway modules inside its hooks, not in `register()`) or turn it off with `agx exec <agent> -- hermes plugins disable <plugin>`, then `agx restart <agent>`. |
| `agx codex skill-enable` says it is disabled | It installs Codex into Hermes' docker sandbox, which doesn't work under agx | Expected; see the [threat model](/agx/concepts/threat-model/#1-no-docker-socket-in-agent-containers). |
| `agx create` refuses with "data directory already exists" | Previous run was interrupted, dir is on disk | `agx create coder --type hermes --reuse-data` if you intend to attach, or `rm -rf <data-dir>/coder` then re-create. |
| Mount on host has files owned by root or unknown UID | host UID/GID mapping wrong | `agx vm stop && agx vm start` — the start step verifies and remounts with `-u`/`-g` derived from the current host user. |

## Recovery from a crashed operation

The CLI writes a phase journal under `<data-dir>/.journal/<op>-<name>-<utc>.json` for every multi-phase op. If a command crashes mid-way, just re-run it — the journal causes already-completed phases to be skipped.

| op | phases (in order) |
|---|---|
| create | `data_dir_created` → `compose_updated` → `service_up` → `setup_done` (optional) |
| remove | `mounts_torn_down` → `container_stopped` → `compose_updated` → `data_dir_deleted` |
| rename | `dir_renamed` → `compose_updated` → `container_recreated` |
| upgrade | `host_data_snapshot` → `vm_snapshot` → `tag_pinned` → `pulled` → `recreated` → `config_migrated` → `doctor_passed` |

Upgrade journals additionally record the old and new tags at begin
time, so a resumed upgrade completes the original target instead of
re-resolving "latest" (see [Upgrade, roll back, prune](/agx/how-to/upgrade-rollback-prune/)). The
`config_migrated` phase runs `hermes config migrate` inside the
container (silent no-op for OpenClaw).

`remove`'s `data_dir_deleted` phase deletes `<name>/` **as root inside the VM** (on bare-metal: via `rootlesskit`, falling back to a printed + confirmed `sudo rm -rf`), because the agent's state is owned by a rootless-Docker subuid the host user can't traverse. It refuses — leaving the journal resumable — if the data share isn't mounted in the VM (`agx vm start` fixes that) or if anything is still mounted beneath the agent's directory. While a `remove` journal is pending, `agx create <same-name>` is refused: finish the removal first (`agx remove <name>`, with `--keep-data` if the data should survive). `backups`, `firecrawl` and `models` are reserved and can't be used as agent names.

Both commands keep `docker-compose.override.yml` valid: compose rejects a block there for a service that no longer exists. `remove` deletes the agent's `agx mount` entries, and refuses (before changing anything) while the block holds settings you added yourself, such as a published port, because agx never deletes those; remove the block by hand, then re-run. `rename` moves your block to the new service name, and refuses while the agent has `agx mount` entries (their VM-side paths include the agent's name): remove them, rename, and add them again.

`agx doctor` warns about any journal older than 24 hours. To clear a stuck journal once you've manually reconciled state, simply delete the file from `<data-dir>/.journal/`.

## Hermes ignores WhatsApp group messages after an upgrade

Symptom: the agent answers WhatsApp DMs normally and can still *send*
into group chats (cron notifications etc.), but never reacts to
anything written in a group. Nothing appears in any log at INFO —
`gateway.log` simply has no `inbound message ... @g.us` lines anymore.

Cause: Hermes v2026.7.1 shipped "fail-closed external-surface
defaults": every platform gained `dm_policy` / `group_policy` knobs
defaulting to `"pairing"`. DMs have a pairing handshake under that
default, and allowlisted senders keep working. Groups do **not** —
`_is_group_allowed` in `gateway/platforms/whatsapp_common.py` is a
hard `return False` under `pairing` (no group pairing flow exists).
A deployment with env-only WhatsApp config (no explicit
`group_policy`) silently loses all group ingress at the first upgrade
past v2026.7.1 — and because group traffic can be quiet for weeks,
the loss may go unnoticed for a long time.

Diagnosis, in dependency order (each step rules out a layer):

1. `grep 'g.us' <data>/logs/gateway.log` inside the container — if
   inbound group lines stop at some date, the gateway never sees them.
2. Bridge-level receipt: check mtimes of
   `/opt/data/whatsapp/session/sender-key-<groupjid>--*.json`. Fresh
   mtimes at the moment someone messaged the group prove Baileys
   receives AND decrypts group traffic — the drop is above the bridge.
3. Live policy: read the running bridge's env
   (`tr '\0' '\n' < /proc/<bridge-pid>/environ | grep WHATSAPP`).
   No `WHATSAPP_GROUP_POLICY` → the adapter is on the `pairing`
   default → groups are dropped in `_is_group_allowed`, silently.

Remediation: add BOTH lines to the agent's Hermes env file
(`/opt/data/.env` in-container, next to the other `WHATSAPP_*` keys),
then restart the gateway:

```
WHATSAPP_GROUP_POLICY=open
WHATSAPP_ALLOW_ALL_USERS=true
```

The second line is a **boot interlock opt-in**, not an access grant:
since the same hardening wave, the gateway refuses to start at all
("open policy without allow-all opt-in") when any policy is `open`
without it — setting only the first line takes the whole gateway down
(all platforms, crash-loop under s6). The flag is read only by that
startup guard and by the open-DM opt-in (irrelevant while `dm_policy`
stays `pairing`); the bridge never reads it. Real access control is
unchanged: the bridge's `WHATSAPP_ALLOWED_USERS` phone allowlist
(LID-aware via the session dir's `lid-mapping-*.json`) still gates
every sender, in groups and DMs alike.

Why not the tighter `group_policy: allowlist` with specific group
JIDs: the runtime reads `group_allow_from` only from the gateway
platform-config block (`config.extra`), which env-only deployments
don't have. The `WHATSAPP_GROUP_ALLOWED_USERS` env var is written by
the setup wizard but never read back by the runtime (upstream bug as
of v2026.7.x). If you need per-group restriction, that config block
has to exist first.

General lesson: upstream security waves can flip *defaults* under an
env-only config, and this class of change produces no error — the
feature just stops. After every `agx upgrade`, exercise each
connected platform's inbound path (a test message per platform,
groups included), not just "the agent responds somewhere".

## /opt/data permission drift (and how `agx fix-perms` resolves it)

Symptom: `agx exec coder hermes <anything>` crashes on import with
`PermissionError: '/opt/data/.env'` (or similar files under
`/opt/data`).

Cause: The Hermes image entrypoint *should* `usermod -u $HERMES_UID
hermes` on container start so the in-container `hermes` user matches
the toolkit's runtime uid (1000). When it doesn't (entrypoint skipped
on a stale running container, image-level changes, env-var
interpolation failure), `/opt/data` ends up owned by uid 10000 with
mode 700. `agx exec` runs as uid 1000 → falls to "other" perms on
a 700 dir → EACCES on every traversal.

Detection: `agx doctor` runs a per-Hermes-agent probe that stats
`/opt/data` as the runtime uid and flags failures or owner mismatches
with the precise remediation command.

Remediation: `agx fix-perms <agent>`.

```bash
agx fix-perms coder
```

This is the one-shot fix:

1. Stops the container.
2. Force-removes it (so `compose up` can't decide "no drift, keep
   running" and skip the entrypoint).
3. Brings it back up — entrypoint runs from scratch.
4. Queries the *actual* hermes uid that resulted (whether the
   entrypoint did or didn't honour HERMES_UID).
5. `chown -R <huid>:<huid> /opt/data` so files line up with the live
   runtime user.
6. `chmod 755 /opt/data` so the toolkit's `agx exec` at uid 1000
   can traverse the dir even when the entrypoint failed to align
   hermes (band-aid for the worst case). Per-file modes are untouched
   — secrets at mode 600 (`auth.json`, `auth.lock`) stay private.
7. `chown` of image-baked paths the runtime user writes into — see
   below.

When the entrypoint succeeded, output is `ok` and hermes uid = 1000.
When it didn't, output is `PARTIAL`: traversal works, but the
underlying image issue persists and you should investigate the
entrypoint of your pinned Hermes image tag.

### Image-baked paths the runtime user writes into

`/opt/data` is mounted from the host (so its perms persist), but
Hermes also writes into image-baked paths *inside* the container's
overlay filesystem — and those get wiped on every recreate.

The known target:

- `/opt/hermes/scripts/` — where `hermes setup` installs per-bridge
  helpers (e.g. the WhatsApp bridge's `npm install` lands at
  `whatsapp-bridge/node_modules/`). Image-baked root-owned by
  default. Without a chown to uid 1000, `hermes setup` (or a
  re-run of one of its install branches) hits `EACCES: permission
  denied, mkdir '/opt/hermes/scripts/whatsapp-bridge/node_modules'`.
The toolkit chowns it after every container recreate (in
`fixperms_cmd.chown_hermes_install_paths`, called by `agx create`,
`agx fix-perms` and `agx reseat`) and again on every container boot
via the cont-init hook. The runtime user's HOME is `/opt/data`, which
is persisted, so caches and dotfiles survive recreates.

If you ever see an `EACCES` on a path inside `/opt/hermes/` that
*isn't* covered, add it to `fixperms_cmd.HERMES_WRITABLE_PATHS`
rather than chowning manually.
