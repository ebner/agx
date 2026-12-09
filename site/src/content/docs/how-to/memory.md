---
title: "Memory backends"
description: "The managed memory backends for Hermes agents, including Honcho, and the external Ollama endpoint some of them use."
sidebar:
  order: 10
---

Hermes agents start with built-in memory. The toolkit ships four managed alternatives:

| Plugin       | What it needs                                            |
|--------------|----------------------------------------------------------|
| `honcho`     | The Honcho memory server (`agx honcho up`); per-person memory across conversations. See [Honcho memory server](/agx/how-to/honcho/#connect-an-agent) |
| `holographic`| Nothing — works with Codex auth alone, fully local; installed from the Hermes plugin catalog on v0.22.0+ |
| `mem0`       | Ollama (preferred) or `OPENAI_API_KEY`; Hermes < v0.22.0 only |
| `openviking` | Ollama (sibling docker service from Volcengine); Hermes < v0.22.0 only |

```bash
agx memory list                            # plugins + tier + summary
agx memory enable holographic coder        # zero-dep, in-process
agx memory enable honcho coder --peer-name alice   # the Honcho memory server
agx ollama configure --url http://192.168.1.50:11434  # point at an existing Ollama (not localhost)
agx memory enable openviking coder         # sibling service (Hermes < v0.22.0 only)
agx memory status coder
```

**Built-in memory is always on.** A backend adds recall on top of
`MEMORY.md` / `USER.md`, it doesn't replace them, and only one backend
can be active. The built-in files have hard character caps
(`memory.memory_char_limit`, default 2200; `memory.user_char_limit`,
default 1375). Once they're full, new facts need an existing entry
shortened or removed, and Hermes' background review may not do that
unattended: it stages the change under `/opt/data/pending/memory/` for
you to review in chat with `/memory pending`, then
`/memory approve <id>` or `/memory reject <id>`. A queue nobody reviews
means the agent has stopped learning. Raising the caps costs prompt
tokens on every turn (roughly one token per 2.75 characters). What the
caps did over a year of synthetic family messages, and sizes to start
from, are in [Sizing the built-in notes](/agx/concepts/memory-and-privacy/#sizing-the-built-in-notes).

**An agent shared by several people** puts these notes into every
person's prompt, and Hermes' own search over past conversations reaches
everyone's chats. What each backend and setting changes for who can learn
what is in [Memory and privacy in a shared agent](/agx/concepts/memory-and-privacy/).

**Since Hermes v0.22.0 the backends are catalog plugins**, not part of
the image. For `holographic`, `enable` installs the plugin
(`hermes plugins install holographic --yes-deps --enable`, as the
runtime user, into the agent's data dir so it survives recreates) and
asks first, naming the catalog's repository and pinned commit: catalog
providers are community code that runs inside the agent, with access to
everything the agent can read. `--yes` skips the prompt. `mem0` and
`openviking` refuse on these images: their catalog plugins read their
own settings rather than the config agx writes, so set them up in the
agent with `agx exec <name> -- hermes memory setup <mem0|openviking>`.
`agx memory status` flags a provider that is selected but not installed
(the agent then runs on built-in memory alone).

The toolkit does NOT run Ollama for you — you point it at one you already run (host, LAN, Tailscale, or a hosted OpenAI-compatible service). `localhost` URLs are refused at config time because they'd resolve to the VM, not the host.

The toolkit manages three memory plugins for Hermes agents. Pick based
on what credentials / infrastructure you already have:

```bash
agx memory list                          # show what's available
agx memory enable holographic coder     # zero-dep, works with Codex alone
agx memory enable mem0 coder            # in-process, needs Ollama or OPENAI_API_KEY (Hermes < v0.22.0 only)
agx memory enable openviking coder      # sibling docker service, needs Ollama (Hermes < v0.22.0 only)
agx memory disable coder                # back to built-in
agx memory status coder                 # what's wired
```

Backends that need an embeddings + LLM provider read it from the
toolkit's `[ollama]` config. The toolkit does NOT run Ollama for you —
point it at an existing one:

```bash
agx ollama configure --url http://10.20.30.1:11434
agx ollama configure --url https://hosted.example/v1 --api-key sk_…
agx ollama status                        # reachability from VM + containers, configured models present
agx ollama clear
```

`localhost` / `127.0.0.1` / `0.0.0.0` URLs are refused — they resolve
to the VM itself, not to the host where Ollama actually runs. Use the
multipass NAT gateway (`multipass info <vm>` shows it; typically
`10.<x>.<y>.1`), a LAN/Tailscale IP, or a public hostname.

**Doctor checks worth knowing:**

- `holographic` + default host-mount: the SQLite WAL on 9p risk
  (matches the Hermes kanban/sessions trap). Switch to
  `agx vm init --data-dir-in-vm` if you're seeing `database is
  locked` errors.
- `holographic` needs NumPy — without it, the plugin silently degrades
  to FTS5-only (upstream issue #17350). The catalog plugin installs its
  own; for the plugin bundled with images before v0.22.0 the status
  command probes the image.
- `mem0` and `openviking` need a reachable Ollama URL — `agx ollama
  status` is the fastest way to confirm.
