"""LLM providers for highlight detection.

Four adapters behind one interface. ``openai`` is the widest of them: because
its base URL is configurable, it also serves OpenRouter, Groq, DeepSeek,
Together, and any local OpenAI-compatible server.
"""

from __future__ import annotations

import logging
from urllib.parse import urlparse

from ..config import Settings, get_secret
from .anthropic_provider import AnthropicProvider
from .base import (
    ClipCandidate,
    ClipCandidates,
    DetectionConfig,
    LLMProvider,
    ProviderError,
    ProviderStatus,
    TranscriptWindow,
)
from .fallback import FallbackProvider
from .gemini_provider import GeminiProvider
from .ollama_provider import OllamaProvider
from .openai_provider import OpenAIProvider

__all__ = [
    "PROVIDERS",
    "AnthropicProvider",
    "ClipCandidate",
    "ClipCandidates",
    "DetectionConfig",
    "FallbackProvider",
    "GeminiProvider",
    "LLMProvider",
    "OllamaProvider",
    "OpenAIProvider",
    "ProviderError",
    "ProviderStatus",
    "TranscriptWindow",
    "build_chain",
    "build_provider",
    "detection_config",
    "provider_names",
]

log = logging.getLogger(__name__)

PROVIDERS: dict[str, type[LLMProvider]] = {
    "anthropic": AnthropicProvider,
    "openai": OpenAIProvider,
    "gemini": GeminiProvider,
    "ollama": OllamaProvider,
}


def provider_names() -> list[str]:
    return list(PROVIDERS)


def build_provider(name: str | None = None, settings: Settings | None = None) -> LLMProvider:
    """Construct a configured provider.

    Pulls the model and base URL from settings and the API key from the keyring,
    so callers never handle secrets themselves.
    """
    from ..config import load

    settings = settings if settings is not None else load()
    key = name or settings.active_provider

    configured = settings.providers.get(key)
    kind = (configured.kind if configured else "") or key
    provider_cls = PROVIDERS.get(kind)
    if provider_cls is None:
        raise ProviderError(
            f"Unknown provider '{key}'.",
            hint=f"Available providers: {', '.join(PROVIDERS)}",
        )

    provider_settings = settings.provider(key)
    api_key = get_secret(key, settings) if provider_cls.requires_key else None

    provider = provider_cls(
        provider_settings.model,
        api_key=api_key,
        base_url=provider_settings.base_url,
    )
    provider.name = key  # an avenue is known by its own name, not its adapter's
    return provider


def _usable(provider: LLMProvider) -> bool:
    """Keyed adapters need a key, unless they point at a local server."""
    if not provider.requires_key or provider.api_key:
        return True
    return urlparse(provider.base_url or "").hostname in ("localhost", "127.0.0.1", "::1")


def build_chain(settings: Settings | None = None, first: str | None = None) -> LLMProvider:
    """Build the clip-picking provider: one avenue, or a fallback chain.

    ``first`` (a per-job choice) replaces the configured chain. Avenues that
    need a key which isn't set are skipped.
    """
    from ..config import load

    settings = settings if settings is not None else load()
    names = [first] if first else settings.highlight_chain or [settings.active_provider]

    usable: list[LLMProvider] = []
    skipped: list[str] = []
    for name in names:
        provider = build_provider(name, settings)
        if _usable(provider):
            usable.append(provider)
        else:
            log.warning("Skipping avenue '%s': no API key is set.", name)
            skipped.append(name)

    if not usable:
        raise ProviderError(
            f"No clip-picking avenue is usable. Skipped, no API key: {', '.join(skipped)}.",
            hint="Add a key with `chopshop config set-secret <name>`, or pick another provider.",
        )
    return usable[0] if len(usable) == 1 else FallbackProvider(usable)


def detection_config(settings: Settings | None = None) -> DetectionConfig:
    """Build a :class:`DetectionConfig` from user settings."""
    from ..config import load

    settings = settings if settings is not None else load()
    return DetectionConfig(
        min_duration_s=settings.clips.min_duration_s,
        max_duration_s=settings.clips.max_duration_s,
        max_clips=settings.clips.max_clips,
        language=settings.whisper.language,
    )
