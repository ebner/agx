"""cloudflare: zone lookup and the one DNS record agx owns (marker in the comment)."""

from __future__ import annotations

from typing import Any

import pytest

from agx_cli import cloudflare
from agx_cli.errors import RuntimeFailure, UserError

MARK = "agx:abc123"
TOKEN = "cf-test-0123456789abcdef"
NAME = "*.agents.example.com"


class FakeCF:
    """In-memory Cloudflare: zones + records, records the calls."""

    def __init__(self, zones: dict[str, str] | None = None, status: int = 200) -> None:
        self.zones = {"example.com": "z1"} if zones is None else zones
        self.records: list[dict[str, Any]] = []
        self.calls: list[tuple[str, str]] = []
        self.status = status
        self._next = 1

    def __call__(
        self, method: str, url: str, token: str, body: dict[str, Any] | None
    ) -> tuple[int, dict[str, Any]]:
        assert token == TOKEN
        path = url.removeprefix(cloudflare.API)
        self.calls.append((method, path.split("?")[0]))
        if self.status != 200:
            return self.status, {"success": False, "errors": [{"message": "Authentication error"}]}
        from urllib.parse import parse_qs, urlsplit

        q = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
        if path.startswith("/zones?"):
            zid = self.zones.get(q["name"])
            return 200, {"success": True, "result": [{"id": zid}] if zid else []}
        if method == "GET":
            found = [r for r in self.records if r["name"] == q["name"]]
            if "type" in q:
                found = [r for r in found if r["type"] == q["type"]]
            return 200, {"success": True, "result": found}
        if method == "POST":
            assert body is not None
            rec = {"id": f"r{self._next}", **body}
            self._next += 1
            self.records.append(rec)
            return 200, {"success": True, "result": rec}
        rid = path.rsplit("/", 1)[1]
        if method == "PUT":
            assert body is not None
            for r in self.records:
                if r["id"] == rid:
                    r.update(body)
                    return 200, {"success": True, "result": r}
        if method == "DELETE":
            self.records = [r for r in self.records if r["id"] != rid]
            return 200, {"success": True, "result": {"id": rid}}
        raise AssertionError((method, url))


def _cf(fake: FakeCF) -> cloudflare.Cloudflare:
    return cloudflare.Cloudflare(TOKEN, transport=fake)


def test_zone_is_the_longest_matching_parent() -> None:
    fake = FakeCF({"example.com": "z1", "agents.example.com": "z2"})
    assert _cf(fake).zone_id("agents.example.com") == "z2"
    assert _cf(FakeCF({"example.com": "z1"})).zone_id("agents.example.com") == "z1"
    with pytest.raises(UserError, match="no Cloudflare zone"):
        _cf(FakeCF({})).zone_id("agents.example.com")


def test_ensure_creates_then_is_idempotent_then_updates_the_ip() -> None:
    fake = FakeCF()
    cf = _cf(fake)
    rec = cloudflare.ensure_record(cf, "z1", name=NAME, content="100.64.0.5", marker=MARK)
    assert rec["comment"] == MARK and rec["proxied"] is False and rec["type"] == "A"
    cloudflare.ensure_record(cf, "z1", name=NAME, content="100.64.0.5", marker=MARK)
    assert [c[0] for c in fake.calls].count("POST") == 1
    cloudflare.ensure_record(cf, "z1", name=NAME, content="100.64.0.9", marker=MARK)
    assert fake.records == [{**rec, "content": "100.64.0.9"}]


def test_a_lost_create_is_adopted_by_its_marker() -> None:
    fake = FakeCF()
    fake.records.append(
        {
            "id": "r9",
            "type": "A",
            "name": NAME,
            "content": "100.64.0.5",
            "proxied": False,
            "comment": MARK,
        }
    )
    rec = cloudflare.ensure_record(_cf(fake), "z1", name=NAME, content="100.64.0.5", marker=MARK)
    assert rec["id"] == "r9"
    assert not any(m == "POST" for m, _ in fake.calls)


def test_a_foreign_record_is_never_touched() -> None:
    fake = FakeCF()
    fake.records.append(
        {"id": "u1", "type": "CNAME", "name": NAME, "content": "x.example.net", "comment": "mine"}
    )
    with pytest.raises(UserError, match="didn't create"):
        cloudflare.ensure_record(_cf(fake), "z1", name=NAME, content="100.64.0.5", marker=MARK)
    assert [m for m, _ in fake.calls] == ["GET"]


def test_delete_removes_only_marked_records() -> None:
    fake = FakeCF()
    fake.records += [
        {"id": "a", "type": "A", "name": NAME, "content": "1.1.1.1", "comment": MARK},
        {"id": "b", "type": "A", "name": NAME, "content": "2.2.2.2", "comment": "someone else"},
    ]
    assert cloudflare.delete_record(_cf(fake), "z1", name=NAME, marker=MARK) == 1
    assert [r["id"] for r in fake.records] == ["b"]


def test_refused_token_names_the_scope_and_not_the_token() -> None:
    with pytest.raises(UserError, match="Zone:Read and DNS:Edit") as e:
        _cf(FakeCF(status=403)).zone_id("agents.example.com")
    assert TOKEN not in str(e.value)


def test_unreachable_api_is_a_runtime_failure() -> None:
    def boom(*_a: Any) -> tuple[int, dict[str, Any]]:
        raise RuntimeFailure("Cloudflare API unreachable: timed out")

    with pytest.raises(RuntimeFailure, match="unreachable"):
        cloudflare.Cloudflare(TOKEN, transport=boom).zone_id("agents.example.com")


def test_no_token_is_a_user_error() -> None:
    with pytest.raises(UserError, match="set-token"):
        cloudflare.Cloudflare("")
