"""DNS providers for ``agx web``: one interface over the APIs agx can keep
its single record in (``*.<domain> A <tailnet ip>``), plus what lego needs to
answer the ACME DNS-01 challenge with the same token.

Providers: ``cloudflare`` (token scoped to a whole zone) and ``hetzner``
(Hetzner Console DNS; tokens are scoped to a project, so a zone alone in its
own project gives a token that reaches nothing else; Hetzner accepts whole
domains only, no subdomain zones).

Tokens are sent as bearer headers only; error messages never include them.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any, Final, Protocol

from agx_cli.errors import RuntimeFailure, UserError

PROVIDERS: Final = ("cloudflare", "hetzner")

# (method, url, token, json body or None) -> (status, parsed json)
Transport = Callable[[str, str, str, dict[str, Any] | None], tuple[int, dict[str, Any]]]


def json_transport(service: str) -> Transport:
    """A urllib JSON transport; network errors name ``service``."""

    def transport(
        method: str, url: str, token: str, body: dict[str, Any] | None
    ) -> tuple[int, dict[str, Any]]:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            url,
            data=data,
            method=method,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "User-Agent": "agx",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.status, json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.loads(e.read() or b"{}")
            except ValueError:
                return e.code, {}
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise RuntimeFailure(f"{service} API unreachable: {getattr(e, 'reason', e)}") from e

    return transport


class Dns(Protocol):
    """What ``agx web`` needs from a DNS provider. Names are fully qualified;
    ``marker`` is agx's ownership tag for the deployment (``agx:<id>``)."""

    name: str  # for messages, e.g. "Cloudflare"
    lego_code: str  # lego's --dns value

    def lego_env(self) -> dict[str, str]: ...

    def zone_id(self, domain: str) -> str: ...

    def ensure_record(
        self, zone: str, *, name: str, content: str, marker: str
    ) -> dict[str, Any]: ...

    def delete_record(self, zone: str, *, name: str, marker: str) -> int: ...

    def shadowing_records(self, zone: str, *, host: str) -> list[dict[str, Any]]: ...


def token_hint(provider: str, name: str = "") -> str:
    """What the token must be allowed to do, for help and error texts.
    ``name``: the name whose zone it needs (default: "the zone")."""
    zone = f"the zone of {name}" if name else "the zone"
    if provider == "hetzner":
        return f"a Hetzner Console API token (read & write) of the project that holds {zone}"
    return f"a Cloudflare API token with Zone:Read + DNS:Edit on {zone}"


def provider(name: str, token: str) -> Dns:
    if name == "cloudflare":
        from agx_cli.cloudflare import CloudflareDns

        return CloudflareDns(token)
    if name == "hetzner":
        from agx_cli.hetzner_dns import HetznerDns

        return HetznerDns(token)
    raise UserError(f"unknown DNS provider {name!r}; choose one of {', '.join(PROVIDERS)}")
