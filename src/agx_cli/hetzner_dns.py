"""Minimal Hetzner Console DNS client for ``agx web`` (the Cloud API at
api.hetzner.cloud; the old dns.hetzner.com API is gone): find the zone of a
domain and keep ONE record set (``*.<domain> A <ip>``) that agx owns.

Ownership is a label on the record set (``agx-web: agx-<deployment id>``),
set in the create request itself, so a create whose response was lost is
recognised on the next run. Record sets without agx's label are never changed
or deleted. API tokens belong to a Hetzner Console project: put the zone in a
project of its own and the token reaches nothing else.

Record set names are relative to the zone (``@`` = the apex). Mutations
return an action, polled until it leaves ``running``.
"""

from __future__ import annotations

import time
import urllib.parse
from typing import Any, Final

from agx_cli.dnsapi import Transport, json_transport
from agx_cli.errors import RuntimeFailure, UserError

API: Final = "https://api.hetzner.cloud/v1"
LABEL: Final = "agx-web"
TTL: Final = 300
ACTION_TIMEOUT_S: Final = 120


class NotFound(Exception):
    pass


def label_value(marker: str) -> str:
    """Label values allow ``[A-Za-z0-9._-]``: ``agx:<id>`` → ``agx-<id>``."""
    return marker.replace(":", "-")


def relative(fqdn: str, zone: str) -> str:
    fqdn, zone = fqdn.rstrip(".").lower(), zone.rstrip(".").lower()
    if fqdn == zone:
        return "@"
    if not fqdn.endswith("." + zone):
        raise UserError(f"{fqdn} isn't inside the Hetzner zone {zone}")
    return fqdn[: -len(zone) - 1]


class Hetzner:
    def __init__(
        self,
        token: str,
        transport: Transport | None = None,
        sleep: Any = time.sleep,
    ) -> None:
        if not token:
            raise UserError("no Hetzner API token; run `agx web set-token --file <path>`")
        self._token = token
        self._transport = transport or json_transport("Hetzner")
        self._sleep = sleep

    def _call(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        url = API + path + ("?" + urllib.parse.urlencode(params) if params else "")
        status, payload = self._transport(method, url, self._token, body)
        if status < 400:
            return payload
        raw = payload.get("error")
        err: dict[str, Any] = raw if isinstance(raw, dict) else {}
        what = str(err.get("message") or f"HTTP {status}")
        if status in (401, 403):
            raise UserError(
                f"Hetzner refused the token ({what}); it needs read & write in the Hetzner "
                "Console project that holds the zone"
            )
        if status == 404:
            raise NotFound(what)
        raise RuntimeFailure(f"Hetzner API {method} {path} failed: {what}")

    def wait(self, action: dict[str, Any] | None) -> None:
        """Poll an action until it's no longer running; raise on ``error``."""
        deadline = time.monotonic() + ACTION_TIMEOUT_S
        while action and action.get("status") == "running":
            if time.monotonic() > deadline:
                raise RuntimeFailure(f"Hetzner action {action.get('command')} didn't finish")
            self._sleep(1)
            action = self._call("GET", f"/actions/{action['id']}").get("action")
        if action and action.get("status") == "error":
            err = action.get("error") or {}
            raise RuntimeFailure(
                f"Hetzner action {action.get('command')} failed: {err.get('message') or err}"
            )

    def zone(self, domain: str) -> str:
        """Name of the zone that contains ``domain`` (longest match). The API
        takes a zone's name wherever it takes its id."""
        labels = domain.rstrip(".").lower().split(".")
        for i in range(len(labels) - 1):
            candidate = ".".join(labels[i:])
            try:
                data = self._call("GET", f"/zones/{urllib.parse.quote(candidate, safe='')}")
            except NotFound:
                continue
            return str((data.get("zone") or {}).get("name") or candidate)
        raise UserError(
            f"no Hetzner zone for {domain!r} is visible to this token (tokens only see the zones "
            "of their own project)"
        )

    def rrsets(self, zone: str, name: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        page: int | None = 1
        while page:
            data = self._call(
                "GET",
                f"/zones/{urllib.parse.quote(zone, safe='')}/rrsets",
                params={"name": name, "page": str(page), "per_page": "100"},
            )
            out += [r for r in data.get("rrsets") or [] if r.get("name") == name]
            page = ((data.get("meta") or {}).get("pagination") or {}).get("next_page")
        return out

    def _rrset_path(self, zone: str, name: str, rtype: str) -> str:
        q = urllib.parse.quote
        return f"/zones/{q(zone, safe='')}/rrsets/{q(name, safe='')}/{rtype}"

    def create_a(self, zone: str, name: str, ip: str, label: str) -> dict[str, Any]:
        data = self._call(
            "POST",
            f"/zones/{urllib.parse.quote(zone, safe='')}/rrsets",
            body={
                "name": name,
                "type": "A",
                "ttl": TTL,
                "labels": {LABEL: label},
                "records": [{"value": ip, "comment": "agx web"}],
            },
        )
        self.wait(data.get("action"))
        rrset: dict[str, Any] = data.get("rrset") or {}
        return rrset

    def set_a(self, zone: str, name: str, ip: str) -> None:
        data = self._call(
            "POST",
            self._rrset_path(zone, name, "A") + "/actions/set_records",
            body={"records": [{"value": ip, "comment": "agx web"}]},
        )
        self.wait(data.get("action"))

    def delete(self, zone: str, name: str, rtype: str) -> None:
        data = self._call("DELETE", self._rrset_path(zone, name, rtype))
        self.wait(data.get("action"))


class HetznerDns:
    """:class:`agx_cli.dnsapi.Dns` for Hetzner Console DNS."""

    name = "Hetzner"
    lego_code = "hetzner"

    def __init__(self, token: str, client: Hetzner | None = None) -> None:
        self._token = token
        self._api = client or Hetzner(token)

    def lego_env(self) -> dict[str, str]:
        # lego checks the TXT record at the zone's authoritative servers
        return {"HETZNER_API_TOKEN": self._token, "HETZNER_PROPAGATION_TIMEOUT": "300"}

    def zone_id(self, domain: str) -> str:
        return self._api.zone(domain)

    def ensure_record(self, zone: str, *, name: str, content: str, marker: str) -> dict[str, Any]:
        rel = relative(name, zone)
        label = label_value(marker)
        existing = self._api.rrsets(zone, rel)
        ours = [r for r in existing if (r.get("labels") or {}).get(LABEL) == label]
        foreign = [r for r in existing if r not in ours]
        if foreign:
            kinds = ", ".join(sorted({str(r.get("type")) for r in foreign}))
            raise UserError(
                f"Hetzner already has record(s) for {name} ({kinds}) that agx didn't create; "
                "remove them or pick another web.domain"
            )
        for rr in ours:
            if rr.get("type") != "A":
                self._api.delete(zone, rel, str(rr.get("type")))
        a = next((r for r in ours if r.get("type") == "A"), None)
        if a is None:
            rrset = self._api.create_a(zone, rel, content, label)
            return {"id": f"{rel}/A", **rrset}
        if [r.get("value") for r in a.get("records") or []] != [content]:
            self._api.set_a(zone, rel, content)
        return {"id": f"{rel}/A", **a}

    def delete_record(self, zone: str, *, name: str, marker: str) -> int:
        rel = relative(name, zone)
        label = label_value(marker)
        ours = [
            r for r in self._api.rrsets(zone, rel) if (r.get("labels") or {}).get(LABEL) == label
        ]
        for rr in ours:
            self._api.delete(zone, rel, str(rr.get("type")))
        return len(ours)

    def shadowing_records(self, zone: str, *, host: str) -> list[dict[str, Any]]:
        return self._api.rrsets(zone, relative(host, zone))
