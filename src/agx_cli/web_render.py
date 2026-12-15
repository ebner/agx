"""Pure renderers for ``agx web`` (no I/O): the proxy's Caddyfile, the
network addresses derived from ``[web].subnet``, the lego command line, and
the name rules for exposed agents.

Kept free of side effects so they are golden-tested; ``web_cmd`` does the
writing, validating and reloading.
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Mapping
from typing import Final

from agx_cli.compose import WEB_PROXY_PORT
from agx_cli.errors import UserError

CERT_FILE: Final = "/certs/wildcard.crt"
KEY_FILE: Final = "/certs/wildcard.key"

# A DNS label: what an agent name must be to become ``<agent>.<domain>``.
# agx's own agent-name rule allows ``_`` and a trailing ``-``; neither is a
# valid hostname label.
_DNS_LABEL = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")


def check_agent_label(name: str) -> str:
    if not _DNS_LABEL.fullmatch(name):
        raise UserError(
            f"agent name {name!r} can't be a hostname label (letters, digits and inner "
            "hyphens only, at most 63 characters); rename the agent to expose it"
        )
    return name


def hostname(agent: str, domain: str) -> str:
    return f"{check_agent_label(agent)}.{domain}"


def proxy_ip(subnet: str) -> str:
    """The proxy's fixed address: the subnet's second host (``.2`` in a /24;
    ``.1`` is Docker's gateway slot)."""
    net = ipaddress.ip_network(subnet)
    return str(net.network_address + 2)


def ip_range(subnet: str) -> str:
    """Docker's dynamic allocation range: the subnet's upper half, so the
    proxy's fixed address can never be handed to another container."""
    net = ipaddress.ip_network(subnet)
    upper = list(net.subnets(prefixlen_diff=1))[1]
    return str(upper)


def render_caddyfile(routes: Mapping[str, str]) -> str:
    """``routes``: hostname → upstream (``hermes-coder:9119``).

    Exact hostnames only; ``strict_sni_host`` refuses a Host that doesn't
    match the TLS name; the catch-all aborts every other name (the wildcard
    certificate would otherwise complete the handshake for any
    ``<x>.<domain>``). Caddy's own ``trusted_proxies`` stays unset, so a
    client's X-Forwarded-* headers are ignored and Caddy sets them itself.
    ``stream_close_delay`` keeps open WebSockets (the Webapp's chat) through
    a reload that adds or removes another agent; removing an agent also
    recreates its container, which ends its own streams."""
    port = WEB_PROXY_PORT
    lines = [
        "# MANAGED BY agx (`agx web`). DO NOT EDIT: rewritten on every expose/unexpose/up.",
        "{",
        "\tadmin localhost:2019",
        "\tauto_https off",
        "\tstorage file_system /data",
        "\tservers {",
        "\t\tstrict_sni_host on",
        "\t}",
        "}",
    ]
    for host in sorted(routes):
        upstream = routes[host]
        lines += [
            "",
            f"https://{host}:{port} {{",
            f"\ttls {CERT_FILE} {KEY_FILE}",
            "\theader -Server",
            f"\treverse_proxy {upstream} {{",
            "\t\tstream_close_delay 8h",
            "\t}",
            "}",
        ]
    lines += [
        "",
        f"https://:{port} {{",
        f"\ttls {CERT_FILE} {KEY_FILE}",
        "\tabort",
        "}",
        "",
    ]
    return "\n".join(lines)


def lego_argv(
    *,
    image: str,
    vm_lego_dir: str,
    vm_env_dir: str,
    domain: str,
    server: str,
    renew_days: int,
    email: str,
    random_sleep: bool,
    force: bool = False,
    dns: str = "cloudflare",
) -> list[str]:
    """``docker run`` argv for one lego v5 ``run`` (obtains, or renews when
    due). ``dns`` is lego's DNS provider code. The DNS token comes from a dotenv file in ``vm_env_dir``
    (written right before, removed right after); nothing else is mounted."""
    argv = [
        "docker",
        "run",
        "--rm",
        "--label",
        "agx.web=lego",
        "-v",
        f"{vm_lego_dir}:/data",
        "-v",
        f"{vm_env_dir}:/run-env:ro",
        image,
        "run",
        "--path",
        "/data",
        "--env-file",
        "/run-env/lego.env",
        "--accept-tos",
        "--dns",
        dns,
        # propagation is checked at the zone's authoritative servers only: a
        # caching resolver (the VM's, the router's) answers an early check
        # with "no such record" and keeps that for the zone's negative TTL
        # (Cloudflare: 30 min), failing every later check of the run
        "--dns.propagation.disable-rns",
        "--domains",
        f"*.{domain}",
        "--key-type",
        "EC384",
        "--server",
        server,
        "--renew-days",
        str(renew_days),
        "--log.format",
        "text",
    ]
    if email:
        argv += ["--email", email]
    if not random_sleep:
        argv.append("--no-random-sleep")
    if force:
        argv.append("--renew-force")
    return argv


def lego_cert_name(domain: str) -> str:
    """lego's file stem for ``*.<domain>`` (``_.<domain>``)."""
    return f"_.{domain}"
