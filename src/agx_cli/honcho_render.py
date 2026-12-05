"""Render Honcho's ``config.toml`` from ``[honcho]`` — pure, no I/O.

agx owns Honcho's configuration: every role (deriver, summary, five
dialectic levels, two dream specialists, embeddings) is written out
explicitly with transport, model, base URL, thinking and output cap, so
nothing silently falls back to Honcho's built-in defaults (which point at
OpenAI). Secrets are NOT in this file: the LLM key, the JWT signing secret
and the database URL reach the containers through their env file.

The per-model thinking presets come from the 2026-12 model bench
(``bench/honcho``): thinking models must have their deriver thinking set
explicitly, or the reasoning uses up the output budget and the deriver gets
an empty structured answer. GLM 5.3 can't switch reasoning off (``none`` is
refused by the provider), so it runs the deriver at ``minimal``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Final

import tomlkit

from agx_cli.config import HonchoConfig

# Env var names inside the api/deriver env file (secretfile writes them).
LLM_KEY_ENV: Final = "LLM_OPENAI_API_KEY"
EMBEDDING_KEY_ENV: Final = "AGX_HONCHO_EMBEDDING_KEY"

DIALECTIC_LEVELS: Final = ("minimal", "low", "medium", "high", "max")
# Honcho's own default for the long summary (MAX_TOKENS_LONG); the summary
# model's output cap must stay above it or Honcho refuses to start.
_SUMMARY_MAX_OUTPUT: Final = 8000
_MINIMAL_LEVEL_MAX_OUTPUT: Final = 250

ROLES: Final = ("deriver", "summary", "dialectic", "dream")


@dataclass(frozen=True)
class ThinkingPreset:
    deriver: str | None
    dialectic: str | None
    dream: str | None


# Prefix match on the model id. Measured on OpenRouter (findings log
# 2026-12-03): GLM 5.3 rejects ``none``; DeepSeek V4.1 Flash accepts it.
_PRESETS: Final = (
    ("z-ai/glm-5.3", ThinkingPreset(deriver="minimal", dialectic="medium", dream="medium")),
    ("deepseek/deepseek-v4", ThinkingPreset(deriver="none", dialectic="medium", dream="medium")),
)


def thinking_for(model: str, role: str) -> str | None:
    """Thinking effort for ``model`` in ``role`` (deriver also covers summary),
    or None when the model has no preset (agx then sets no thinking key)."""
    for prefix, preset in _PRESETS:
        if model.startswith(prefix):
            return str(getattr(preset, "deriver" if role == "summary" else role))
    return None


def models_without_preset(h: HonchoConfig) -> list[str]:
    """Configured models agx has no thinking preset for (warned about at ``up``)."""
    models = {h.models.deriver, h.models.dialectic, h.models.dream}
    return sorted(m for m in models if not any(m.startswith(p) for p, _ in _PRESETS))


def embedding_base_url(h: HonchoConfig) -> str:
    return (h.embedding.base_url or h.llm_base_url).rstrip("/")


def _model_config(model: str, base_url: str, thinking: str | None, max_output: int | None) -> Any:
    t = tomlkit.table()
    t["transport"] = "openai"
    t["model"] = model
    if thinking:
        t["thinking_effort"] = thinking
    if max_output is not None:
        t["max_output_tokens"] = max_output
    overrides = tomlkit.table()
    overrides["base_url"] = base_url
    t["overrides"] = overrides
    return t


def intended(h: HonchoConfig) -> dict[str, dict[str, Any]]:
    """What every role must resolve to inside the container — the reference
    for the resolved-config probe (``honcho_cmd``). Keys are probe paths."""
    base = h.llm_base_url.rstrip("/")
    out: dict[str, dict[str, Any]] = {
        "deriver": {
            "model": h.models.deriver,
            "base_url": base,
            "thinking_effort": thinking_for(h.models.deriver, "deriver"),
            "max_output_tokens": h.limits.deriver_max_output,
        },
        "summary": {
            "model": h.models.deriver,
            "base_url": base,
            "thinking_effort": thinking_for(h.models.deriver, "summary"),
            "max_output_tokens": _SUMMARY_MAX_OUTPUT,
        },
        "dream.deduction": {
            "model": h.models.dream,
            "base_url": base,
            "thinking_effort": thinking_for(h.models.dream, "dream"),
            "max_output_tokens": h.limits.dream_max_output,
        },
        "dream.induction": {
            "model": h.models.dream,
            "base_url": base,
            "thinking_effort": thinking_for(h.models.dream, "dream"),
            "max_output_tokens": h.limits.dream_max_output,
        },
        "embedding": {
            "model": h.embedding.model,
            "base_url": embedding_base_url(h),
            "dims": h.embedding.dims,
        },
    }
    for lv in DIALECTIC_LEVELS:
        out[f"dialectic.{lv}"] = {
            "model": h.models.dialectic,
            "base_url": base,
            "thinking_effort": thinking_for(
                h.models.dialectic, "deriver" if lv == "minimal" else "dialectic"
            ),
            "level_max_output": (
                _MINIMAL_LEVEL_MAX_OUTPUT if lv == "minimal" else h.limits.dialectic_max_output
            ),
            "tool_choice": "auto" if lv == "minimal" else "required",
        }
    return out


def render_config_toml(h: HonchoConfig) -> str:
    """Honcho v3.8 ``config.toml`` for ``h``. Deterministic (stable bytes for
    the same input), so its hash identifies a configuration generation."""
    doc = tomlkit.document()
    doc.add(tomlkit.comment("Rendered by agx from [honcho] in ~/.config/agx/config.toml."))
    doc.add(
        tomlkit.comment("Do not edit: `agx honcho up` rewrites it. Secrets live in the env file.")
    )

    base = h.llm_base_url.rstrip("/")

    auth = tomlkit.table()
    auth["USE_AUTH"] = True  # the signing secret comes from AUTH_JWT_SECRET (env file)
    doc["auth"] = auth

    llm = tomlkit.table()
    llm["OPENAI_BASE_URL"] = base
    doc["llm"] = llm

    emb = tomlkit.table()
    emb["VECTOR_DIMENSIONS"] = h.embedding.dims
    emb_mc = tomlkit.table()
    emb_mc["transport"] = "openai"
    emb_mc["model"] = h.embedding.model
    emb_mc["dimensions_mode"] = "never"
    emb_ov = tomlkit.table()
    emb_ov["base_url"] = embedding_base_url(h)
    if h.embedding.separate_key:
        emb_ov["api_key_env"] = EMBEDDING_KEY_ENV
    emb_mc["overrides"] = emb_ov
    emb["model_config"] = emb_mc
    doc["embedding"] = emb

    deriver = tomlkit.table()
    deriver["ENABLED"] = True
    deriver["model_config"] = _model_config(
        h.models.deriver,
        base,
        thinking_for(h.models.deriver, "deriver"),
        h.limits.deriver_max_output,
    )
    doc["deriver"] = deriver

    summary = tomlkit.table()
    summary["ENABLED"] = True
    summary["model_config"] = _model_config(
        h.models.deriver, base, thinking_for(h.models.deriver, "summary"), _SUMMARY_MAX_OUTPUT
    )
    doc["summary"] = summary

    dialectic = tomlkit.table()
    levels = tomlkit.table()
    think = thinking_for(h.models.dialectic, "dialectic")
    for lv in DIALECTIC_LEVELS:
        t = tomlkit.table()
        if lv == "minimal":
            t["MAX_OUTPUT_TOKENS"] = _MINIMAL_LEVEL_MAX_OUTPUT
            t["TOOL_CHOICE"] = "auto"
        else:
            t["MAX_OUTPUT_TOKENS"] = h.limits.dialectic_max_output
            t["TOOL_CHOICE"] = "required"
        # minimal has only 250 output tokens: lowest thinking, or the
        # reasoning alone uses them up and the answer comes back empty.
        lv_think = thinking_for(h.models.dialectic, "deriver") if lv == "minimal" else think
        t["model_config"] = _model_config(h.models.dialectic, base, lv_think, None)
        levels[lv] = t
    dialectic["levels"] = levels
    doc["dialectic"] = dialectic

    dream = tomlkit.table()
    dream["ENABLED"] = True
    dthink = thinking_for(h.models.dream, "dream")
    dream["deduction_model_config"] = _model_config(
        h.models.dream, base, dthink, h.limits.dream_max_output
    )
    dream["induction_model_config"] = _model_config(
        h.models.dream, base, dthink, h.limits.dream_max_output
    )
    doc["dream"] = dream

    # Hardening: nothing leaves the box except the configured LLM/embedding calls.
    for section, values in (
        ("sentry", {"ENABLED": False}),
        ("metrics", {"ENABLED": False}),
        ("telemetry", {"ENABLED": False}),
        ("cache", {"ENABLED": False}),
        ("webhook", {"MAX_WORKSPACE_LIMIT": 0}),
        ("experimental", {"AUTO_WORKSPACES_ENABLED": False}),
        ("organizer", {"MODEL_ENABLED": False}),
        ("vector_store", {"TYPE": "pgvector"}),
    ):
        t = tomlkit.table()
        for k, v in values.items():
            t[k] = v
        doc[section] = t

    return tomlkit.dumps(doc)


# Runs inside the api/deriver container (``python - < script``): prints what
# Honcho actually resolved from config.toml + env. Never prints secrets — only
# whether keys are present.
PROBE_SCRIPT: Final = r"""
import json
from src.config import settings as s
def g(obj, *path):
    # settings an older Honcho doesn't have yet read as None (feature absent)
    for p in path:
        obj = getattr(obj, p, None)
        if obj is None:
            return None
    return obj
def mc(m):
    o = m.overrides
    return {"transport": m.transport, "model": m.model, "base_url": (o.base_url or "").rstrip("/"),
            "thinking_effort": getattr(m, "thinking_effort", None),
            "max_output_tokens": getattr(m, "max_output_tokens", None),
            "api_key_env": o.api_key_env, "has_inline_key": bool(o.api_key)}
out = {"deriver": mc(s.DERIVER.MODEL_CONFIG), "summary": mc(s.SUMMARY.MODEL_CONFIG),
       "dream.deduction": mc(s.DREAM.DEDUCTION_MODEL_CONFIG),
       "dream.induction": mc(s.DREAM.INDUCTION_MODEL_CONFIG)}
for lv, ls in s.DIALECTIC.LEVELS.items():
    d = mc(ls.MODEL_CONFIG)
    d["level_max_output"] = ls.MAX_OUTPUT_TOKENS
    d["tool_choice"] = ls.TOOL_CHOICE
    out["dialectic." + lv] = d
e = mc(s.EMBEDDING.MODEL_CONFIG)
e["dims"] = s.EMBEDDING.VECTOR_DIMENSIONS
out["embedding"] = e
out["_security"] = {
    "use_auth": s.AUTH.USE_AUTH, "jwt_set": bool(s.AUTH.JWT_SECRET),
    "webhook_limit": s.WEBHOOK.MAX_WORKSPACE_LIMIT, "telemetry": s.TELEMETRY.ENABLED,
    "metrics": s.METRICS.ENABLED, "sentry": s.SENTRY.ENABLED, "cache": s.CACHE.ENABLED,
    "auto_workspaces": g(s, "EXPERIMENTAL", "AUTO_WORKSPACES_ENABLED"),
    "organizer_model": g(s, "ORGANIZER", "MODEL_ENABLED"), "vector_store": s.VECTOR_STORE.TYPE,
    "openai_key_set": bool(s.LLM.OPENAI_API_KEY), "anthropic_key_set": bool(s.LLM.ANTHROPIC_API_KEY),
}
print("AGX_PROBE:" + json.dumps(out, sort_keys=True))
"""

_EXPECTED_SECURITY: Final = {
    "use_auth": True,
    "jwt_set": True,
    "webhook_limit": 0,
    "telemetry": False,
    "metrics": False,
    "sentry": False,
    "cache": False,
    "auto_workspaces": False,
    "organizer_model": False,
    "vector_store": "pgvector",
    "openai_key_set": True,
    "anthropic_key_set": False,
}


# Introduced in Honcho v3.8.0 (experimental ingest, organizer model).
_ABSENT_IS_OFF: Final = frozenset({"auto_workspaces", "organizer_model"})


def parse_probe(stdout: str) -> dict[str, Any] | None:
    """Extract the probe's JSON line; None if absent or unparseable."""
    import json

    for line in reversed(stdout.splitlines()):
        if line.startswith("AGX_PROBE:"):
            try:
                data = json.loads(line[len("AGX_PROBE:") :])
            except ValueError:
                return None
            return data if isinstance(data, dict) else None
    return None


def compare_probe(h: HonchoConfig, resolved: dict[str, Any]) -> list[str]:
    """Differences between what Honcho resolved and what agx intended.
    Empty list = match. Messages name fields and values, never secrets."""
    problems: list[str] = []
    for path, want in intended(h).items():
        got = resolved.get(path)
        if not isinstance(got, dict):
            problems.append(f"{path}: missing from the resolved config")
            continue
        if got.get("transport") != "openai":
            problems.append(f"{path}.transport: {got.get('transport')!r} (want 'openai')")
        for key, value in want.items():
            if got.get(key) != value:
                problems.append(f"{path}.{key}: {got.get(key)!r} (want {value!r})")
        if got.get("has_inline_key"):
            problems.append(
                f"{path}: an inline API key is configured (keys belong in the env file)"
            )
        want_key_env = (
            EMBEDDING_KEY_ENV if (path == "embedding" and h.embedding.separate_key) else None
        )
        if got.get("api_key_env") != want_key_env:
            problems.append(
                f"{path}.api_key_env: {got.get('api_key_env')!r} (want {want_key_env!r})"
            )
    sec = resolved.get("_security")
    if not isinstance(sec, dict):
        problems.append("_security: missing from the resolved config")
    else:
        for key, value in _EXPECTED_SECURITY.items():
            got = sec.get(key)
            # a feature the running Honcho version doesn't have is as good as off
            if got is None and key in _ABSENT_IS_OFF:
                continue
            if got != value:
                problems.append(f"security.{key}: {got!r} (want {value!r})")
    return problems
