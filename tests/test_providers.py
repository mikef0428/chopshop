"""Provider contract handling.

The retry-with-feedback loop and the tolerant JSON extraction are what keep
small local models usable, so both are tested against the specific malformed
shapes models actually emit.
"""

from __future__ import annotations

import asyncio

import pytest
from chopshop.config import ProviderSettings, Settings
from chopshop.providers import (
    ClipCandidates,
    DetectionConfig,
    FallbackProvider,
    OpenAIProvider,
    TranscriptWindow,
    build_chain,
    build_provider,
)
from chopshop.providers.base import (
    LLMProvider,
    ProviderError,
    ProviderStatus,
    extract_json_object,
)

VALID = '{"clips":[{"start_word_index":10,"end_word_index":50,"title":"T","score":80}]}'


class ScriptedProvider(LLMProvider):
    """A provider that returns queued responses, for testing the shared loop."""

    name = "scripted"
    requires_key = False

    def __init__(self, responses: list[str]) -> None:
        super().__init__("test-model")
        self.responses = list(responses)
        self.prompts: list[str] = []

    async def _complete(self, system: str, user: str, config: DetectionConfig) -> str:
        self.prompts.append(user)
        return self.responses.pop(0) if self.responses else "{}"

    async def health_check(self) -> ProviderStatus:
        return ProviderStatus(name=self.name, available=True)


@pytest.fixture
def window() -> TranscriptWindow:
    return TranscriptWindow(text="[0]hello [1]world", first_word=0, last_word=100)


class TestJsonExtraction:
    def test_plain_object(self) -> None:
        assert extract_json_object('{"clips":[]}') == {"clips": []}

    def test_markdown_fenced(self) -> None:
        raw = '```json\n{"clips":[{"start_word_index":1,"end_word_index":2}]}\n```'

        assert len(extract_json_object(raw)["clips"]) == 1

    def test_unlabelled_fence(self) -> None:
        assert extract_json_object('```\n{"clips":[]}\n```') == {"clips": []}

    def test_leading_prose_is_ignored(self) -> None:
        raw = 'Here are the clips I found:\n{"clips":[]}'

        assert extract_json_object(raw) == {"clips": []}

    def test_trailing_prose_is_ignored(self) -> None:
        raw = '{"clips":[]}\n\nLet me know if you want more.'

        assert extract_json_object(raw) == {"clips": []}

    def test_bare_array_is_wrapped(self) -> None:
        # Some models skip the wrapper object entirely.
        raw = '[{"start_word_index":1,"end_word_index":2}]'

        assert len(extract_json_object(raw)["clips"]) == 1

    def test_braces_inside_strings_do_not_confuse_matching(self) -> None:
        raw = '{"clips":[{"start_word_index":1,"end_word_index":2,"title":"a } brace"}]}'

        assert extract_json_object(raw)["clips"][0]["title"] == "a } brace"

    def test_escaped_quotes_inside_strings(self) -> None:
        raw = '{"clips":[{"start_word_index":1,"end_word_index":2,"title":"say \\"hi\\""}]}'

        assert extract_json_object(raw)["clips"][0]["title"] == 'say "hi"'

    def test_no_json_raises(self) -> None:
        with pytest.raises(ValueError):
            extract_json_object("I could not find any clips in this transcript.")


class TestCandidateCoercion:
    def test_fractional_score_is_scaled_to_percent(self) -> None:
        result = ClipCandidates.model_validate(
            {"clips": [{"start_word_index": 1, "end_word_index": 2, "score": 0.87}]}
        )

        assert result.clips[0].score == 87

    def test_float_score_is_rounded(self) -> None:
        result = ClipCandidates.model_validate(
            {"clips": [{"start_word_index": 1, "end_word_index": 2, "score": 82.6}]}
        )

        assert result.clips[0].score == 83

    def test_out_of_range_score_is_clamped(self) -> None:
        result = ClipCandidates.model_validate(
            {"clips": [{"start_word_index": 1, "end_word_index": 2, "score": 250}]}
        )

        assert result.clips[0].score == 100

    def test_null_text_fields_become_empty_strings(self) -> None:
        result = ClipCandidates.model_validate(
            {"clips": [{"start_word_index": 1, "end_word_index": 2, "title": None}]}
        )

        assert result.clips[0].title == ""

    def test_missing_score_defaults_to_the_middle(self) -> None:
        result = ClipCandidates.model_validate(
            {"clips": [{"start_word_index": 1, "end_word_index": 2}]}
        )

        assert result.clips[0].score == 50

    def test_negative_index_is_rejected(self) -> None:
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            ClipCandidates.model_validate(
                {"clips": [{"start_word_index": -1, "end_word_index": 2}]}
            )


class TestDetectionLoop:
    async def test_valid_response_needs_no_retry(self, window: TranscriptWindow) -> None:
        provider = ScriptedProvider([VALID])

        result = await provider.detect_highlights(window, DetectionConfig())

        assert len(result.clips) == 1
        assert len(provider.prompts) == 1

    async def test_malformed_response_triggers_one_retry(self, window: TranscriptWindow) -> None:
        provider = ScriptedProvider(["this is not json at all", VALID])

        result = await provider.detect_highlights(window, DetectionConfig())

        assert len(result.clips) == 1
        assert len(provider.prompts) == 2

    async def test_retry_prompt_carries_the_validation_error(
        self, window: TranscriptWindow
    ) -> None:
        provider = ScriptedProvider(["nonsense", VALID])

        await provider.detect_highlights(window, DetectionConfig())

        assert "did not match the required schema" in provider.prompts[1]

    async def test_two_failures_raise_a_provider_error(self, window: TranscriptWindow) -> None:
        provider = ScriptedProvider(["nope", "still nope"])

        with pytest.raises(ProviderError, match="malformed clip data twice"):
            await provider.detect_highlights(window, DetectionConfig())

    async def test_indices_are_clamped_into_the_window(self) -> None:
        window = TranscriptWindow(text="x", first_word=100, last_word=200)
        provider = ScriptedProvider(['{"clips":[{"start_word_index":0,"end_word_index":9999}]}'])

        result = await provider.detect_highlights(window, DetectionConfig())

        assert result.clips[0].start_word_index == 100
        assert result.clips[0].end_word_index == 200

    async def test_zero_length_candidates_are_dropped(self, window: TranscriptWindow) -> None:
        provider = ScriptedProvider(
            [
                '{"clips":[{"start_word_index":50,"end_word_index":50},'
                '{"start_word_index":60,"end_word_index":40}]}'
            ]
        )

        result = await provider.detect_highlights(window, DetectionConfig())

        assert result.clips == []

    async def test_empty_clip_list_is_a_valid_answer(self, window: TranscriptWindow) -> None:
        # "Nothing here is worth clipping" is a correct response, not a failure.
        provider = ScriptedProvider(['{"clips":[]}'])

        result = await provider.detect_highlights(window, DetectionConfig())

        assert result.clips == []
        assert len(provider.prompts) == 1


class TestRegistry:
    def test_all_four_providers_are_registered(self) -> None:
        from chopshop.providers import PROVIDERS

        assert set(PROVIDERS) == {"anthropic", "openai", "gemini", "ollama"}

    def test_ollama_needs_no_key(self) -> None:
        from chopshop.providers import OllamaProvider

        assert OllamaProvider.requires_key is False

    def test_unknown_provider_raises(self) -> None:
        from chopshop.providers import build_provider

        with pytest.raises(ProviderError, match="Unknown provider"):
            build_provider("not-a-provider")

    def test_openai_provider_accepts_a_custom_base_url(self) -> None:
        from chopshop.providers import OpenAIProvider

        provider = OpenAIProvider("llama-3.1", base_url="https://openrouter.ai/api/v1")

        assert provider.base_url == "https://openrouter.ai/api/v1"


class Failing(LLMProvider):
    requires_key = False

    def __init__(self, name: str) -> None:
        super().__init__("m")
        self.name = name
        self.calls = 0

    async def _complete(self, system: str, user: str, config: DetectionConfig) -> str:
        return VALID

    async def health_check(self) -> ProviderStatus:
        return ProviderStatus(name=self.name, available=False)

    async def detect_highlights(self, window, config):
        self.calls += 1
        raise ProviderError(f"{self.name} is down", provider=self.name)


class Working(Failing):
    async def detect_highlights(self, window, config):
        self.calls += 1
        return ClipCandidates.model_validate(
            {"clips": [{"start_word_index": 1, "end_word_index": 5}]}
        )

    async def health_check(self) -> ProviderStatus:
        return ProviderStatus(name=self.name, available=True)


class FailsOnce(Working):
    async def detect_highlights(self, window, config):
        if self.calls == 0:
            return await Failing.detect_highlights(self, window, config)
        return await super().detect_highlights(window, config)


@pytest.fixture
def config() -> DetectionConfig:
    return DetectionConfig()


@pytest.fixture
def settings_with_chain() -> Settings:
    return Settings(
        highlight_chain=["groq", "ollama"],
        providers={
            "groq": ProviderSettings(
                kind="openai", model="m", base_url="https://api.groq.com/openai/v1"
            ),
            "ollama": ProviderSettings(model="llama3.1:8b"),
        },
    )


async def test_fallback_moves_to_next_avenue_on_error(window, config):
    chain = FallbackProvider([Failing("free"), Working("paid")])
    result = await chain.detect_highlights(window, config)
    assert result.clips and chain.name == "paid"


async def test_avenue_is_dropped_after_two_failures_in_a_row(window, config):
    free, paid = Failing("free"), Working("paid")
    chain = FallbackProvider([free, paid])
    for _ in range(3):
        await chain.detect_highlights(window, config)
    assert free.calls == 2  # third window never tried it


async def test_one_failure_does_not_drop_an_avenue(window, config):
    flaky = FailsOnce("free")
    chain = FallbackProvider([flaky, Working("paid")])
    await chain.detect_highlights(window, config)
    await chain.detect_highlights(window, config)
    assert flaky.calls == 2 and chain.name == "free"


async def test_all_avenues_failing_names_each_one(window, config):
    chain = FallbackProvider([Failing("free"), Failing("paid")])
    with pytest.raises(ProviderError) as err:
        await chain.detect_highlights(window, config)
    assert "free" in str(err.value) and "paid" in str(err.value)


def test_build_chain_skips_avenue_without_a_key(settings_with_chain, monkeypatch):
    monkeypatch.delenv("CHOPSHOP_GROQ_KEY", raising=False)
    provider = build_chain(settings_with_chain)
    assert provider.name == "ollama"


def test_build_chain_with_two_usable_avenues_falls_back(settings_with_chain, monkeypatch):
    monkeypatch.setenv("CHOPSHOP_GROQ_KEY", "k")
    provider = build_chain(settings_with_chain)
    assert isinstance(provider, FallbackProvider) and provider.name == "groq"
    assert provider.is_local


def test_named_provider_uses_its_kind_and_own_secret(settings_with_chain, monkeypatch):
    monkeypatch.setenv("CHOPSHOP_GROQ_KEY", "k")
    provider = build_provider("groq", settings_with_chain)
    assert isinstance(provider, OpenAIProvider) and provider.api_key == "k"


def test_job_provider_overrides_the_chain(settings_with_chain):
    assert build_chain(settings_with_chain, first="ollama").name == "ollama"


def test_empty_job_provider_uses_the_chain(settings_with_chain, monkeypatch):
    monkeypatch.setenv("CHOPSHOP_GROQ_KEY", "k")
    # The runner passes `job.provider or None`; "" must mean "use the chain".
    provider = build_chain(settings_with_chain, first="" or None)
    assert isinstance(provider, FallbackProvider)


async def test_last_live_avenue_is_never_dropped(window, config):
    free, paid = Failing("free"), Failing("paid")
    chain = FallbackProvider([free, paid])
    for _ in range(4):
        with pytest.raises(ProviderError):
            await chain.detect_highlights(window, config)
    assert free.calls == 2  # dropped: the other avenue was still live
    assert paid.calls == 4  # last live avenue keeps being tried


async def test_concurrent_calls_drop_a_failing_avenue_consistently(window, config):
    class SlowFailing(Failing):
        async def detect_highlights(self, window, config):
            await asyncio.sleep(0)
            return await super().detect_highlights(window, config)

    free, paid = SlowFailing("free"), Working("paid")
    chain = FallbackProvider([free, paid])
    results = await asyncio.gather(*(chain.detect_highlights(window, config) for _ in range(6)))
    assert all(r.clips for r in results)
    assert id(free) in chain._dropped and chain.name == "paid"


async def test_late_success_does_not_undrop_an_avenue(window, config):
    gate = asyncio.Event()

    class Late(Working):
        async def detect_highlights(self, window, config):
            await gate.wait()
            return await super().detect_highlights(window, config)

    late, backup = Late("late"), Working("backup")
    chain = FallbackProvider([late, backup])
    pending = asyncio.ensure_future(chain.detect_highlights(window, config))
    await asyncio.sleep(0)
    chain._dropped.add(id(late))  # dropped by other windows while this one was in flight
    gate.set()
    await pending
    assert id(late) in chain._dropped and chain.name == "backup"


async def test_non_provider_errors_count_as_failures(window, config):
    class Leaky(Failing):
        async def detect_highlights(self, window, config):
            self.calls += 1
            raise ConnectionResetError("boom\nsecond line")

    chain = FallbackProvider([Leaky("free"), Working("paid")])
    assert (await chain.detect_highlights(window, config)).clips
    assert chain.name == "paid"


async def test_all_failing_message_keeps_first_line_and_is_capped(window, config):
    class Wordy(Failing):
        async def detect_highlights(self, window, config):
            raise RuntimeError("x" * 500 + "\nsecret second line")

    chain = FallbackProvider([Wordy("a"), Wordy("b")])
    with pytest.raises(ProviderError) as err:
        await chain.detect_highlights(window, config)
    assert "secret second line" not in str(err.value) and "x" * 201 not in str(err.value)


async def test_detect_loses_no_window_when_first_avenue_dies_midway(config):
    from chopshop.pipeline import highlights
    from chopshop.pipeline.highlights import build_windows
    from chopshop.pipeline.transcript import Transcript, Word

    words = [
        Word(text="w" + ("." if i % 10 == 9 else ""), start=i * 0.5, end=i * 0.5 + 0.4)
        for i in range(4000)
    ]
    transcript = Transcript(words=words)
    windows = build_windows(transcript)
    assert len(windows) >= 4
    seen: list[int] = []

    class DiesOnThird(Failing):
        async def detect_highlights(self, window, config):
            self.calls += 1
            if self.calls >= 3:
                raise ProviderError("rate limited", provider=self.name)
            seen.append(window.first_word)
            return _clip_in(window)

    class Backup(Failing):
        async def detect_highlights(self, window, config):
            seen.append(window.first_word)
            return _clip_in(window)

    chain = FallbackProvider([DiesOnThird("free"), Backup("paid")])
    clips = await highlights.detect(transcript, chain, config, job_id="j")

    assert clips
    assert sorted(seen) == sorted(w.first_word for w in windows)


def _clip_in(window):
    start = window.first_word + 10
    return ClipCandidates.model_validate(
        {"clips": [{"start_word_index": start, "end_word_index": start + 70, "score": 70}]}
    )


def test_single_avenue_without_a_key_names_it_and_the_hint(monkeypatch):
    monkeypatch.delenv("CHOPSHOP_GROQ_KEY", raising=False)
    settings = Settings(
        highlight_chain=["groq"],
        providers={"groq": ProviderSettings(kind="openai", base_url="https://api.groq.com/v1")},
    )
    with pytest.raises(ProviderError) as err:
        build_chain(settings)
    assert "groq" in str(err.value) and "set-secret" in str(err.value)


def test_lookalike_hostname_is_not_treated_as_local(monkeypatch):
    monkeypatch.delenv("CHOPSHOP_GROQ_KEY", raising=False)
    settings = Settings(
        highlight_chain=["groq"],
        providers={"groq": ProviderSettings(kind="openai", base_url="https://localhost.evil.com/v1")},
    )
    with pytest.raises(ProviderError):
        build_chain(settings)
