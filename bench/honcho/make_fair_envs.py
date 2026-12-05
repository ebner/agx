"""Fair-comparison grid for the dialectic (decided 2026-12-03, before any tuning run).

Every model gets the SAME two knobs, each at two values, and its provider's best transport:
  think: off | on     (GLM cannot disable reasoning -> minimal | medium; Haiku native budget 4096)
  tool:  auto | req   (Honcho TOOL_CHOICE for the dialectic levels; "required" forces one search first,
                       execute_tool_loop relaxes to auto afterwards)
Transport: Haiku via OpenRouter's Anthropic-native endpoint (prompt caching + native thinking); others
OpenAI-compatible; gemma via host Ollama. Only the dialectic differs between configs (runs restore the same
local snapshot). Writes stack/fair-<model>-<think>-<tool>.env and prints the names.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # runs with python -I
from benchio import write_text

HERE = os.path.dirname(os.path.abspath(__file__))
LEVELS = ("minimal", "low", "medium", "high", "max")
MODELS = {
    "dsflash": {
        "model": "deepseek/deepseek-v4.1-flash",
        "transport": "openai",
        "off": ("effort", "none"),
        "on": ("effort", "medium"),
    },
    "glmflash": {
        "model": "z-ai/glm-5.3-flash",
        "transport": "openai",
        "off": ("effort", "minimal"),
        "on": ("effort", "medium"),
    },
    "haiku": {
        "model": "anthropic/claude-haiku-5.5",
        "transport": "anthropic",
        "off": None,
        "on": ("budget", 4096),
    },
    "gemma": {
        "model": "gemma4:26b",
        "transport": "openai",
        "off": ("effort", "none"),
        "on": ("effort", "medium"),
        "local": True,
    },
}
EMB = [
    "EMBEDDING_VECTOR_DIMENSIONS=1024",
    "EMBEDDING_MODEL_CONFIG__TRANSPORT=openai",
    "EMBEDDING_MODEL_CONFIG__DIMENSIONS_MODE=never",
    "EMBEDDING_MODEL_CONFIG__MODEL=bge-m3",
    "EMBEDDING_MODEL_CONFIG__OVERRIDES__BASE_URL=http://host.docker.internal:11434/v1",
    "EMBEDDING_MODEL_CONFIG__OVERRIDES__API_KEY=ollama-local-dummy",
    "EMBEDDING_MODEL_CONFIG__MAX_BATCH_SIZE=64",
]


def write(key, think, tool):
    m = MODELS[key]
    L = [
        f"# fair grid: dialectic={m['model']} think={think} tool={tool}",
        "DREAM_IDLE_TIMEOUT_MINUTES=1440",
        "DREAM_ENABLED=false",
    ]  # restore+qa only: never let a dream fire during QA
    if m.get("local"):
        L.append("LLM_OPENAI_BASE_URL=http://host.docker.internal:11434/v1")
    else:
        L.append("LLM_OPENAI_BASE_URL=https://openrouter.ai/api/v1")
    if m["transport"] == "anthropic":
        L.append("LLM_ANTHROPIC_BASE_URL=https://openrouter.ai/api")
    # unused roles (no new messages, dreams off) still need a valid config
    for prefix in (
        "DERIVER_MODEL_CONFIG",
        "SUMMARY_MODEL_CONFIG",
        "DREAM_DEDUCTION_MODEL_CONFIG",
        "DREAM_INDUCTION_MODEL_CONFIG",
    ):
        L += [
            f"{prefix}__TRANSPORT=openai",
            f"{prefix}__MODEL={m['model'] if m['transport'] == 'openai' else 'deepseek/deepseek-v4.1-flash'}",
        ]
    setting = m[think]
    for lv in LEVELS:
        p = f"DIALECTIC_LEVELS__{lv}"
        L += [
            f"{p}__MODEL_CONFIG__TRANSPORT={m['transport']}",
            f"{p}__MODEL_CONFIG__MODEL={m['model']}",
        ]
        if setting and setting[0] == "effort":
            L.append(f"{p}__MODEL_CONFIG__THINKING_EFFORT={setting[1]}")
        if (
            setting and setting[0] == "budget" and lv != "minimal"
        ):  # minimal caps output at 250 < budget
            L.append(f"{p}__MODEL_CONFIG__THINKING_BUDGET_TOKENS={setting[1]}")
        if tool == "req" and lv != "minimal":
            L.append(f"{p}__TOOL_CHOICE=required")
            if (
                setting and m["transport"] == "anthropic"
            ):  # Anthropic rejects thinking + forced tool on the same call
                L.append(
                    f"{p}__MODEL_CONFIG__OVERRIDES__PROVIDER_PARAMS__thinking_tool_choice_conflict=override_thinking"
                )
    L += EMB
    name = f"fair-{key}-{think}-{tool}.env"
    write_text(os.path.join(HERE, "stack", name), "\n".join(L) + "\n")
    return name


def write_dream(cand):
    """Step 3: dreams by `cand` (its dev-best thinking), dialectic fixed = GLM Flash on+req (the fair winner)."""
    d = MODELS["glmflash"]
    c = MODELS[cand]
    L = [
        f"# step 3: dreams={c['model']} (thinking on); dialectic fixed=glm-5.3-flash on+req",
        "DREAM_ENABLED=true",
        "DREAM_IDLE_TIMEOUT_MINUTES=1440",
        "LLM_OPENAI_BASE_URL="
        + (
            "http://host.docker.internal:11434/v1"
            if c.get("local")
            else "https://openrouter.ai/api/v1"
        ),
    ]
    if c["transport"] == "anthropic":
        L.append("LLM_ANTHROPIC_BASE_URL=https://openrouter.ai/api")
    # unused (no new messages), but must be valid on the same base URL
    for prefix in ("DERIVER_MODEL_CONFIG", "SUMMARY_MODEL_CONFIG"):
        L += [
            f"{prefix}__TRANSPORT=openai",
            f"{prefix}__MODEL={c['model'] if c['transport'] == 'openai' else d['model']}",
        ]
    for prefix in ("DREAM_DEDUCTION_MODEL_CONFIG", "DREAM_INDUCTION_MODEL_CONFIG"):
        L += [f"{prefix}__TRANSPORT={c['transport']}", f"{prefix}__MODEL={c['model']}"]
        kind, val = c["on"]
        L.append(
            f"{prefix}__THINKING_EFFORT={val}"
            if kind == "effort"
            else f"{prefix}__THINKING_BUDGET_TOKENS={val}"
        )
    for lv in LEVELS:
        p = f"DIALECTIC_LEVELS__{lv}"
        L += [
            f"{p}__MODEL_CONFIG__TRANSPORT=openai",
            f"{p}__MODEL_CONFIG__MODEL={d['model']}",
            f"{p}__MODEL_CONFIG__THINKING_EFFORT=medium",
        ]
        if lv != "minimal":
            L.append(f"{p}__TOOL_CHOICE=required")
        if c.get(
            "local"
        ):  # dialectic must still reach OpenRouter when the global base URL is the local Ollama
            L.append(f"{p}__MODEL_CONFIG__OVERRIDES__BASE_URL=https://openrouter.ai/api/v1")
            L.append(f"{p}__MODEL_CONFIG__OVERRIDES__API_KEY_ENV=A2_OPENROUTER_KEY")
    L += EMB
    name = f"dream-{cand}.env"
    write_text(os.path.join(HERE, "stack", name), "\n".join(L) + "\n")
    return name


def write_recommended():
    """Step 4: the recommended configuration end to end — GLM 5.3 Flash for every role, bge-m3 1024 via OpenRouter.
    Production dream thresholds (defaults) except that the harness schedules one dream per person after the deriver."""
    m = "z-ai/glm-5.3-flash"
    L = [
        "# step 4: recommended config (GLM 5.3 Flash all roles; hosted bge-m3)",
        "LLM_OPENAI_BASE_URL=https://openrouter.ai/api/v1",
    ]
    for prefix in (
        "DERIVER_MODEL_CONFIG",
        "SUMMARY_MODEL_CONFIG",
    ):  # structured output: minimal reasoning + room
        L += [
            f"{prefix}__TRANSPORT=openai",
            f"{prefix}__MODEL={m}",
            f"{prefix}__THINKING_EFFORT=minimal",
            f"{prefix}__MAX_OUTPUT_TOKENS=8000",
        ]
    for prefix in ("DREAM_DEDUCTION_MODEL_CONFIG", "DREAM_INDUCTION_MODEL_CONFIG"):
        L += [
            f"{prefix}__TRANSPORT=openai",
            f"{prefix}__MODEL={m}",
            f"{prefix}__THINKING_EFFORT=medium",
        ]
    for lv in LEVELS:
        p = f"DIALECTIC_LEVELS__{lv}"
        L += [
            f"{p}__MODEL_CONFIG__TRANSPORT=openai",
            f"{p}__MODEL_CONFIG__MODEL={m}",
            f"{p}__MODEL_CONFIG__THINKING_EFFORT=medium",
        ]
        if lv != "minimal":
            L.append(f"{p}__TOOL_CHOICE=required")
    L += [
        "EMBEDDING_VECTOR_DIMENSIONS=1024",
        "EMBEDDING_MODEL_CONFIG__TRANSPORT=openai",
        "EMBEDDING_MODEL_CONFIG__MODEL=baai/bge-m3",
        "EMBEDDING_MODEL_CONFIG__OVERRIDES__BASE_URL=https://openrouter.ai/api/v1",
        "EMBEDDING_MODEL_CONFIG__DIMENSIONS_MODE=never",
        "EMBEDDING_MODEL_CONFIG__MAX_BATCH_SIZE=64",
    ]
    write_text(os.path.join(HERE, "stack", "recommended.env"), "\n".join(L) + "\n")
    return "recommended.env"


if __name__ == "__main__":
    for k in MODELS:
        for th in ("off", "on"):
            for tl in ("auto", "req"):
                print(write(k, th, tl))
    for k in MODELS:
        print(write_dream(k))
    print(write_recommended())
