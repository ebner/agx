---
title: "The web UI"
description: "Turn on Hermes' gateway Webapp with sign-in, and move from the older dashboard slot to it."
sidebar:
  order: 4
---

Hermes' browser UI runs inside the agent's container. Since Hermes v0.23.4 the gateway serves it itself, as the **Webapp** (`webapp.*` in `config.yaml`); before that it was a second process, the image's `dashboard` slot (`HERMES_DASHBOARD=1` in the container's environment). agx publishes neither by default. You publish the port in `docker-compose.override.yml`, and any listener outside loopback needs sign-in: Hermes refuses to serve one without a sign-in provider, and `agx doctor` checks the live listeners (`<name>.web_access`: `fail` when one answers without sign-in, `warn` when one is configured but not answering, or when the dashboard slot and a Webapp claim the same port).

**Turning on the Webapp** (Hermes v0.23.4+). Inside the container it must bind `0.0.0.0`, or Docker's port publishing cannot reach it; the published port decides who can:

```bash
# 1. Publish the port in <data-dir>/docker-compose.override.yml:
#      services:
#        hermes-coder:
#          ports:
#            - "127.0.0.1:9119:9119"   # VM only; for Tailscale bind the VM's Tailscale IP instead,
#                                      # e.g. "100.101.102.103:9119:9119" (see Remote access via Tailscale)
# 2. Point the gateway's Webapp at it:
agx exec coder -- hermes config set webapp.enabled true
agx exec coder -- hermes config set webapp.host 0.0.0.0
agx exec coder -- hermes config set webapp.port 9119
# 3. Sign-in (the same variables the dashboard uses). Each `secret set` recreates the container,
#    which also applies the override's port and restarts the gateway with the new config:
agx secret set coder HERMES_DASHBOARD_BASIC_AUTH_USERNAME admin
agx secret set coder HERMES_DASHBOARD_BASIC_AUTH_PASSWORD '<a strong password>'
agx secret set coder HERMES_DASHBOARD_BASIC_AUTH_SECRET "$(openssl rand -base64 32)"
# 4. Check:
agx exec coder -- hermes webapp --status
agx doctor coder                         # coder.web_access ok: sign-in required (basic)
```

If the sign-in variables were already set, apply an override change with `agx upgrade coder --tag <its current tag> --recreate --no-snapshot`; `agx restart` does not pick up port changes.

**Moving from the dashboard slot to the Webapp.** Hermes' own `hermes gateway migrate --backends --apply` cannot do this in a container (it exits 6 and prints manual steps). With agx the steps are:

```bash
agx exec coder -- hermes gateway migrate --backends --dry-run   # shows the s6 dashboard and its address
agx exec coder -- hermes config set webapp.enabled true
agx exec coder -- hermes config set webapp.host 0.0.0.0          # the dashboard slot's HERMES_DASHBOARD_HOST, default 0.0.0.0
agx exec coder -- hermes config set webapp.port 9119             # its HERMES_DASHBOARD_PORT, default 9119
agx secret unset coder HERMES_DASHBOARD                          # recreates the container without the slot
agx exec coder -- hermes webapp --status                         # "Serving at …" (retry after 5 s if the gateway is still starting)
agx exec coder -- hermes gateway migrate --backends --dry-run   # "No running or enabled … backend found"
```

The published port and the `HERMES_DASHBOARD_BASIC_AUTH_*` secrets stay as they are: the Webapp signs in with the same providers, and agx's per-agent secrets reach the whole container, so nothing needs copying into `/opt/data/.env`. A dashboard reached through a proxy at its own `https://` address needs that address in `webapp.public_url` (Hermes' Docker docs list where to find it). Browsers sign in once more after the move. To go back: `agx exec coder -- hermes config set webapp.enabled false`, then `agx secret set coder HERMES_DASHBOARD 1`. Upstream's `--restore` only undoes moves its own `--apply` made.

To reach it from other devices, see [Remote access with Tailscale](/agx/setups/remote-tailscale/). For an
`https://` address on port 443 (browser notifications, install as an app, the mobile app), use
[HTTPS for agent web UIs](/agx/how-to/https/) instead of publishing the port: `agx web expose` refuses while the port
is also published outside the VM's loopback.
