"""Provider registry.

Only free, locally-hosted backends are registered. There is deliberately no
hosted-API provider: Jarvis must run without spending money or entering keys.
"""

from __future__ import annotations

from pathlib import Path

from ..install import SETUP
from .base import (  # noqa: F401
    Provider,
    ProviderError,
    StreamError,
    TextDelta,
    ThinkingDelta,
    ToolCallRequest,
    TurnDone,
)
from .llamacpp import LlamaCppProvider, find_models, find_projector, find_runtime
from .ollama import OllamaProvider
from .openai_compat import OpenAICompatProvider

PROVIDERS = {
    "local": "Jarvis's own inference process (llama.cpp, no Ollama) - default",
    "ollama": "Ollama (local, free)",
    "openai-compatible": "Local OpenAI-compatible server (llama.cpp / LM Studio / vLLM)",
}

# Features that would require a paid service. Surfaced to the user as
# explicitly unavailable rather than silently faked.
UNAVAILABLE = {
    "anthropic": "Not available: requires a paid Anthropic API key.",
    "openai": "Not available: requires a paid OpenAI API key.",
    "web_search": "Not available: hosted search APIs are paid or key-gated.",
}


def build_provider(config) -> Provider:
    kind = config.get("provider", "local")
    if kind in UNAVAILABLE:
        raise ProviderError(UNAVAILABLE[kind])
    if kind == "local":
        root = Path(config.get("project_root") or Path.cwd())
        explicit = config.get("model_path")
        if explicit:
            weights = Path(explicit)
        else:
            found = find_models(root)
            if not found:
                raise ProviderError(
                    "No model weights found. Jarvis keeps its own weights in "
                    f"ml/models/.\nRun {SETUP} in the Jarvis folder (from source: python -m installer)."
                )
            weights = found[0]
        proj = str(config.get("vision_projector") or "").strip()
        if proj.lower() == "off":
            projector = None
        elif proj:
            projector = Path(proj)
        else:
            projector = find_projector(weights)
        return LlamaCppProvider(
            weights,
            n_ctx=config.get("num_ctx", 16384),
            cache_type=config.get("kv_cache_type"),
            n_gpu_layers=config.get("n_gpu_layers", 99),
            prompt_cache_mb=config.get("prompt_cache_mb", 2048),
            project_root=root,
            log_path=None,  # the provider picks a writable location
            projector=projector,
            projector_on_gpu=bool(config.get("vision_on_gpu", False)),
        )
    if kind == "ollama":
        return OllamaProvider(
            base_url=config.get("base_url", "http://localhost:11434"),
            num_ctx=config.get("num_ctx", 16384),
            default_model=config.get("model"),
        )
    if kind == "openai-compatible":
        return OpenAICompatProvider(
            base_url=config.get("base_url", "http://localhost:8080/v1"),
            default_model=config.get("model"),
        )
    raise ProviderError(
        f"Unknown provider '{kind}'. Available: {', '.join(PROVIDERS)}"
    )
