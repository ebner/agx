"""Minimal Cloudflare DNS API client for ``agx web``: find the zone of a
domain, and keep ONE record (``*.<domain> A <ip>``) that agx owns.

Ownership is a marker in the record's comment (``agx:<deployment id>``),
decided and persisted BEFORE the create request, so a create whose response
was lost is recognised on the next run instead of duplicated or orphaned.
Records without agx's marker are never changed or deleted.

The token is sent as a bearer header only; error messages never include it
(Cloudflare's own error text is passed through, it doesn't echo tokens).
"""

from __future__ import annotations

import urllib.parse
from typing import Any, Final

from agx_cli.dnsapi import Transport, json_transport
from agx_cli.errors import RuntimeFailure, UserError

API: Final = "https://api.cloudflare.com/client/v4"

_urllib_transport: Final[Transport] = json_transport("Cloudflare")


class Cloudflare:
    def __init__(self, token: str, transport: Transport | None = None) -> None:
        if not token:
            raise UserError("no Cloudflare API token; run `agx web set-token --file <path>`")
        self._token = token
        self._transport = transport or _urllib_transport

    def _call(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        body: dict[str, Any] | None = None,
    ) -> Any:
        url = API + path + ("?" + urllib.parse.urlencode(params) if params else "")
        status, payload = self._transport(method, url, self._token, body)
        if status >= 400 or not payload.get("success", False):
            errors = payload.get("errors") or []
            what = (
                "; ".join(str(e.get("message", e)) for e in errors if isinstance(e, dict))
                or f"HTTP {status}"
            )
            if status in (401, 403):
                raise UserError(
                    f"Cloudflare refused the token ({what}); it needs Zone:Read and DNS:Edit "
                    "on the zone of web.domain"
                )
            raise RuntimeFailure(f"Cloudflare API {method} {path} failed: {what}")
        return payload.get("result")

    def zone_id(self, domain: str) -> str:
        """The zone that contains ``domain`` (longest matching zone name)."""
        labels = domain.split(".")
        for i in range(len(labels) - 1):
            candidate = ".".join(labels[i:])
            result = self._call("GET", "/zones", params={"name": candidate})
            if result:
                return str(result[0]["id"])
        raise UserError(f"no Cloudflare zone for {domain!r} is visible to this token")

    def records(self, zone: str, name: str, rtype: str | None = None) -> list[dict[str, Any]]:
        params = {"name": name, "per_page": "100"}
        if rtype:
            params["type"] = rtype
        result = self._call("GET", f"/zones/{zone}/dns_records", params=params)
        return list(result or [])

    def create(self, zone: str, *, name: str, content: str, comment: str) -> dict[str, Any]:
        result: dict[str, Any] = self._call(
            "POST",
            f"/zones/{zone}/dns_records",
            body={
                "type": "A",
                "name": name,
                "content": content,
                "ttl": 300,
                "proxied": False,
                "comment": comment,
            },
        )
        return result

    def update(
        self, zone: str, record_id: str, *, name: str, content: str, comment: str
    ) -> dict[str, Any]:
        result: dict[str, Any] = self._call(
            "PUT",
            f"/zones/{zone}/dns_records/{record_id}",
            body={
                "type": "A",
                "name": name,
                "content": content,
                "ttl": 300,
                "proxied": False,
                "comment": comment,
            },
        )
        return result

    def delete(self, zone: str, record_id: str) -> None:
        self._call("DELETE", f"/zones/{zone}/dns_records/{record_id}")


def ensure_record(
    cf: Cloudflare, zone: str, *, name: str, content: str, marker: str
) -> dict[str, Any]:
    """Make ``name A content`` exist as agx's record (comment == ``marker``).

    Adopts a record carrying the marker (a create whose response got lost);
    refuses any other record of that name (the user's, or another
    deployment's), whatever its type, since it would conflict."""
    existing = cf.records(zone, name)
    ours = [r for r in existing if r.get("comment") == marker]
    foreign = [r for r in existing if r.get("comment") != marker]
    if foreign:
        kinds = ", ".join(sorted({str(r.get("type")) for r in foreign}))
        raise UserError(
            f"Cloudflare already has {len(foreign)} record(s) for {name} ({kinds}) that agx "
            "didn't create; remove them or pick another web.domain"
        )
    if len(ours) > 1:
        for extra in ours[1:]:
            cf.delete(zone, str(extra["id"]))
    if ours:
        rec = ours[0]
        if rec.get("type") == "A" and rec.get("content") == content and not rec.get("proxied"):
            return rec
        return cf.update(zone, str(rec["id"]), name=name, content=content, comment=marker)
    return cf.create(zone, name=name, content=content, comment=marker)


def delete_record(cf: Cloudflare, zone: str, *, name: str, marker: str) -> int:
    """Delete agx's record(s) for ``name``; returns how many."""
    ours = [r for r in cf.records(zone, name) if r.get("comment") == marker]
    for rec in ours:
        cf.delete(zone, str(rec["id"]))
    return len(ours)


def shadowing_records(cf: Cloudflare, zone: str, *, host: str) -> list[dict[str, Any]]:
    """Records for an exact agent hostname: they take precedence over the
    wildcard, so ``host`` would no longer reach the VM."""
    return cf.records(zone, host)


class CloudflareDns:
    """:class:`agx_cli.dnsapi.Dns` for Cloudflare."""

    name = "Cloudflare"
    lego_code = "cloudflare"

    def __init__(self, token: str, client: Cloudflare | None = None) -> None:
        self._token = token
        self._api = client or Cloudflare(token)

    def lego_env(self) -> dict[str, str]:
        # one token with Zone:Read + DNS:Edit serves both of lego's variables
        return {"CF_DNS_API_TOKEN": self._token, "CF_ZONE_API_TOKEN": self._token}

    def zone_id(self, domain: str) -> str:
        return self._api.zone_id(domain)

    def ensure_record(self, zone: str, *, name: str, content: str, marker: str) -> dict[str, Any]:
        return ensure_record(self._api, zone, name=name, content=content, marker=marker)

    def delete_record(self, zone: str, *, name: str, marker: str) -> int:
        return delete_record(self._api, zone, name=name, marker=marker)

    def shadowing_records(self, zone: str, *, host: str) -> list[dict[str, Any]]:
        return shadowing_records(self._api, zone, host=host)
