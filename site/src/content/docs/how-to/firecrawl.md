---
title: "Self-hosted Firecrawl"
description: "One Firecrawl stack per VM for web search and scraping, shared by every agent, pinned by digest."
sidebar:
  order: 8
---

One Firecrawl deployment per VM, shared across every Hermes agent the
toolkit manages — no per-agent setup needed.

```bash
agx firecrawl up                # first-time install + start
agx firecrawl up --upgrade      # re-resolve floating tags into fresh digests
agx firecrawl down              # stop; postgres data preserved
agx firecrawl status            # running? which agents are wired?
agx firecrawl logs              # tail api logs
agx firecrawl logs playwright -f
agx firecrawl destroy --yes     # nuke everything including postgres data
```

What `up` does:

1. On first run (or with `--upgrade`): pulls each upstream floating
   tag (linux-amd64, latest, alpine, 3-management) and captures the
   resolved digest via `docker image inspect`. The compose file only
   ever references images by `@sha256:…` so the toolkit's "no
   `:latest` outside canary" rule still holds. Subsequent `up`
   invocations reuse the digests already in
   `<data-dir>/.firecrawl-state.json` — no re-resolution. If the state
   file is missing but the compose blocks survive (post-VM-migration),
   the pins are reconstructed from the compose digests instead of
   re-resolved.
2. Populates `<data-dir>/.env` with `FIRECRAWL_API_KEY` (a generated
   `fc-self-hosted-...` placeholder — firecrawl-py insists on a
   non-empty key even when the server has auth disabled),
   `FIRECRAWL_API_URL=http://firecrawl-api:3002`, `BULL_AUTH_KEY`,
   `POSTGRES_PASSWORD`.
3. Generates the 5-service stack (`firecrawl-api`,
   `firecrawl-playwright`, `firecrawl-redis`, `firecrawl-rabbitmq`,
   `firecrawl-postgres`) and writes it into the project compose file
   via the atomic flock-protected path.
4. Persists the digest pins to `<data-dir>/.firecrawl-state.json`
   (with a `degraded` marker) *before* starting anything, so a failed
   start can't make the retry re-resolve floating tags — that would be
   an unintended upgrade.
5. `docker compose up -d` the five services (compose `depends_on`
   healthchecks gate the api on rabbitmq + postgres being ready),
   then probes `firecrawl-api` until it answers (bounded wait — the
   api itself carries no healthcheck and `up -d` wouldn't wait on one
   anyway).
6. Only once the api is observably serving: clears the `degraded`
   marker, lists the wired agents, and names any agent whose container
   predates the settings (see below).

If the stack never comes up healthy, `up` exits 2 with the digests
still pinned; re-running `agx firecrawl up` retries with the same
pins.

How agents get the settings: every agent's compose service block
interpolates `FIRECRAWL_API_KEY` and `FIRECRAWL_API_URL` (OpenClaw:
`FIRECRAWL_BASE_URL`) from the project `.env`, and Hermes' web tools
read them from the container environment. Compose fills the values in
when a container is created, so an agent created **after**
`firecrawl up` needs no extra step, while one created **before** it
gets the values on its next recreate — `up` lists those agents; run
`agx reseat <name>` for each. The settings are deliberately not in
`terminal.env_passthrough`: Hermes refuses `FIRECRAWL_*` there (it keeps
credentials away from the LLM's shell and code tools), so older agx
versions' entries there did nothing and are removed by `up`, `down` and
`destroy`.

`agx firecrawl down` stops the containers but leaves the agents
configured (a search then fails until the next `up`) and records the
stop, so doctor's `firecrawl_running` check stays quiet.

Storage: `<data-dir>/firecrawl/postgres/` is the only durable volume
(captured by duplicity / `agx export`). Redis and RabbitMQ are
ephemeral — losing in-flight scrape jobs on restart is acceptable
for a single-user setup.

Resource caps in the generated compose: api 2 CPU / 3 GB, playwright
2 CPU / 2 GB (with `BLOCK_MEDIA=true`, `MAX_CONCURRENT_PAGES=2`),
others 512 MB each. Idle target ~1.5–2 GB total.

Networking: only `firecrawl-api` is reachable, and only over the
docker network as `http://firecrawl-api:3002`. No host port is
published; debug via `agx firecrawl logs` or `agx vm shell`.

## The Firecrawl SDK in each agent

Hermes talks to Firecrawl through its Python SDK, which the Hermes image doesn't include. agx turns off Hermes'
on-demand installs, so it installs the SDK itself into every Hermes agent wired to the stack: at `agx create`,
`agx reseat` and `agx firecrawl up` (`hermes pm install --extra firecrawl`, then a restart). It adds a dependency
environment of several hundred MB to the agent's data dir. `agx doctor` warns (`<name>.firecrawl_sdk`) when a wired agent
lacks it.

## No anonymous web search

Without a web backend of its own, Hermes sends an agent's searches and page fetches to anonymous public
services (exa, parallel, Firecrawl's cloud, keenable), and with a backend it retries a failed call there
once, so a Firecrawl hiccup would hand that query to a third party. agx turns both off: `agx create` and
`agx reseat` set `web.keyless_fallback: false` in the agent's default profile and every named profile
that doesn't set it. An agent without Firecrawl then has no web search instead of sending queries
elsewhere.

A profile created later starts with Hermes' default. `agx doctor` names it (`<name>.web_keyless`) with
the command to turn it off:

```bash
agx exec coder -- hermes -p work config set web.keyless_fallback false
```

A value you set yourself, `true` included, is left alone.

## Firecrawl observability — `agx firecrawl status`

Snapshot of the running stack: per-container state + cpu% + memory
use, API health probe (via netcat from a sibling container), redis
rate-limit counters when present, image digests, list of agents
wired in. No side effects, safe to poll.

Rate-limit counters only exist when Firecrawl runs with DB auth
enabled. Self-host defaults to `USE_DB_AUTHENTICATION=false`, which
makes the auth middleware short-circuit before any rate-limiter call
fires — so the in-source caps (scrape=100/min etc) aren't enforced
either. Verified empirically: 30 parallel scrapes returned 30 × 200,
zero 429s. **Real saturation manifests as container resource
pressure**, not as 429s. Watch CPU% and memory in the `containers`
section — playwright OOM is the practical ceiling.

The `queues` section gives both **current depth** (RabbitMQ — modern
NUQ scrape/crawl path) and **lifetime totals** (Bull / redis — legacy
queues for precrawl, billing, llms-txt, deepresearch). RabbitMQ's
`pending` + `in-flight` + `consumers` tell you whether work is
backlogged or actively flowing; Bull's `completed` + `failed` track
lifetime job counts since the redis instance came up (Bull doesn't
auto-trim, so these accumulate). NUQ-internal `prefetch` queues are
filtered out of the human view since they're transient framing
buffers — included in the `--json` payload for debugging.
