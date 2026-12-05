"""Rendering of Honcho's config.toml and the resolved-config probe.

The fixture ``honcho_probe_v3.8.0.txt`` is the probe's real output from the
v3.8.0 image loading ``render_config_toml(HonchoConfig())`` — so these tests
pin the agreement between what agx renders and what Honcho resolves.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from agx_cli import honcho_render as r
from agx_cli.config import HonchoConfig

FIXTURE = Path(__file__).parent / "fixtures" / "honcho_probe_v3.8.0.txt"


def _probe() -> dict:
    data = r.parse_probe(FIXTURE.read_text(encoding="utf-8"))
    assert data is not None
    return data


def test_render_is_valid_toml_and_deterministic() -> None:
    h = HonchoConfig()
    a, b = r.render_config_toml(h), r.render_config_toml(h)
    assert a == b
    doc = tomllib.loads(a)
    assert doc["auth"]["USE_AUTH"] is True
    assert doc["embedding"]["VECTOR_DIMENSIONS"] == 1024
    assert doc["embedding"]["model_config"]["dimensions_mode"] == "never"
    assert doc["webhook"]["MAX_WORKSPACE_LIMIT"] == 0
    assert doc["organizer"]["MODEL_ENABLED"] is False
    assert doc["experimental"]["AUTO_WORKSPACES_ENABLED"] is False


def test_render_contains_no_secret_fields() -> None:
    text = r.render_config_toml(HonchoConfig())
    for forbidden in ("JWT_SECRET", "OPENAI_API_KEY", "CONNECTION_URI", "api_key ="):
        assert forbidden not in text


def test_every_role_is_explicit_with_base_url() -> None:
    doc = tomllib.loads(r.render_config_toml(HonchoConfig()))
    mcs = [
        doc["deriver"]["model_config"],
        doc["summary"]["model_config"],
        doc["dream"]["deduction_model_config"],
        doc["dream"]["induction_model_config"],
        doc["embedding"]["model_config"],
        *(doc["dialectic"]["levels"][lv]["model_config"] for lv in r.DIALECTIC_LEVELS),
    ]
    for mc in mcs:
        assert mc["transport"] == "openai"
        assert mc["overrides"]["base_url"].startswith("https://")


def test_summary_cap_stays_above_honchos_long_summary() -> None:
    # Honcho v3.8 refuses to boot when the summary model's cap is below
    # MAX_TOKENS_LONG (6000); the deriver cap must not leak into summary.
    h = HonchoConfig()
    h.limits.deriver_max_output = 2000
    doc = tomllib.loads(r.render_config_toml(h))
    assert doc["deriver"]["model_config"]["max_output_tokens"] == 2000
    assert doc["summary"]["model_config"]["max_output_tokens"] >= 6000


def test_glm_presets_and_minimal_level() -> None:
    doc = tomllib.loads(r.render_config_toml(HonchoConfig()))
    assert doc["deriver"]["model_config"]["thinking_effort"] == "minimal"
    levels = doc["dialectic"]["levels"]
    # minimal has 250 output tokens -> lowest thinking, free tool choice
    assert levels["minimal"]["model_config"]["thinking_effort"] == "minimal"
    assert levels["minimal"]["TOOL_CHOICE"] == "auto"
    assert levels["low"]["model_config"]["thinking_effort"] == "medium"
    assert levels["low"]["TOOL_CHOICE"] == "required"
    assert levels["low"]["MAX_OUTPUT_TOKENS"] == 3000


@pytest.mark.parametrize(
    ("model", "role", "want"),
    [
        ("z-ai/glm-5.3-flash", "deriver", "minimal"),
        ("z-ai/glm-5.3", "dream", "medium"),
        ("deepseek/deepseek-v4.1-flash", "deriver", "none"),
        ("deepseek/deepseek-v4.1-flash", "summary", "none"),
        ("deepseek/deepseek-v4.1-flash", "dialectic", "medium"),
        ("anthropic/claude-haiku-5.5", "deriver", None),
    ],
)
def test_thinking_presets(model: str, role: str, want: str | None) -> None:
    assert r.thinking_for(model, role) == want


def test_models_without_preset_are_reported() -> None:
    h = HonchoConfig()
    assert r.models_without_preset(h) == []
    h.models.dream = "anthropic/claude-haiku-5.5"
    assert r.models_without_preset(h) == ["anthropic/claude-haiku-5.5"]


def test_separate_embedding_key_and_endpoint() -> None:
    h = HonchoConfig()
    h.embedding.separate_key = True
    h.embedding.base_url = "http://192.168.1.50:11434/v1/"
    doc = tomllib.loads(r.render_config_toml(h))
    ov = doc["embedding"]["model_config"]["overrides"]
    assert ov["api_key_env"] == r.EMBEDDING_KEY_ENV
    assert ov["base_url"] == "http://192.168.1.50:11434/v1"


def test_real_v380_probe_matches_default_config() -> None:
    assert r.compare_probe(HonchoConfig(), _probe()) == []


def test_probe_detects_model_drift() -> None:
    h = HonchoConfig()
    h.models.dialectic = "deepseek/deepseek-v4.1-flash"
    problems = r.compare_probe(h, _probe())
    assert any(p.startswith("dialectic.low.model:") for p in problems)


def test_probe_detects_security_drift() -> None:
    resolved = _probe()
    resolved["_security"]["use_auth"] = False
    resolved["_security"]["anthropic_key_set"] = True
    problems = r.compare_probe(HonchoConfig(), resolved)
    assert "security.use_auth: False (want True)" in problems
    assert "security.anthropic_key_set: True (want False)" in problems


def test_probe_detects_inline_key_and_missing_role() -> None:
    resolved = _probe()
    resolved["deriver"]["has_inline_key"] = True
    del resolved["summary"]
    problems = r.compare_probe(HonchoConfig(), resolved)
    assert any("inline API key" in p for p in problems)
    assert "summary: missing from the resolved config" in problems


def test_parse_probe_rejects_garbage() -> None:
    assert r.parse_probe("no marker here") is None
    assert r.parse_probe("AGX_PROBE:{not json") is None
    assert r.parse_probe("noise\nAGX_PROBE:[1,2]") is None


def test_probe_tolerates_features_an_older_honcho_lacks() -> None:
    resolved = _probe()
    resolved["_security"]["auto_workspaces"] = None  # v3.7.0 has no EXPERIMENTAL settings
    resolved["_security"]["organizer_model"] = None
    assert r.compare_probe(HonchoConfig(), resolved) == []
    resolved["_security"]["organizer_model"] = True
    assert r.compare_probe(HonchoConfig(), resolved) == [
        "security.organizer_model: True (want False)"
    ]
