# Changelog

All notable user-visible changes. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow [Semantic Versioning](https://semver.org/) (before 1.0, minor versions may break things).

Entries marked **reseat** need `agx reseat <name>` on existing agents to take effect.

## [Unreleased]

## [0.7.0] - 2026-12-25

### Added
- `agx doctor`: `<name>.plugin_loads` warns when the running Hermes gateway (default or a named profile's) could not load a plugin at its start, with the plugin and Hermes' reason. Hermes carries on without such a plugin and only logs it, so whatever the plugin did stops silently.
- `agx doctor-cron` mails two warnings like failures: `<name>.plugin_loads`, and `web_cert` (the HTTPS certificate is about to expire, a renewal failed, or the renewal cron entry is gone; the HTTPS page already said so, but it was only listed in other mails). A "recovered" mail follows once doctor has seen the problem fixed. All other warnings are still only listed. `status` and the JSON of `run` list it under `mailed_warnings`.

## [0.6.0] - 2026-12-15

### Added
- `agx web`: HTTPS for agent web UIs under your own domain, tailnet only. Each exposed agent gets `https://<agent>.<web.domain>` on port 443 of the VM's tailnet address, with one wildcard certificate from Let's Encrypt (DNS-01 at Cloudflare or Hetzner DNS, `set-domain --dns-provider`; obtained and renewed daily by the official lego image; the token never reaches the proxy or an agent). Hetzner Console tokens are scoped to a project, so a domain's zone alone in its own project gives a token that reaches nothing else (Hetzner support is tested against a model of its API, not yet against the live service). With `set-domain --acme-alias <name>` you keep the two records of the agents' domain yourself (`*.<domain> A`, `_acme-challenge.<domain> CNAME <name>`), agx only checks them, and the token only needs the zone of a spare domain where lego answers the challenge. A hardened stock Caddy in the VM serves exactly the exposed names; `tailscale serve --tcp=443` passes TLS through to it. Commands: `set-domain`, `set-token`, `up`, `expose`, `unexpose`, `mobile`, `renew`, `status`, `logs`, `down`, `destroy`. `expose` sets up the Hermes Webapp itself (`webapp.*`, `public_url`, `dashboard.trusted_proxies` = the proxy, so cookies are `Secure`) and routes an agent only after it proved from inside the agent that the UI refuses anonymous requests; it refuses while the UI port is also published elsewhere. OpenClaw gateways are checked (token auth, trusted proxy, allowed origin) and agx prints the `openclaw config set` commands until they qualify. `agx web mobile` installs Hermes' mobile-app connector on request, pinned to the image's catalog. libvirt with the data dir on the host only. See https://ebner.github.io/agx/how-to/https/
- `agx doctor`: `web_proxy`, `web_cert` (expiry, last renewal, cron entry), `web_dns`, `web_serve` and `<agent>.web_url`, warnings only.

### Changed
- `agx remove` unexposes an agent from `agx web` first; `agx rename` refuses while it is exposed; `agx rollback` keeps today's web proxy in a restored compose; VM snapshot restores are refused when they would bring back an exposure withdrawn since; `agx tailscale down` refuses while `agx web` is up; `vm migrate-data` refuses while it is set up.


## [0.5.0] - 2026-12-12

### Added
- `agx doctor`: `<name>.firecrawl_sdk` warns when a Hermes agent wired to agx's Firecrawl lacks the Firecrawl SDK, so its web search would fail.
- `agx doctor`: `<name>.web_keyless` warns per profile where Hermes' anonymous public web search is still on, with the command to turn it off.
- `agx doctor`: `<name>.default_plugins` warns when Hermes installed catalog plugins on its own (per profile, with the `hermes plugins remove` command for each), and when an agent's container doesn't have agx's opt-out yet (`agx reseat <name>`). agx never removes plugins itself.

### Changed
- `agx create` and `agx reseat` set `web.keyless_fallback: false` in a Hermes agent's default profile and every named profile that doesn't set it. Without a web backend of its own, Hermes otherwise sends searches and page fetches to anonymous public services (exa, parallel, Firecrawl's cloud, keenable), and with one it retries a failed call there once. A value you set is left alone. **reseat**
- Hermes agents only carry what you install. Since v0.23.5 Hermes installs the plugin catalog's "default" plugins into every profile by itself (on v1.0.0: `google`, `hermes-mobile-app-connector`, `qqbot`, `weixin`; the online catalog can add more) and installs optional packages on first use. Every Hermes container now gets `HERMES_DISABLE_LAZY_INSTALLS=1`, which turns both off; explicit installs (`agx memory enable`, `hermes plugins install --yes-deps`, `hermes plugins enable`) still work. What agx itself connects is installed explicitly: `agx create`, `agx reseat` and `agx firecrawl up` install Hermes' Firecrawl SDK (`hermes pm install --extra firecrawl`, several hundred MB of dependencies) into agents wired to agx's Firecrawl, which Hermes otherwise fetched on the first search. Reseat before an agent's first Hermes v1.0 start. Set the variable to `0` in `docker-compose.override.yml` to get Hermes' behaviour back. **reseat**
- `agx upgrade` of a Hermes agent waits (up to 6 minutes) for the gateway to answer on its `/health` endpoint before the health checks, and rolls back if it doesn't. The checks used to pass as soon as the container existed, even while it was still booting; the first start of a Hermes v1.0 image spends about 40 s in its startup scripts. A gateway stopped on purpose isn't waited for.

### Security
- Hermes containers no longer get a `PATH` from agx; the image's own applies. agx's pinned `PATH` listed `/opt/data/.local/bin`, a directory the agent can write to, so a program the agent put there (a fake `chown`, say) could run as container root when agx or a boot script ran a command as root. Hermes v1.0.2 removed that directory from root's `PATH` itself; the pin would have undone that. Commands agx runs as root, and its boot hook, now use a fixed list of root-owned directories on every image version. **reseat**

### Fixed
- `agx prune` (also the automatic prune after `agx upgrade`) kept the newest image tags but could delete the one `agx rollback` restores: an unrelated newer tag in the VM's cache pushed it out. It now also keeps every image named by an upgrade archive it keeps, for every agent; when an archive can't be read it keeps all images.
- Toolkit writes to a Hermes agent's `config.yaml` (`agx secret set`, `agx model use`, `agx memory enable`, `agx edit`, …) are now actually validated before they replace the file, with Hermes' own structure check; only errors the change introduces refuse the write. The old check pointed Hermes at the staged file through a variable Hermes doesn't read, so it never validated anything.
- `agx doctor` reported `<name>.model_set` and `<name>.credential_pool` as "container not up" for a running agent that has no `auth.json` yet (a new agent before its first provider login): the "No such file or directory" from reading the file was taken for Docker's "No such container". The same loose match is gone from `agx profile list`, `agx conversations`, the Firecrawl status probe and the other doctor checks.

## [0.4.0] - 2026-12-11

### Added
- Docs: [Memory and privacy in a shared agent](https://ebner.github.io/agx/concepts/memory-and-privacy/), for agents that serve several people: where a Hermes agent's memory lives, how each recall path works, which Hermes, Honcho and agx settings change who can learn what, and the measurements of a pilot with a synthetic family (recall levels, Honcho tools and Hermes' chat search on and off, and an agent without Honcho), plus a year-long history test and the measured recommendation for shared agents (built-in memory, chat search and a confidentiality rule in `SOUL.md`; Honcho answered worse there).
- `bench/honcho/`: a long-history dataset (`world_long.py`: a synthetic year, ~1,900 family messages, changing facts, early one-off facts, paraphrased questions, look-alike details); `make_dataset.py` and `validate_dataset.py` take `--world`/`--dataset`, and generation resumes after an interruption.
- `agx honcho`: a self-hosted [Honcho](https://github.com/plastic-labs/honcho) memory server per VM (api, deriver and Postgres with pgvector; data in `<data-dir>/honcho/postgres/`), configured in `[honcho]`. Defaults from a model benchmark: GLM 5.3 Flash for every role and `bge-m3` (1024 dims) embeddings via OpenRouter, about $0.30 a month at a few hundred messages. `up` checks the database directory before every start, runs migrations only in its own jobs and verifies inside both containers that Honcho loaded the rendered settings (authentication on, webhooks, telemetry and experimental features off). Backups are verified generations in `backups/honcho/` (row counts taken from the dump itself), also taken by `agx export --all`; `restore` goes into a new database directory and is verified in a throwaway container before the running stack is touched; `up --upgrade` stops the stack, takes a verified pre-upgrade backup restored into a scratch database as proof, and on failure, Ctrl-C included, leaves the stack stopped with the exact restore command (or retry forward). Every `agx honcho` command first settles what an interrupted one left behind. An upgrade checks the new api in an isolated container before agents can reach it, and Honcho's tokenizer files are cached so the api starts without internet access. Agent rollback, VM snapshot restore and `vm rebuild` keep Honcho consistent; `migrate-data` refuses while it is installed. Supported on libvirt with the data dir on the host; other backends and `--data-dir-in-vm` are refused for now. See https://ebner.github.io/agx/how-to/honcho/
- `agx memory enable honcho <agent> --peer-name <name>`: connects a Hermes agent to the Honcho server, with its own workspace and a key for it alone (created inside Honcho, never on the host). Installs the Hermes plugin pinned to one commit (v1.3.0), writes its settings, checks access from the agent (own workspace readable, anonymous and foreign requests refused) and only then switches the agent's memory provider, so no message sees a half-finished setup. `--replace` switches an agent that uses another backend; `agx memory disable` returns to built-in memory (`--purge` also deletes the workspace). `agx honcho destroy` refuses while agents are connected (`--force`); `restore` names them. Each person's memory is built from their own messages; the agent's Honcho tools can still read about everyone in its workspace, so it is not a boundary between people. See https://ebner.github.io/agx/how-to/honcho/#connect-an-agent
- Agents connected to Honcho work with the rest of agx: `agx rename` hands the workspace over; `agx remove` asks separately whether to delete the workspace (`--purge-memory` / `--keep-memory`, one of them required with `--yes`, so a script never deletes memories by accident); `agx import`, `agx rollback`, `agx create --reuse-data`, `vm rebuild` and `agx start` remove Honcho settings agx doesn't recognise (the key before the agent starts, so it can't use another agent's workspace even briefly) and report agents whose restored files lost their connection; `agx honcho restore` re-creates a connected agent's lost workspace with its instructions. `agx honcho workspaces list|purge|forget` handles the workspaces of disconnected or removed agents. `agx doctor` adds `<agent>.honcho_memory` per connected agent.
- `agx doctor`: `honcho_running`, `honcho_config`, `honcho_backup` and `honcho_journal` (warnings only, so they can never roll back an unrelated agent upgrade).
- `agx rollback --no-vm-snapshot`: restore only the agent's host archive and leave the VM disk alone (refused with `--data-dir-in-vm`, where the state lives in the VM snapshot).
- `bench/honcho/`: a reproducible benchmark for choosing the LLMs and embedding model behind a self-hosted Honcho memory server. It runs a synthetic, multilingual family chat history (invented people only) through a local Honcho stack and measures fact extraction, answer accuracy, dream quality, leaks between family members, execution time and cost per model. See its README.

### Fixed
- `agx honcho destroy` refuses while an `agx memory enable` or `disable` of an agent is unfinished; destroying the server under it left the agent's journal unable to finish. A resumed `agx memory disable --purge` whose Honcho was destroyed meanwhile now completes (the workspace went with the database) instead of waiting for `honcho-api` forever.
- `agx export`, `agx export-cron` and the snapshot before `agx upgrade` no longer fail when the running agent deletes a file while it is being archived (GNU tar's "File removed before we read it", seen right after an agent restart). Files that change or disappear during the walk are tolerated, as changed files already were; real tar failures still stop the command.
- `agx rollback` writes the archive's `docker-compose.yml` through the same validation as every compose change (after the rest of the archive, which it may depend on); a compose that doesn't validate fails the rollback and the current one stays in place. It used to be extracted raw.
- Config errors name the field and the reason but no longer repeat the rejected value, which could be a credential.
- `agx memory` records are written atomically and a corrupt one is an error instead of "nothing enabled".
- `agx doctor` details (also in doctor-cron mail) and memory-plugin installer output have bearer tokens, database URLs and API keys removed.
- `agx vm snapshot` and `agx vm restore` hold `.agents.lock` while the VM is down, so they can't interleave with another agx command changing the deployment.
- Phase journals are flushed to disk (file and directory) at every step, so a power cut can't roll an interrupted command back to an earlier phase.
- `agx rename` (destination) and `agx import` now refuse reserved names like `create` always did; `honcho` joins the reserved names.
- `agx export --all` attempts every export even when one fails, then exits non-zero naming the failures (it used to stop at the first).
- `agx memory enable` did nothing on Hermes v0.22.0 and later: those images ship no memory providers, and agx only selected one, so the agent ran on built-in memory while agx reported the backend as enabled. `holographic` is now installed from the Hermes plugin catalog (`hermes plugins install holographic --yes-deps --enable`, into the agent's data dir so it survives recreates; the catalog pins the revision) after a confirmation that names the catalog's repository and pinned commit, since catalog providers are community code running inside the agent. An installed but disabled copy is enabled. `mem0` and `openviking` refuse on these images: their catalog plugins read their own settings, not the config agx writes (mem0 would default to Mem0's cloud), so configure them with `hermes memory setup <name>` in the agent. `agx memory status` flags a selected provider whose plugin is missing; holographic no longer reports NumPy as missing for the catalog plugin, which brings its own.
- `agx remove` deletes the agent's `agx memory` records along with its data, and `agx rename` moves them. Left behind, a new agent with the old name was reported as having that memory backend enabled, and a renamed agent as having none.
- `agx ollama status` checks that the configured `embed_model` and `llm_model` exist on the server, and lists the models that do.
- `agx remove` failed halfway through for an agent with `agx mount` entries or hand-added settings in `docker-compose.override.yml`: compose rejects an override block for a service that is gone. `remove` now deletes the `agx mount` entries and refuses up front, naming the block, while your own settings are there. `agx rename` moves the agent's override block to the new name, and refuses while the agent has `agx mount` entries.

### Security
- `agx mount add` refuses host folders that are, are inside, or contain credentials or agx state: `~/.ssh`, `~/.gnupg`, `~/.aws`, `~/.kube`, `~/.docker`, `~/.codex`, `~/.claude`, `~/.config/gh`, `~/.config/gcloud`, keyrings and browser profiles (Linux and macOS locations), `~/.config/agx`, the data dir (every agent's `.env` and `auth.json`), the `agx access` view root and every registered view. That includes `~` and `/`. A read-only mount protects a file from changes, not the secret in it from use.
- `agx mount add --rw` warns when the folder is a git checkout, contains checkouts, or is git metadata itself (`.git`, `.git/hooks`): an agent that can write `.git/hooks` or `.git/config` gets code run as you on the next host-side git command.
- `agx logs` (also `-f`) and `agx conversations` strip terminal control sequences from agent-written text before it reaches your terminal or a transcript file: clipboard writes (OSC 52), disguised links, cursor moves, carriage-return overwrites. Colour codes are kept in `logs`. `--json` output is unchanged.
- Agent containers get `pids_limit` (`[defaults].agent_pids_limit`, default 4096), so a fork bomb or runaway tool loop in one agent can't exhaust the VM's process table for the others. **reseat**
- Hermes containers no longer get the rootless Docker socket or `DOCKER_HOST`. Anyone who gets root in an agent container could use it to control the whole Docker daemon, and through it every agent's data and secrets (on `bare_metal`: the host user's files). Nothing else in the agent could use it. **reseat**; until then `agx doctor` warns (`<name>.docker_socket`).

### Changed
- Hermes containers get a fixed hostname, `hermes-<name>` (existing agents with `agx reseat`). Docker's default, the container id, changes with every recreate, and Hermes' Honcho plugin names a Honcho scope after it, so each upgrade or reseat started a new scope. `agx doctor` reminds connected agents that still lack it.
- The documentation is now a website, https://ebner.github.io/agx/, built from `site/` and published with each release. The runbook and tutorial are split into task-sized pages, with recommended setups, diagrams, and a CLI reference generated from the CLI itself. The `docs/` directory only points there; error messages and `pyproject.toml` link to the site.
- `agx doctor` fails a Hermes agent set to `terminal.backend: docker`: Hermes' docker sandbox doesn't work under agx, so the agent's terminal tools fail. The check used to fail with a "permission denied" from `docker ps` instead.
- Firecrawl reaches agents only through their container environment, which is what Hermes' web tools read. `agx firecrawl up` and `agx create` no longer add `FIRECRAWL_API_KEY`/`FIRECRAWL_API_URL` to `terminal.env_passthrough`: Hermes refuses them there and logged a warning on every config load. `up`, `down` and `destroy` remove the entries older versions added.
- `agx firecrawl up` names agents whose container was created before the stack existed and so doesn't have the settings yet (`agx reseat <name>` recreates it).
- `agx firecrawl down` leaves agents configured and records the stop, so `agx doctor` stays quiet about a deliberately stopped stack. A stack stopped with an older agx has no such record, so doctor warns about it once: run `agx firecrawl up` and `down` again.
- `agx codex skill-enable` refuses: it installs Codex into that sandbox, so it never worked. `agx codex skill-disable` still restores the sandbox image of an earlier enable; it leaves `terminal.backend` as it is, so switch an agent left on `docker` back to `local` as `agx doctor` describes.

## [0.3.0] - 2026-11-24

### Added
- `agx doctor-cron` also mails when upstream publishes a new release for an agent: at most every `[doctor_cron].update_check_hours` (default 24, `0` turns it off; `install --update-check-hours`), once per release, with the releases between the pinned and the latest tag and their condensed release notes.
- Rebuildable directories in the data dir (`.disks/` with the libvirt VM disk, `.images/`, `.seeds/`, `.staging/`, `.rebuild-staging/`, `.upgrades/`, `models/`) get a `CACHEDIR.TAG`, so `borg`/`restic`/`tar --exclude-caches` (duplicity: `--exclude-if-present CACHEDIR.TAG`) skip them. Written at `vm init` and `vm start`.
- `agx doctor` checks Hermes' web UI (`<name>.web_access`): every gateway Webapp or dashboard listener outside loopback must require sign-in (`fail` otherwise); it also warns about a configured listener that doesn't answer, and about the dashboard slot and a Webapp claiming the same port. The runbook describes turning on the Webapp (Hermes v0.23.4+) and moving from the dashboard slot to it.

### Changed
- `agx export` and the pre-upgrade data snapshot leave out package-manager caches (npm, uv, XDG) inside a Hermes agent's data dir; on a long-lived agent that is more than half of the archive. The same caches in the live data dir get a `CACHEDIR.TAG` for host backups. **reseat** (or the next `agx upgrade`)
- `doctor-cron` mails are sectioned (failing, recovered, warnings) and wrapped, and the `hermes_doctor` check lists the issues Hermes itself counts instead of the first warning lines.
- `agx vm init` uses the `libvirt` backend on Linux and `multipass` on macOS when `--backend` is omitted (before: `multipass` everywhere). Existing deployments keep their configured backend. On Linux, `agx vm init` first checks the libvirt stack (commands, `virtiofsd`, `/dev/kvm`, access to `qemu:///system`, the `default` network) and lists everything that is missing.

### Fixed
- `agx model use --context-length` writes the context window to Hermes' `providers:` map instead of the retired `custom_providers` list, which `hermes doctor` flagged; an existing legacy entry for the same endpoint is moved over.
- On Hermes v0.23.4+ images (no PyYAML), the doctor's web UI check reported nothing and `agx conversations` ignored the agent's freshness window; both now read `config.yaml` with ruamel.yaml as well.

### Removed
- The refusal of `dashboard.address` values other than loopback in toolkit config writes and `agx edit`: Hermes takes the dashboard address only from `--host`, so the setting it guarded had no effect. The doctor's `web_access` check replaces it.

## [0.2.0] - 2026-10-13

### Changed
- The CLI is now called `agx` (package `agx-cli`, config in `~/.config/agx/`). Live state keeps its names: the VM, the data dir and the crontab entries still say `agents`.
- `agx create` starts new agents on the newest upstream release instead of the configured default, and skips releases that have no published image.
- Hermes containers use `/opt/data` as `HOME`, so files written by `agx exec` sessions survive container recreates. **reseat**
- `agx rollback` exports the current state to `backups/pre-rollback/` before overwriting it.
- Toolkit writes to an agent's `config.yaml` refuse to overwrite changes the agent made in the meantime.

### Fixed
- OpenClaw 2.0: agents can write their state (the image runs as non-root `node`), image tags without the `v` prefix, and the new `.config` / `.local` state directories are persisted. **reseat**
- libvirt backend: `agx mount add` / `remove` work (virtiofs tag length, share detach).
- Host-side writes are only acted on once the VM sees them, which fixes `mount remove --restart` occasionally keeping the old mount.
- bare-metal backend: `agx mount` binds the host folder, every `docker` call uses the rootless socket, and `agx doctor` checks container-log rotation.
- Export pruning for an agent no longer counts or deletes archives of another agent whose name starts with the same prefix (`foo` vs `foo-bar`).

### Removed
- Retired commands `agx codex refresh` and `agx access grant/revoke` (replaced by `agx access mount`).
- Compatibility code for pre-release installs: the `.tar.gz` archive format, the `/home/hermes` runtime home, the old Codex bridge mount and the leftover-ACL hints.

## [0.1.1] and earlier

Initial development; see the git history up to tag `v0.1.1` (2026-05-12).

[Unreleased]: https://github.com/ebner/agx/compare/v0.7.0...HEAD
[0.7.0]: https://github.com/ebner/agx/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/ebner/agx/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/ebner/agx/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/ebner/agx/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/ebner/agx/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/ebner/agx/compare/v0.1.1...v0.2.0
[0.1.1]: https://github.com/ebner/agx/releases/tag/v0.1.1
