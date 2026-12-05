# Runs INSIDE the honcho api container: print the effective dialectic level config (no secrets).
from src.config import settings

for lv in ("low", "medium"):
    s = settings.DIALECTIC.LEVELS[lv]
    m = s.MODEL_CONFIG
    print(
        lv,
        {
            "transport": m.transport,
            "model": m.model,
            "thinking_effort": m.thinking_effort,
            "thinking_budget_tokens": m.thinking_budget_tokens,
            "tool_choice": s.TOOL_CHOICE,
            "max_tool_iterations": s.MAX_TOOL_ITERATIONS,
            "provider_params": dict(m.overrides.provider_params or {}),
            "base_url_set": bool(m.overrides.base_url),
        },
    )
print("dream_enabled", settings.DREAM.ENABLED)
for name in ("DEDUCTION_MODEL_CONFIG", "INDUCTION_MODEL_CONFIG"):
    m = getattr(settings.DREAM, name)
    print(
        "dream",
        name,
        {
            "transport": m.transport,
            "model": m.model,
            "thinking_effort": m.thinking_effort,
            "thinking_budget_tokens": m.thinking_budget_tokens,
        },
    )
print(
    "dream_threshold",
    settings.DREAM.DOCUMENT_THRESHOLD,
    "min_hours",
    settings.DREAM.MIN_HOURS_BETWEEN_DREAMS,
)
e = settings.EMBEDDING.MODEL_CONFIG
print(
    "embedding",
    {
        "model": e.model,
        "transport": e.transport,
        "base_url": e.overrides.base_url,
        "dims": settings.EMBEDDING.VECTOR_DIMENSIONS,
        "dimensions_mode": e.dimensions_mode,
    },
)
