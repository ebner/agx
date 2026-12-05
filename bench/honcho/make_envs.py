"""Write the deriver-comparison env files (step 1) (no secrets: the key comes from the process env via compose).
Roles: deriver, summary, dialectic (all 5 levels), dream (deduction + induction). Embeddings: local bge-m3 (host
Ollama) unless emb="openrouter". Thinking per model from the 2026-12-03 probe (findings log)."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # runs with python -I
from benchio import write_text

HERE = os.path.dirname(os.path.abspath(__file__))
THINK = {  # deriver/summary structured output under the default 2500-token budget
    "anthropic/claude-haiku-5.5": None,
    "mistralai/mistral-small-2603": None,
    "deepseek/deepseek-v4.1-flash": "none",  # default thinking exhausts the budget
    "z-ai/glm-5.3-flash": "minimal",
    "z-ai/glm-5.3": "minimal",  # reasoning mandatory; 'none' -> HTTP 400
}
LEVELS = ("minimal", "low", "medium", "high", "max")


def write(name, deriver, dialectic, dream, emb="local"):
    L = [
        f"# bench hosted run: deriver={deriver} dialectic={dialectic} dream={dream} emb={emb}",
        "LLM_OPENAI_BASE_URL=https://openrouter.ai/api/v1",
        "DREAM_IDLE_TIMEOUT_MINUTES=1440",
    ]

    def role(prefix, model, structured=False):
        L.extend([f"{prefix}__TRANSPORT=openai", f"{prefix}__MODEL={model}"])
        t = THINK.get(model)
        if structured and t:
            L.append(f"{prefix}__THINKING_EFFORT={t}")
        if structured and t == "minimal":
            L.append(f"{prefix}__MAX_OUTPUT_TOKENS=8000")

    role("DERIVER_MODEL_CONFIG", deriver, True)
    role("SUMMARY_MODEL_CONFIG", deriver, True)
    for lv in LEVELS:
        role(f"DIALECTIC_LEVELS__{lv}__MODEL_CONFIG", dialectic)
    role("DREAM_DEDUCTION_MODEL_CONFIG", dream)
    role("DREAM_INDUCTION_MODEL_CONFIG", dream)
    L += [
        "EMBEDDING_VECTOR_DIMENSIONS=1024",
        "EMBEDDING_MODEL_CONFIG__TRANSPORT=openai",
        "EMBEDDING_MODEL_CONFIG__DIMENSIONS_MODE=never",
    ]
    if emb == "local":
        L += [
            "EMBEDDING_MODEL_CONFIG__MODEL=bge-m3",
            "EMBEDDING_MODEL_CONFIG__OVERRIDES__BASE_URL=http://host.docker.internal:11434/v1",
            "EMBEDDING_MODEL_CONFIG__OVERRIDES__API_KEY=ollama-local-dummy",
            "EMBEDDING_MODEL_CONFIG__MAX_BATCH_SIZE=64",
        ]
    else:
        L += [
            "EMBEDDING_MODEL_CONFIG__MODEL=baai/bge-m3",
            "EMBEDDING_MODEL_CONFIG__OVERRIDES__BASE_URL=https://openrouter.ai/api/v1",
            "EMBEDDING_MODEL_CONFIG__MAX_BATCH_SIZE=64",
        ]
    write_text(os.path.join(HERE, "stack", name), "\n".join(L) + "\n")
    return name


SHORT = {
    "haiku": "anthropic/claude-haiku-5.5",
    "glmflash": "z-ai/glm-5.3-flash",
    "dsflash": "deepseek/deepseek-v4.1-flash",
    "mistral": "mistralai/mistral-small-2603",
    "glm": "z-ai/glm-5.3",
}
if __name__ == "__main__":
    for k in (
        "haiku",
        "glmflash",
        "dsflash",
        "mistral",
    ):  # step 1: deriver candidates (other roles = same model, unused)
        print(write(f"or-deriver-{k}.env", SHORT[k], SHORT[k], SHORT[k]))
