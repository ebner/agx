---
title: "HTTPS for agent web UIs"
description: "Serve each agent's web UI at https://<agent>.agents.example.com on your tailnet, with a Let's Encrypt wildcard certificate via Cloudflare or Hetzner DNS."
sidebar:
  order: 5
---

`agx web` puts each exposed agent's browser UI at `https://<agent>.<your domain>` on port 443, reachable from
your tailnet only, with one wildcard certificate from Let's Encrypt. Plain `http://<ip>:9119` works too, but browsers
treat it as insecure: Hermes' Webapp can't show browser notifications or be installed as an app there, and phones
complain. With HTTPS those work, and you get a stable name.

What you need:

- the libvirt backend with the data dir on the host (other setups are refused for now);
- the VM on your tailnet (`agx tailscale up`);
- a zone at **Cloudflare** or **Hetzner** DNS for the agents' names, and an API token for it;
- Hermes v0.23.4 or newer (the gateway Webapp), or OpenClaw 2026.10 or newer.

## Set it up

Pick a parent name for the agents, e.g. `agents.example.com`. Agents become `coder.agents.example.com` and so on.
agx keeps one record there (`*.agents.example.com`) and answers the certificate's DNS check with the same token, so
the token needs to edit the zone that holds that name. Choose the provider by how far you want that token to reach.

**Cloudflare** (the zone is your whole domain). Cloudflare tokens are scoped to a zone, and a subdomain can only be a
zone of its own on Enterprise plans, so this token can edit every record of `example.com`, mail included.

1. Create an API token with **Zone → Zone → Read** and **Zone → DNS → Edit**, limited to the zone (`example.com`).
   Save it in a file only you can read.
2. Tell agx:

   ```bash
   agx web set-domain agents.example.com
   agx web set-token --file ~/cloudflare-token     # checked against Cloudflare, stored 0600 under <data-dir>/.web/
   agx web up
   ```

**Hetzner** (the domain's DNS at Hetzner). Hetzner Console tokens belong to a *project*, so a zone alone in its own
project gives a token that reaches nothing else. Hetzner only accepts whole domains as zones (`example.com`, not
`agents.example.com`). Support for it is new and has been tested against a model of its API, not yet against the live
service.

1. In the [Hetzner Console](https://console.hetzner.com/), create a project (e.g. "agx DNS") and in it the DNS zone of
   the domain. Point the domain's name servers at Hetzner's (at your registrar).
2. In the project: **Security → API tokens → Generate**, with **Read & Write**. Save it in a file only you can read.
3. Tell agx:

   ```bash
   agx web set-domain agents.example.com --dns-provider hetzner
   agx web set-token --file ~/hetzner-token        # checked against the zone, stored 0600 under <data-dir>/.web/
   agx web up
   ```

**Keep the domain's records yourself** (the narrowest token). Neither provider can scope a token to a subdomain of a
domain you use for other things (Cloudflare offers subdomain zones only on Enterprise plans, Hetzner not at all). Instead, keep the agents' two records yourself
and let agx's token reach only a second, spare domain, where the certificate check is answered. At your main domain's
DNS, create once:

```text
*.agents.example.com             A      <the VM's tailnet IPv4>         (DNS only, not proxied)
_acme-challenge.agents.example.com  CNAME  _acme-challenge.spare-example.net
```

Nothing needs creating in the spare domain: lego follows the CNAME and writes its temporary TXT record there. The
token (Cloudflare or Hetzner, as above) only needs the spare domain's zone:

```bash
agx web set-domain agents.example.com --acme-alias _acme-challenge.spare-example.net
agx web set-token --file ~/spare-domain-token   # checked against the spare domain's zone
agx web up                                      # checks both records, and names them if they're missing
```

agx then never writes your main domain's DNS. The VM's tailnet address changes after `agx vm rebuild` or a new
Tailscale login; `agx doctor` (`web_dns`) then tells you the new address for the A record.

`agx web up` does, in order (re-running it resumes where it stopped):

- pins the official `caddy` and `goacme/lego` images by digest;
- creates the DNS record `*.agents.example.com A <the VM's tailnet IPv4>` (DNS-only), or with `--acme-alias` checks your two records;
- asks Let's Encrypt for the wildcard certificate (lego, DNS-01 through the provider);
- starts the proxy (`agx-web-proxy`, published on the VM's loopback only);
- makes the VM's tailnet port 443 forward to it (`tailscale serve --tcp=443`, TLS passed through);
- installs a daily renewal entry in your crontab.

`agx web up` refuses while `docker-compose.override.yml` has settings for `agx-web-proxy` or the `agx-web` networks that
agx didn't write: they could change the proxy's image or publish its port beyond the VM's loopback.

## Expose an agent

**Hermes.** The Webapp needs a sign-in provider first (the same variables as in [The web UI](/agx/how-to/web-ui/)):

```bash
agx secret set coder HERMES_DASHBOARD_BASIC_AUTH_USERNAME admin
agx secret set coder HERMES_DASHBOARD_BASIC_AUTH_PASSWORD '<a strong password>'
agx secret set coder HERMES_DASHBOARD_BASIC_AUTH_SECRET "$(openssl rand -base64 32)"
agx web expose coder           # → https://coder.agents.example.com
```

`expose` sets the Webapp up itself (`webapp.enabled`, `host 0.0.0.0`, port 9119, `webapp.public_url`, and
`dashboard.trusted_proxies` = the proxy's address, so Hermes marks its cookies `Secure`), joins the agent to the proxy's
network, recreates it, and **only then** checks from inside the agent that its UI refuses anonymous requests. The route
goes live after that check, and is withdrawn again if the check through the proxy fails.

`expose` refuses while the UI port is also published elsewhere, e.g. a `9119:9119` line for the agent in
`docker-compose.override.yml`: that path would bypass HTTPS. Remove the line, `agx restart coder`, and expose again.

**OpenClaw.** agx doesn't write OpenClaw's configuration. `agx web expose personal` checks it and, until it qualifies,
prints the commands to run (through `agx exec personal -- <command>`), typically:

```bash
openclaw config set gateway.auth.mode token
openclaw config set gateway.trustedProxies '["172.31.250.2"]' --strict-json
openclaw config set gateway.controlUi.allowedOrigins '["https://personal.agents.example.com"]' --strict-json
```

plus a gateway token (`agx secret set personal OPENCLAW_GATEWAY_TOKEN "$(openssl rand -base64 32)"`). Through the
proxy, OpenClaw treats every browser as remote: it needs the token, then a one-time device approval.

`agx web unexpose <agent>` withdraws the route first, then the network, then restores the agent's settings agx changed
(settings you changed since stay as they are).

## Pair the Hermes mobile app

```bash
agx web mobile coder            # asks first: installs hermes-mobile-app-connector, pinned to the image's catalog
agx restart coder
```

Then sign in at `https://coder.agents.example.com` on a device in your tailnet and pair the app from its settings.
agx turns off Hermes' automatic plugin installs, so this connector is never installed unless you ask.

## What becomes public

- **Certificate Transparency logs** list every issued certificate. With one wildcard, they show
  `*.agents.example.com`, not your agents' names.
- **Public DNS** answers `*.agents.example.com` with the VM's tailnet address (a 100.x address that only works inside
  your tailnet).
- **The DNS token** can edit every record in its zone: that is the whole domain (mail, website), unless you keep the
  agents' records yourself with `--acme-alias` (above), where it is only the spare domain. It lives in `<data-dir>/.web/secrets.json` (0600) and is handed only
  to the short-lived lego container, never to the proxy or an agent. agx marks the one record it owns (a comment at
  Cloudflare, a label at Hetzner) and never changes or deletes a record without that mark.

## Renewal

A crontab entry runs `agx web renew --cron` daily. lego renews 30 days before expiry (`web.renew_days`); a new
certificate is swapped in and the proxy reloaded. `agx doctor` warns (`web_cert`) when the certificate has fewer than
14 days left, a renewal failed, or the cron entry is gone. It is a warning, so `agx doctor-cron` lists it in its mails
but doesn't send one for it alone. Renew by hand with
`agx web renew` (add `--force` to renew now).

## How it fits together

```
your device ── https://coder.agents.example.com ── DNS → the VM's tailnet IP
  └─ :443 on the tailnet ── tailscale serve (TLS passed through) ── agx-web-proxy (Caddy, VM loopback)
       └─ network agx-web (internal; the proxy has a fixed address) ── hermes-coder:9119
```

- The proxy serves exactly the exposed names and aborts every other name under the wildcard.
- It ignores `X-Forwarded-*` headers from clients and sets its own.
- Agents trust only the proxy's address, so a forged header from anywhere else gets no `Secure` cookies.
- The proxy runs read-only, without Linux capabilities, and only on the internal network plus a small one for its
  loopback port.
- Joining `agx-web` doesn't change an agent's internet route: the network is internal.

Limits worth knowing:

- Anyone in your tailnet who can reach the VM's port 443 reaches every exposed agent's **sign-in page**: Tailscale
  ACLs can't tell the names apart inside TLS. Restrict who can reach the VM in your tailnet policy.
- Sign-in protects an agent that behaves. An agent that was taken over controls its own web UI.
- Logs and rate limits see the proxy as the client (rootless Docker doesn't keep the client address).
- Some home routers drop DNS answers that point at private or 100.x addresses ("DNS rebinding protection"): the name
  then doesn't resolve. Allow the domain in the router, or point your tailnet at a resolver that answers it.

## Day-2

```bash
agx web status                  # domain, certificate, exposed agents
agx web logs                    # the proxy's log
agx web down                    # stop the proxy and the :443 forward (agents stay configured)
agx web up                      # back up; also after `agx tailscale up` gave the VM a new address
agx web up --upgrade            # newer caddy/lego images
agx web destroy [--purge]       # unexpose all, remove proxy, DNS record, :443 forward, cron entry
```

`--purge` also deletes the token, the ACME account and the certificates. It keeps the small record of which agents were
exposed when each VM snapshot was taken, which is what refuses restoring a snapshot that would bring an exposure back.

How other agx commands deal with it:

- `agx rename` refuses while an agent is exposed.
- `agx remove` unexposes the agent first.
- `agx rollback` keeps today's proxy in the restored compose.
- A VM snapshot restore is refused when it would bring back an exposure you've withdrawn since.
- After `agx vm rebuild` the VM has a new tailnet identity: run `agx tailscale up`, then `agx web up`.
- `agx tailscale down` is refused while the proxy is up.

`agx doctor` rows: `web_proxy`, `web_cert`, `web_dns`, `web_serve` and `<agent>.web_url` (all warnings only).
