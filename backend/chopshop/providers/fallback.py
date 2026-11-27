"""Ordered clip-picking avenues with automatic fallback.

Each window is offered to the avenues in order (cheapest first). A provider
error moves that window on to the next avenue; two errors in a row drop an
avenue for the rest of the job, so a dead free tier costs two wasted calls, not
one per window.
"""

from __future__ import annotations

import logging

from .base import (
    ClipCandidates,
    DetectionConfig,
    LLMProvider,
    ProviderError,
    ProviderStatus,
    TranscriptWindow,
)

log = logging.getLogger(__name__)

MAX_STRIKES = 2


class FallbackProvider(LLMProvider):
    requires_key = False

    def __init__(self, providers: list[LLMProvider]) -> None:
        if not providers:
            raise ValueError("FallbackProvider needs at least one provider.")
        self.providers = list(providers)
        self._strikes = {id(p): 0 for p in providers}
        self._dropped: set[int] = set()
        self._served: LLMProvider | None = None

    def _live(self) -> list[LLMProvider]:
        return [p for p in self.providers if id(p) not in self._dropped]

    @property
    def _lead(self) -> LLMProvider:
        # The avenue that served the latest window; before any has, the first live one.
        return self._served or (self._live() or self.providers)[0]

    @property
    def name(self) -> str:  # type: ignore[override]
        return self._lead.name

    @property
    def model(self) -> str:  # type: ignore[override]
        return self._lead.model

    @property
    def is_local(self) -> bool:
        return any(p.is_local for p in self.providers)

    async def detect_highlights(
        self, window: TranscriptWindow, config: DetectionConfig
    ) -> ClipCandidates:
        failures: list[str] = []
        for provider in self.providers:
            if id(provider) in self._dropped:
                failures.append(f"{provider.name}: dropped after repeated failures")
                continue
            try:
                result = await provider.detect_highlights(window, config)
            except ProviderError as exc:
                self._strikes[id(provider)] += 1
                failures.append(f"{provider.name}: {str(exc).splitlines()[0]}")
                if self._strikes[id(provider)] >= MAX_STRIKES:
                    self._dropped.add(id(provider))
                    log.warning("Avenue %s dropped after %d failures.", provider.name, MAX_STRIKES)
                else:
                    log.warning("Avenue %s failed; trying the next one.", provider.name)
                continue
            self._strikes[id(provider)] = 0
            self._served = provider
            return result
        raise ProviderError(
            "Every clip-picking avenue failed: " + "; ".join(failures),
            hint="Check the avenues in settings, or run again with a different provider.",
        )

    async def _complete(self, system: str, user: str, config: DetectionConfig) -> str:
        raise NotImplementedError("FallbackProvider delegates whole windows, not prompts.")

    async def health_check(self) -> ProviderStatus:
        last = ProviderStatus(name=self.name, available=False, detail="No avenues configured")
        for provider in self.providers:
            last = await provider.health_check()
            if last.available:
                return last
        return last
