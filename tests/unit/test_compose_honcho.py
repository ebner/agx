"""Honcho compose blocks: pins, safe binds, network ownership, override checks."""

from __future__ import annotations

import pytest

from agx_cli import compose
from agx_cli.errors import UserError

APP = "ghcr.io/plastic-labs/honcho@sha256:" + "4" * 64
DB = "pgvector/pgvector@sha256:" + "e" * 64


def _frags() -> dict:
    return compose.honcho_service_fragments(
        images={"app": APP, "db": DB},
        cluster_dir="c1",
        config_file="config-a.toml",
        api_env_file="api-a.env",
        db_env_file="db-a.env",
        pids_limit=4096,
    )


def test_pins_must_match_role_repo_and_be_digests() -> None:
    assert compose.validate_honcho_pin("app", APP) == APP
    assert compose.validate_honcho_pin("db", DB) == DB
    for role, ref in [
        ("app", DB),
        ("db", APP),
        ("app", "ghcr.io/plastic-labs/honcho:v3.8.0"),
        ("app", "evil.example/plastic-labs/honcho@sha256:" + "4" * 64),
        ("db", "pgvector/pgvector@sha256:abc"),
        ("other", APP),
    ]:
        with pytest.raises(UserError):
            compose.validate_honcho_pin(role, ref)


def test_fragments_safety_properties() -> None:
    f = _frags()
    assert set(f) == set(compose.HONCHO_SERVICES)
    db_vol = f["honcho-db"]["volumes"][0]
    assert db_vol["bind"] == {"create_host_path": False}
    assert db_vol["source"] == "./honcho/postgres/c1"
    assert f["honcho-db"]["networks"] == [compose.HONCHO_NETWORK]
    for svc in ("honcho-api", "honcho-deriver"):
        assert f[svc]["networks"] == ["default", compose.HONCHO_NETWORK]
        assert f[svc]["environment"]["PYTHON_DOTENV_DISABLED"] == "1"
        assert f[svc]["volumes"][0]["read_only"] is True
        assert f[svc]["volumes"][0]["bind"] == {"create_host_path": False}
    for block in f.values():
        assert "ports" not in block
        assert "network_mode" not in block
    # serve-only api: no migration entrypoint
    assert "entrypoint.sh" not in " ".join(f["honcho-api"]["entrypoint"])
    assert f["honcho-api"]["env_file"] == ["./honcho/api-a.env"]
    assert f["honcho-db"]["env_file"] == ["./honcho/db-a.env"]


def test_set_and_remove_blocks_round_trip() -> None:
    doc = compose.load_compose(compose.Path("/nonexistent"))
    doc["services"]["coder"] = {"image": "nousresearch/hermes-agent:v0.23.4"}
    compose.set_honcho_blocks(doc, _frags())
    assert doc["networks"][compose.HONCHO_NETWORK] == {"internal": True}
    compose.remove_honcho_blocks(doc)
    assert set(doc["services"]) == {"coder"}
    assert "networks" not in doc


def test_set_blocks_preserves_user_networks_and_refuses_foreign_same_name() -> None:
    doc = compose.load_compose(compose.Path("/nonexistent"))
    doc["networks"] = {"mine": {"driver": "bridge"}}
    compose.set_honcho_blocks(doc, _frags())
    assert set(doc["networks"]) == {"mine", compose.HONCHO_NETWORK}
    compose.remove_honcho_blocks(doc)
    assert set(doc["networks"]) == {"mine"}
    doc["networks"][compose.HONCHO_NETWORK] = {"driver": "bridge"}
    with pytest.raises(UserError):
        compose.set_honcho_blocks(doc, _frags())


def test_remove_keeps_network_still_referenced() -> None:
    doc = compose.load_compose(compose.Path("/nonexistent"))
    compose.set_honcho_blocks(doc, _frags())
    doc["services"]["coder"] = {"image": "x", "networks": [compose.HONCHO_NETWORK]}
    compose.remove_honcho_blocks(doc)
    assert compose.HONCHO_NETWORK in doc["networks"]


def test_override_conflicts() -> None:
    assert compose.honcho_override_conflicts({"services": {"coder": {"volumes": ["./x:/x"]}}}) == []
    found = compose.honcho_override_conflicts(
        {
            "services": {
                "honcho-db": {"ports": ["5432:5432"]},
                "coder": {"networks": [compose.HONCHO_NETWORK], "depends_on": ["honcho-api"]},
            },
            "networks": {compose.HONCHO_NETWORK: {}},
        }
    )
    assert "services.honcho-db" in found
    assert f"services.coder: joins network {compose.HONCHO_NETWORK}" in found
    assert "services.coder: references honcho-api" in found
    assert f"networks.{compose.HONCHO_NETWORK}" in found
    assert compose.honcho_override_conflicts(None) == []


def test_override_conflicts_match_names_exactly() -> None:
    """A value that merely contains a Honcho name is not a reference."""
    assert (
        compose.honcho_override_conflicts(
            {
                "services": {
                    "coder": {
                        "environment": {"NOTE": "talks to honcho-api later"},
                        "depends_on": {"honcho-api-proxy": {"condition": "service_started"}},
                        "networks": ["agx-honcho-internal-2"],
                    }
                }
            }
        )
        == []
    )
    found = compose.honcho_override_conflicts(
        {
            "services": {
                "a": {"network_mode": "service:honcho-db"},
                "b": {"volumes_from": ["honcho-deriver:ro"]},
                "c": {"links": ["honcho-api:memory"]},
                "d": {"depends_on": {"honcho-db": {"condition": "service_healthy"}}},
            }
        }
    )
    assert found == [
        "services.a: references honcho-db",
        "services.b: references honcho-deriver",
        "services.c: references honcho-api",
        "services.d: references honcho-db",
    ]
