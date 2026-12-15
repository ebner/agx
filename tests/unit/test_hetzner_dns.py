"""hetzner_dns: the one agx-owned record set, against a fake of the Hetzner
Console DNS API (zones of the token's project only, rrsets, async actions)."""

from __future__ import annotations

import json
import urllib.parse
from typing import Any

import pytest

from agx_cli import dnsapi
from agx_cli.errors import RuntimeFailure, UserError
from agx_cli.hetzner_dns import API, LABEL, Hetzner, HetznerDns, label_value, relative

TOKEN = "hz-test-token-0123456789"
ZONE = "agents.example.com"
NAME = "*.agents.example.com"
MARK = "agx:abc123def456"


class FakeHetzner:
    """Zones visible to the token, their rrsets, and actions that report
    ``running`` once before ``success``."""

    def __init__(self, zones: tuple[str, ...] = (ZONE,)) -> None:
        self.zones = {z: {"id": 100 + i, "name": z} for i, z in enumerate(zones)}
        self.rrsets: dict[str, list[dict[str, Any]]] = {z: [] for z in zones}
        self.calls: list[tuple[str, str]] = []
        self.actions: dict[int, int] = {}  # id -> polls left while running
        self.token_ok = True

    def _action(self, command: str) -> dict[str, Any]:
        aid = len(self.actions) + 1
        self.actions[aid] = 1
        return {"id": aid, "command": command, "status": "running"}

    def __call__(
        self, method: str, url: str, token: str, body: dict[str, Any] | None
    ) -> tuple[int, dict[str, Any]]:
        assert url.startswith(API)
        parsed = urllib.parse.urlparse(url[len(API) :])
        path = [urllib.parse.unquote(p) for p in parsed.path.strip("/").split("/")]
        query = dict(urllib.parse.parse_qsl(parsed.query))
        self.calls.append((method, "/".join(path)))
        if not self.token_ok or token != TOKEN:
            return 401, {"error": {"code": "unauthorized", "message": "unable to authenticate"}}
        if path[0] == "actions":
            aid = int(path[1])
            left = self.actions[aid]
            self.actions[aid] = left - 1
            status = "running" if left > 0 else "success"
            return 200, {"action": {"id": aid, "command": "x", "status": status}}
        zone = path[1]
        if zone not in self.zones:
            return 404, {"error": {"code": "not_found", "message": "zone not found"}}
        if len(path) == 2:
            return 200, {"zone": self.zones[zone]}
        sets = self.rrsets[zone]
        if len(path) == 3 and method == "GET":
            hits = [r for r in sets if r["name"] == query.get("name")]
            return 200, {"rrsets": hits, "meta": {"pagination": {"next_page": None}}}
        if len(path) == 3 and method == "POST":
            assert body is not None
            rr = {**body, "id": f"{body['name']}/{body['type']}", "zone": self.zones[zone]["id"]}
            sets.append(rr)
            return 201, {"rrset": rr, "action": self._action("create_rrset")}
        name, rtype = path[3], path[4]
        rr = next((r for r in sets if r["name"] == name and r["type"] == rtype), None)
        if rr is None:
            return 404, {"error": {"code": "not_found", "message": "rrset not found"}}
        if method == "DELETE":
            sets.remove(rr)
            return 201, {"action": self._action("delete_rrset")}
        if path[5:] == ["actions", "set_records"]:
            assert body is not None
            rr["records"] = body["records"]
            return 201, {"action": self._action("set_rrset_records")}
        raise AssertionError(f"unexpected {method} {url}")


def _dns(fake: FakeHetzner) -> HetznerDns:
    return HetznerDns(TOKEN, Hetzner(TOKEN, transport=fake, sleep=lambda _s: None))


def test_names_are_relative_to_the_zone() -> None:
    assert relative(NAME, ZONE) == "*"
    assert relative(ZONE, ZONE) == "@"
    assert relative("*.agents.example.com", "example.com") == "*.agents"
    with pytest.raises(UserError, match="isn't inside"):
        relative("x.other.org", ZONE)
    assert label_value(MARK) == "agx-abc123def456"


def test_zone_is_found_by_longest_match_and_only_in_the_tokens_project() -> None:
    fake = FakeHetzner()
    assert _dns(fake).zone_id(ZONE) == ZONE
    assert _dns(fake).zone_id("deep." + ZONE) == ZONE
    with pytest.raises(UserError, match="own project"):
        _dns(FakeHetzner(zones=("other.example.org",))).zone_id(ZONE)


def test_create_then_update_then_delete() -> None:
    fake = FakeHetzner()
    dns = _dns(fake)
    dns.ensure_record(ZONE, name=NAME, content="100.64.0.5", marker=MARK)
    [rr] = fake.rrsets[ZONE]
    assert (rr["name"], rr["type"], rr["labels"]) == ("*", "A", {LABEL: "agx-abc123def456"})
    assert rr["records"] == [{"value": "100.64.0.5", "comment": "agx web"}]
    assert all(left <= 0 for left in fake.actions.values())  # every action was waited for

    calls_before = len(fake.calls)
    dns.ensure_record(ZONE, name=NAME, content="100.64.0.5", marker=MARK)  # unchanged: read only
    assert all(m == "GET" for m, _ in fake.calls[calls_before:])

    dns.ensure_record(ZONE, name=NAME, content="100.64.0.9", marker=MARK)
    assert fake.rrsets[ZONE][0]["records"][0]["value"] == "100.64.0.9"

    assert dns.delete_record(ZONE, name=NAME, marker=MARK) == 1
    assert fake.rrsets[ZONE] == []


def test_a_record_set_agx_didnt_create_is_refused_and_kept() -> None:
    fake = FakeHetzner()
    fake.rrsets[ZONE].append(
        {"name": "*", "type": "CNAME", "labels": {}, "records": [{"value": "x.example.net."}]}
    )
    with pytest.raises(UserError, match="didn't create"):
        _dns(fake).ensure_record(ZONE, name=NAME, content="100.64.0.5", marker=MARK)
    assert _dns(fake).delete_record(ZONE, name=NAME, marker=MARK) == 0
    assert len(fake.rrsets[ZONE]) == 1


def test_another_deployments_record_set_is_not_ours() -> None:
    fake = FakeHetzner()
    _dns(fake).ensure_record(ZONE, name=NAME, content="100.64.0.5", marker="agx:otherdeploy1")
    with pytest.raises(UserError, match="didn't create"):
        _dns(fake).ensure_record(ZONE, name=NAME, content="100.64.0.5", marker=MARK)


def test_shadowing_records_for_an_exact_host() -> None:
    fake = FakeHetzner()
    assert _dns(fake).shadowing_records(ZONE, host="coder." + ZONE) == []
    fake.rrsets[ZONE].append({"name": "coder", "type": "A", "labels": {}, "records": []})
    assert len(_dns(fake).shadowing_records(ZONE, host="coder." + ZONE)) == 1


def test_a_refused_token_is_a_user_error_without_the_token() -> None:
    fake = FakeHetzner()
    fake.token_ok = False
    with pytest.raises(UserError, match="read & write") as e:
        _dns(fake).zone_id(ZONE)
    assert TOKEN not in str(e.value)


def test_a_failed_action_is_reported() -> None:
    fake = FakeHetzner()

    def failing(method: str, url: str, token: str, body: dict[str, Any] | None) -> Any:
        if "/actions/" in url:
            return 200, {
                "action": {
                    "id": 1,
                    "command": "create_rrset",
                    "status": "error",
                    "error": {"message": "invalid record"},
                }
            }
        return fake(method, url, token, body)

    dns = HetznerDns(TOKEN, Hetzner(TOKEN, transport=failing, sleep=lambda _s: None))
    with pytest.raises(RuntimeFailure, match="invalid record"):
        dns.ensure_record(ZONE, name=NAME, content="100.64.0.5", marker=MARK)


def test_pagination_follows_next_page() -> None:
    pages = {
        "1": {"rrsets": [{"name": "*", "type": "A"}], "meta": {"pagination": {"next_page": 2}}},
        "2": {
            "rrsets": [{"name": "*", "type": "AAAA"}],
            "meta": {"pagination": {"next_page": None}},
        },
    }

    def transport(method: str, url: str, token: str, body: Any) -> tuple[int, dict[str, Any]]:
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(url).query))
        return 200, json.loads(json.dumps(pages[q["page"]]))

    assert [r["type"] for r in Hetzner(TOKEN, transport=transport).rrsets(ZONE, "*")] == [
        "A",
        "AAAA",
    ]


def test_lego_gets_the_hetzner_token_and_code() -> None:
    dns = dnsapi.provider("hetzner", TOKEN)
    assert dns.lego_code == "hetzner"
    assert dns.lego_env()["HETZNER_API_TOKEN"] == TOKEN
    cf = dnsapi.provider("cloudflare", TOKEN)
    assert cf.lego_code == "cloudflare"
    assert cf.lego_env() == {"CF_DNS_API_TOKEN": TOKEN, "CF_ZONE_API_TOKEN": TOKEN}
    with pytest.raises(UserError, match="unknown DNS provider"):
        dnsapi.provider("route53", TOKEN)
