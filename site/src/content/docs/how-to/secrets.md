---
title: "Per-agent secrets"
description: "API keys for skills, stored per agent and wired into the container environment."
sidebar:
  order: 6
---

API keys for skills (Firecrawl, GitHub, etc.) go in a per-agent .env
file that the toolkit wires into the container via compose
`env_file:`. **Never** put them in `<data-dir>/.env` — that's a
project-level file shared across every container.

```bash
agx secret set coder FIRECRAWL_API_KEY            # hidden prompt
agx secret set coder GITHUB_TOKEN ghp_xxxx        # arg form
agx secret list coder                             # names only
agx secret unset coder FIRECRAWL_API_KEY
agx secret clear coder                            # nuke them all
```

Storage: `<data-dir>/<name>/.env`. Duplicity already covers it because
it sits under the host data-dir. The toolkit restarts the agent's
container automatically on each mutation so the new env takes effect
(compose only re-reads `env_file:` on container recreate).

Key names must match `^[A-Z][A-Z0-9_]*$`. Values may not contain
newlines. Secret values are never printed back — `list` returns names
only, JSON output never includes values.

Backfill: agents created before the secret command existed get their
compose `env_file:` clause added on first `secret set`. Idempotent.
