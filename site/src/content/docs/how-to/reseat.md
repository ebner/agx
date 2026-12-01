---
title: "Reseat after a toolkit upgrade"
description: "Rewrite an agent's compose service block from the current template so it picks up toolkit changes."
sidebar:
  order: 3
---

Compose service blocks are written once at `agx create` time and not
touched afterwards. If a toolkit version adds a new env var to the
service fragment (e.g. `HERMES_UID`), pre-existing agents keep their
stale block until you reseat them.

```bash
agx reseat coder
```

What it does:

1. Reads the agent's existing compose service entry.
2. Extracts the port, image tag, `env_file` additions (per-agent
   secrets), and `depends_on` additions (sidecars like OpenViking) so
   they survive the regeneration.
3. Re-renders the service block from the current toolkit fragment —
   picks up any new env var, volume, or other template changes.
4. Force-recreates the container so the new block actually takes
   effect (a plain `docker compose up -d` often decides "no drift, keep
   the running container" and skips the entrypoint).
5. For Hermes agents, additionally re-aligns `/opt/data` ownership
   (same chown/chmod dance as `agx fix-perms`).

When to run it: after upgrading the toolkit, if `agx doctor` flags
something or if `agx exec <name> …` starts misbehaving. Safe to
run any time — preserves all stateful agent data.
