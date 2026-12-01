---
title: "Agent files and host folders"
description: "Edit an agent's files through its container, view its state from the host, and share host folders with an agent."
sidebar:
  order: 5
---

Three ways to get at files, from the smallest to the largest change: edit one of the agent's own files through its container (`agx edit`), mount a view of its whole state directory on the host (`agx access`), or give the agent access to one of your folders (`agx mount`).

## Editing an agent's files (`agx edit`)

An agent's state (`<data-dir>/<name>/.data/`) is owned by a rootless-Docker subuid under mode 700, so you can't just open `SOUL.md` from the host. `agx edit` goes through the running container instead — no sudo, no host-side access, and it works the same under `--data-dir-in-vm`:

```bash
agx edit coder SOUL.md
agx edit coder skills/my-skill/SKILL.md
agx edit coder config.yaml                 # validated like every toolkit config write
agx edit coder SOUL.md --profile work      # path relative to the profile's home
```

- Hermes only; the container must be running (`agx start <name>`). For a stopped agent or OpenClaw, use `agx exec` / `agx export`.
- `PATH` is relative to `/opt/data` (or the `--profile` home). It is resolved once inside the container and must stay inside that home; regular UTF-8 text files up to 1 MiB only — it will refuse `state.db` and friends.
- Anything that *resolves* to a `config.yaml` (default or profile, including through a symlink) is written by the same validated writer as the rest of the toolkit: staged, re-read for conflicts, and checked with `hermes config validate`. A YAML error re-opens the editor.
- The edit buffer lives in a private directory under `$XDG_RUNTIME_DIR` (tmpfs), never in the VM-shared data dir. If the write is refused — the file changed inside the agent meanwhile, validation failed, the editor crashed after saving — the buffer is **kept** and its path printed.
- The conflict check is optimistic: the file is re-read under the toolkit lock right before writing. That protects against other `agx` commands, not against Hermes rewriting the same file in that instant.
- `/opt/data/.env` is Hermes' own env file. Toolkit-managed per-agent secrets live in `<data-dir>/<name>/.env` — use `agx secret` for those.
- Needs an interactive terminal; uses `$VISUAL`, then `$EDITOR`.

## Reading agent files from the host (`agx access`)

The agent's runtime container writes its state into the bind-mounted data dir as a rootless-Docker subuid (typically host uid `100999`, mapped from container uid `1000`) under mode 700. `ls ~/agents/coder/.data` fails with permission denied, and that can't be fixed at the source: the container's uid map is one-to-one and your host uid is already taken by *container root*.

`agx access mount` gives you a second path to the same directory — an **idmapped bind mount** under `~/agents-view/` in which the owner ids are swapped, so through the view you simply *are* the owner. Mode bits, the entrypoint's `chmod`s and ACL masks stop mattering. Nothing in the data dir changes.

```bash
agx access mount coder          # read-only view at ~/agents-view/coder
agx access mount coder --rw     # read-write (files you create are owned by the agent)
agx access list                  # registered views + mounted / not-mounted / stale
agx access unmount coder
```

For a quick edit you don't need a view at all — see [`agx edit`](#editing-an-agents-files-agx-edit).

### What it does

- One `sudo mount --bind -o ro,nosuid,nodev,noexec,nosymfollow,X-mount.idmap=…` — printed in full and confirmed before it runs (`--yes` skips the confirmation). The uid/gid in the mapping are read from the directory itself, not guessed from `/etc/subuid`.
- Hermes: `<agent>/.data` → `~/agents-view/<agent>`. OpenClaw: `<agent>/.openclaw` → `~/agents-view/<agent>/openclaw`; `workspace` is usually already yours and is skipped.
- Read-only unless `--rw`. To change mode, `unmount` first.
- `unmount` is `sudo umount` plus a plain `rmdir` of the empty mountpoint. **Never `rm -rf` a view path yourself** — while mounted it *is* the agent's data.

### Surviving reboots

Mounts don't persist. `access mount` prints a ready-made `/etc/fstab` line (also in `agx --json access list` as `fstab_line`); add it yourself — the toolkit never edits `/etc`. It carries `nofail`, so a missing agent directory can't block boot. Until you add it, `agx doctor` warns after a reboot:

```
WARN  coder.host_view  host view /home/user/agents-view/coder is not-mounted — add its fstab line … or re-run `agx access mount coder`.
```

Doctor is silent if you never registered a view. Drop the fstab line again when you `unmount`.

### Caveats

- **The view is a second path to the same data, secrets included.** Exclude `~/agents-view` from host backups (`duplicity --exclude`) — otherwise it's archived twice — and remember that anything allowed to read your home can read it while mounted.
- **Don't open `*.db` files through the view while the agent runs.** The host and the VM share no locks or shared memory; a host-side SQLite client on a live WAL database is a corruption risk. Use `agx conversations export` or stop the agent first.
- `nosymfollow` is deliberate: the view carries agent-written content into your host namespace, and a planted `notes.md -> ~/.bashrc` must not resolve there. Symlinks inside the view show up but can't be followed.
- `agx remove`, `agx rename` and `agx vm migrate-data` refuse while a view is registered for the agent — `agx access unmount <agent>` first. A view whose directory was deleted underneath it shows as `stale`.
- View location: `[paths].host_view_dir` in `config.toml` (default `~/agents-view`). It must not be inside the data dir (it would be shared into the VM) nor contain it.

### Backend differences

| Backend | `agx access mount` |
|---|---|
| `multipass` / `libvirt`, host-mounted data dir | works |
| `bare_metal` | works — rootless Docker runs on the host, so agent files are subuid-owned there too |
| `--data-dir-in-vm` | refused — nothing on the host to view; use `agx edit`, `agx exec` or `agx export` |

Requirements: Linux ≥ 5.12 with a filesystem that supports idmapped mounts (ext4, xfs, btrfs, …) and util-linux ≥ 2.39. On hosts without it (macOS, old kernels) the `mount` error is shown as-is; `agx edit` works everywhere.

## Sharing host folders with an agent (`agx mount`)

Give an agent access to a specific folder on the host. The toolkit handles the two hops the folder needs to traverse before the agent container sees it: host → VM mount → docker bind volume. On `bare_metal` there is only one hop: the Docker daemon runs on the host and binds the folder directly.

```bash
# Default: ro, target both runtime + sandbox on Hermes
agx mount add coder --host ~/projects/x --container /workspace/x

# Read-write (will prompt; --yes to skip the warning)
agx mount add coder --host ~/data --container /workspace/data --rw

# Sandbox-only: written to terminal.docker_volumes, which only Hermes' docker
# sandbox reads. That sandbox doesn't work under agx, so this reaches nothing today.
agx mount add coder --host ~/scripts --container /workspace/scripts --target sandbox

# OpenClaw — runtime only (sandbox concept is Hermes-specific)
agx mount add bob --host ~/projects --container /workspace/projects

# List, then remove
agx mount list coder
agx mount remove coder --container /workspace/x

# Apply immediately rather than reminding you to restart
agx mount add coder --host ~/projects/x --container /workspace/x --restart
```

### Defaults

- **Read-only** unless `--rw`. The AGENTS.md threat model is explicit: a prompt-injected agent can be persuaded into destructive ops on any writable mount.
- **No credentials, no agx state.** `add` refuses a folder that is, is inside, or contains `~/.ssh`, `~/.gnupg`, `~/.aws`, `~/.azure`, `~/.kube`, `~/.docker`, `~/.codex`, `~/.claude`, `~/.netrc`, `~/.password-store`, keyrings, `~/.config/{agx,gcloud,gh}`, browser profiles (Linux and macOS locations), the data dir, the `agx access` view root or any registered view — so `~` and `/` too. Symlinks are resolved first. Read-only doesn't help here: it protects a file from changes, not the secret in it from use.
- **`--rw` on git metadata warns.** When the folder is a git checkout, contains checkouts, or is git metadata itself (`.git`, `.git/hooks`), an agent that can write `.git/hooks` or `.git/config` (`core.hooksPath`, `core.fsmonitor`, aliases) gets code run as you the next time you use git there on the host. Prefer read-only, or check `git config --local --list` and `.git/hooks` before using git there.
- **`--target`** defaults per agent type: **Hermes → `both`** (runtime container + Hermes sandbox via `terminal.docker_volumes`; the sandbox half has no effect under agx, see the [threat model](/agx/concepts/threat-model/#1-no-docker-socket-in-agent-containers)), **OpenClaw → `runtime`** (sandbox is Hermes-only).
- **Per-agent isolation.** On the VM backends each agent gets its own VM-side mount target at `/home/ubuntu/host-extras/<agent>/<hash>-<basename>` — no cross-agent sharing. Two agents wanting the same host folder both run `agx mount add`. On `bare_metal` the bind source is the host folder itself.

### What lives where

| File | Owner | Purpose |
|---|---|---|
| `<data-dir>/<agent>/.mounts.json` | toolkit | Source of truth for that agent's extra mounts. |
| `<data-dir>/docker-compose.override.yml` | toolkit + user | Toolkit appends `volumes:` entries here; the main `docker-compose.yml` is left alone so `agx reseat` / `agx upgrade` don't clobber the additions. |
| `<data-dir>/<agent>/.data/config.yaml` (`terminal.docker_volumes`) | toolkit | Hermes sandbox mount list. |

### Backend differences

| Backend | Add | Remove |
|---|---|---|
| multipass | Stops the VM, runs `multipass mount --type native`, restarts (~30s downtime). The toolkit prompts; `--yes` skips. | Live `multipass umount` (no stop needed). |
| libvirt | Hot-attaches a virtiofs `<filesystem>` block via `virsh attach-device --live --config` + `mount -t virtiofs` + `_netdev` fstab entry inside the guest. No downtime. | Hot-detach via `virsh detach-device --live --config` + in-guest umount + fstab cleanup. |
| bare_metal | No VM step: the compose/sandbox volume entry binds the host folder directly (`<host-folder>:<container-path>`). ACLs are applied exactly as on the VM backends — the agent is a subuid on the host too. | No VM step. Also strips the `/home/ubuntu/host-extras/…` source that toolkit versions before this fix wrote on bare-metal (those mounts never worked). |

### Reserved container paths

The toolkit refuses container paths that would shadow its own bind mounts or the agent's install: `/`, `/opt`, `/opt/data`, `/opt/hermes`, `/home/hermes`, `/home/node`, `/home/node/.openclaw`, `/run`, `/proc`, `/sys`, `/dev`, `/etc`, `/usr`, `/var` — and anything beneath them (other than `/` itself). Pick something under `/workspace/`.

### Restart required

Both add and remove leave the running container with stale state until the next restart. The output reminds you:
```
agent restart required: agx restart coder
```
…or pass `--restart` to apply immediately.

### Export / import semantics

`agx export <agent>` includes the agent's `.mounts.json` in the tarball as metadata. `agx import <agent>` deliberately does NOT re-apply those mounts (host paths likely differ on the destination machine) — instead, it surfaces them as `agx mount add ...` commands you can copy-paste and edit.

### Safety knobs

- `--rw` prompts unless `--yes`/global `--yes`. Pick narrow read-only mounts wherever possible.
- Under agx, a Hermes agent's `terminal` and `execute_code` tools run in the runtime container (`terminal.backend: local`; Hermes' docker sandbox doesn't work here). So any folder you mount with `--target runtime` or `both` is visible to the LLM's tools too. There is no way to mount a folder for your own `agx exec` scripts only.

### Auto-ACL: how the user and the agent both see the folder

The agent (uid 1000 inside the container, which maps to host subuid 100999) and you (uid 1000 on the host) are *different uids* under rootless Docker. Without intervention, files would land owned by 100999 with the agent's umask — you wouldn't be able to read what the agent wrote, and the agent wouldn't be able to read your mode-600 files. `agx mount add` solves this automatically:

- **Read-only mount** (default): grants the agent's subuid `rX` on existing files + sets a default ACL so future files you add inherit the grant.
- **`--rw` mount**: grants the agent's subuid `rwX` for both directions, AND adds a default ACL granting your uid `rwx` so files the agent writes back are readable by you.

This applies on every backend, `bare_metal` included — rootless Docker maps the container uid to a subuid there as well. No sudo needed (you own the host folder). Probed first — if the filesystem doesn't support ACLs (FAT/exFAT/network mount), the mount still works but you'll see a warning about likely permission errors on mode-restrictive files.

`agx mount remove` strips the toolkit-added ACL entries; any unrelated entries you added by hand are left in place.
