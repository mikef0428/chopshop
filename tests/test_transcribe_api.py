"""Hosted transcription avenue. Nothing here touches the network or ffmpeg."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from chopshop import config
from chopshop.config import WhisperSettings
from chopshop.pipeline import transcribe, transcribe_api
from chopshop.pipeline.transcribe import TranscriptionError
from chopshop.pipeline.transcript import Transcript, Word
from pydantic import ValidationError
from typer.testing import CliRunner


def _response(words, segments=None, text=None, language="english"):
    return SimpleNamespace(
        words=[SimpleNamespace(word=w, start=s, end=e) for w, s, e in words],
        segments=[SimpleNamespace(text=t, start=s, end=e) for t, s, e in segments or []] or None,
        text=text if text is not None else " ".join(w for w, _, _ in words),
        language=language,
    )


class FakeClient:
    """Stands in for ``openai.OpenAI``; returns the same response for every piece."""

    def __init__(self, words=(), segments=None, text=None, error: Exception | None = None):
        self.response = _response(list(words), segments, text)
        self.error = error
        self.calls: list[dict] = []
        self.audio = SimpleNamespace(transcriptions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        return self.response


@pytest.fixture
def two_pieces(tmp_path, monkeypatch):
    pieces = [(tmp_path / "a.flac", 0.0), (tmp_path / "b.flac", 600.0)]
    monkeypatch.setattr(transcribe_api, "_split_audio", lambda audio, chunk_s, out: pieces)
    return pieces


def test_words_in_later_pieces_are_shifted(tmp_path, two_pieces):
    client = FakeClient(words=[("hello", 1.0, 1.4), ("there.", 1.5, 2.0)])
    t = transcribe_api.transcribe_api(
        tmp_path / "x.wav", WhisperSettings(), api_key="k", client=client
    )
    assert [w.start for w in t.words] == [1.0, 1.5, 601.0, 601.5]
    assert [w.end for w in t.words] == [1.4, 2.0, 601.4, 602.0]
    assert t.source == "api" and t.model == "whisper-large-v3-turbo"
    assert t.segments and t.segments[-1].last_word == 3
    assert t.segments[-1].first_word == 2 and t.segments[-1].start == 601.0


def test_request_asks_for_word_and_segment_timestamps(tmp_path, two_pieces):
    client = FakeClient(words=[("hi", 0.0, 0.2)])
    transcribe_api.transcribe_api(
        tmp_path / "x.wav", WhisperSettings(language="en"), api_key="k", client=client
    )
    call = client.calls[0]
    assert call["model"] == "whisper-large-v3-turbo"
    assert call["response_format"] == "verbose_json"
    assert sorted(call["timestamp_granularities"]) == ["segment", "word"]
    assert call["language"] == "en"
    assert [c["file"] for c in client.calls] == [p for p, _ in two_pieces]


def test_segments_are_shifted_and_index_their_words(tmp_path, two_pieces):
    client = FakeClient(
        words=[("one", 0.0, 0.5), ("two", 0.6, 1.0), ("three", 5.0, 5.5)],
        segments=[("One two.", 0.0, 1.0), ("Three!", 5.0, 5.5)],
    )
    t = transcribe_api.transcribe_api(
        tmp_path / "x.wav", WhisperSettings(), api_key="k", client=client
    )
    assert [(s.first_word, s.last_word) for s in t.segments] == [(0, 1), (2, 2), (3, 4), (5, 5)]
    assert [s.start for s in t.segments] == [0.0, 5.0, 600.0, 605.0]
    # Hosted word lists drop punctuation; it is restored from the segment text
    # because clip boundaries are placed on sentence ends.
    assert [w.text for w in t.words[:3]] == ["One", "two.", "Three!"]
    assert t.words[1].ends_sentence


def test_bare_words_are_kept_when_text_does_not_line_up(tmp_path, two_pieces):
    client = FakeClient(
        words=[("twenty", 0.0, 0.5), ("one", 0.6, 1.0)], segments=[("21.", 0.0, 1.0)]
    )
    t = transcribe_api.transcribe_api(
        tmp_path / "x.wav", WhisperSettings(), api_key="k", client=client
    )
    assert [w.text for w in t.words[:2]] == ["twenty", "one"]


def test_missing_key_says_how_to_set_it(tmp_path):
    with pytest.raises(TranscriptionError) as err:
        transcribe_api.transcribe_api(tmp_path / "x.wav", WhisperSettings(), api_key=None)
    assert "chopshop config set-secret transcription" in err.value.hint
    assert "set-secret transcription" in str(err.value)


def test_progress_reaches_one_and_cancel_stops_between_pieces(tmp_path, two_pieces):
    client = FakeClient(words=[("hi", 0.0, 0.2)])
    seen: list[float] = []
    transcribe_api.transcribe_api(
        tmp_path / "x.wav", WhisperSettings(), api_key="k", client=client, on_progress=seen.append
    )
    assert seen[0] == 0.5 and seen[-1] == 1.0

    client = FakeClient(words=[("hi", 0.0, 0.2)])
    with pytest.raises(TranscriptionError, match="cancelled"):
        transcribe_api.transcribe_api(
            tmp_path / "x.wav",
            WhisperSettings(),
            api_key="k",
            client=client,
            cancelled=lambda: len(client.calls) >= 1,
        )
    assert len(client.calls) == 1


def test_provider_failure_becomes_a_transcription_error_with_a_hint(tmp_path, two_pieces):
    client = FakeClient(error=RuntimeError("503 over capacity\nlong body"))
    with pytest.raises(TranscriptionError) as err:
        transcribe_api.transcribe_api(
            tmp_path / "x.wav", WhisperSettings(), api_key="k", client=client
        )
    assert "503 over capacity" in str(err.value) and "long body" not in str(err.value)
    assert err.value.hint


def test_no_words_at_all_is_an_error(tmp_path, two_pieces):
    with pytest.raises(TranscriptionError, match="No speech"):
        transcribe_api.transcribe_api(
            tmp_path / "x.wav", WhisperSettings(), api_key="k", client=FakeClient()
        )


def test_split_audio_cuts_fixed_pieces_with_start_times(tmp_path, monkeypatch):
    runs: list[list[str]] = []
    monkeypatch.setattr(transcribe_api.ffmpeg, "run", lambda args, **k: runs.append(list(args)))
    monkeypatch.setattr(
        transcribe_api.ffmpeg, "probe", lambda path: SimpleNamespace(duration_s=1250.0)
    )
    pieces = transcribe_api._split_audio(tmp_path / "x.wav", 600, tmp_path)
    assert [start for _, start in pieces] == [0.0, 600.0, 1200.0]
    assert all(p.suffix == ".flac" and p.parent == tmp_path for p, _ in pieces)
    assert len(runs) == 3 and runs[1][runs[1].index("-ss") + 1] == "600"
    assert "16000" in runs[0] and runs[0][runs[0].index("-ac") + 1] == "1"


# -- transcribe_any ---------------------------------------------------------


def _boom(*args, **kwargs):
    raise TranscriptionError("no GPU library")


def _one_word(source):
    return lambda *a, **k: Transcript(words=[Word("hi", 0.0, 0.1)], source=source)


def test_order_falls_back_to_the_next_backend(monkeypatch, tmp_path):
    monkeypatch.setattr(transcribe, "transcribe", _boom)
    monkeypatch.setattr(transcribe_api, "transcribe_api", _one_word("api"))
    t = transcribe.transcribe_any(
        tmp_path / "x.wav", WhisperSettings(order=["local", "api"]), api_key="k"
    )
    assert t.source == "api"


def test_default_order_is_local_only(monkeypatch, tmp_path):
    monkeypatch.setattr(transcribe, "transcribe", _one_word("whisper"))
    monkeypatch.setattr(transcribe_api, "transcribe_api", _boom)
    assert transcribe.transcribe_any(
        tmp_path / "x.wav", WhisperSettings(), api_key=None
    ).source == ("whisper")


def test_every_backend_failing_names_each(monkeypatch, tmp_path):
    def api_boom(*args, **kwargs):
        raise TranscriptionError("bad key", hint="re-add it")

    monkeypatch.setattr(transcribe, "transcribe", _boom)
    monkeypatch.setattr(transcribe_api, "transcribe_api", api_boom)
    with pytest.raises(TranscriptionError) as err:
        transcribe.transcribe_any(
            tmp_path / "x.wav", WhisperSettings(order=["api", "local"]), api_key="k"
        )
    message = str(err.value)
    assert "local: no GPU library" in message and "api: bad key" in message


def test_a_cancel_is_not_retried_on_the_next_backend(monkeypatch, tmp_path):
    def cancelled_local(*args, **kwargs):
        raise TranscriptionError("Transcription cancelled.")

    called: list[str] = []
    monkeypatch.setattr(transcribe, "transcribe", cancelled_local)
    monkeypatch.setattr(transcribe_api, "transcribe_api", lambda *a, **k: called.append("api"))
    with pytest.raises(TranscriptionError, match="cancelled"):
        transcribe.transcribe_any(
            tmp_path / "x.wav",
            WhisperSettings(order=["local", "api"]),
            api_key="k",
            cancelled=lambda: True,
        )
    assert called == []


def test_an_unexpected_local_crash_also_falls_back(monkeypatch, tmp_path):
    def crash(*args, **kwargs):
        raise RuntimeError("CUDA out of memory")

    monkeypatch.setattr(transcribe, "transcribe", crash)
    monkeypatch.setattr(transcribe_api, "transcribe_api", _one_word("api"))
    t = transcribe.transcribe_any(
        tmp_path / "x.wav", WhisperSettings(order=["local", "api"]), api_key="k"
    )
    assert t.source == "api"


def test_a_single_backend_failure_is_raised_unchanged(monkeypatch, tmp_path):
    monkeypatch.setattr(transcribe, "transcribe", _boom)
    with pytest.raises(TranscriptionError, match="^no GPU library$"):
        transcribe.transcribe_any(tmp_path / "x.wav", WhisperSettings(), api_key=None)


# -- runner -----------------------------------------------------------------


def test_runner_stage_uses_the_configured_order_and_key(monkeypatch, initialised_db):
    from chopshop.db import store
    from chopshop.db.models import Job, Source, new_id
    from chopshop.pipeline.runner import PipelineRunner

    monkeypatch.setenv("CHOPSHOP_TRANSCRIPTION_KEY", "from-env")
    seen: dict = {}

    def fake_any(audio, settings, **kwargs):
        seen.update(kwargs, order=settings.order)
        return Transcript(words=[Word("hi", 0.0, 0.1)], source="api", model=settings.api_model)

    monkeypatch.setattr(transcribe, "transcribe_any", fake_any)
    source = store.create_source(Source(id=new_id(), type="upload", path="x.mp4", duration_s=5.0))
    job = store.create_job(Job(id=new_id(), source_id=source.id, provider="", settings={}))
    settings = config.Settings()
    settings.whisper.order = ["api", "local"]
    events: list = []
    runner = PipelineRunner(job, source, settings=settings, on_progress=events.append)

    transcript = runner._stage_transcribe(runner.workspace.audio)

    assert transcript.source == "api" and runner.workspace.transcript.exists()
    assert seen["api_key"] == "from-env" and seen["order"] == ["api", "local"]
    assert "whisper-large-v3-turbo" in events[0].message and "hosted" in events[0].message
    assert store.get_transcript(job.id).source == "api"


# -- settings and secret ----------------------------------------------------


def test_unknown_backend_is_rejected_on_load():
    with pytest.raises(ValidationError):
        WhisperSettings(order=["cloud"])
    with pytest.raises(ValidationError):
        WhisperSettings(order=[])


def test_api_defaults():
    s = WhisperSettings()
    assert s.order == ["local"]
    assert s.api_base_url == "https://api.groq.com/openai/v1"
    assert s.api_model == "whisper-large-v3-turbo"


def test_transcription_key_reads_the_environment(monkeypatch):
    monkeypatch.setenv("CHOPSHOP_TRANSCRIPTION_KEY", "from-env")
    assert config.TRANSCRIPTION_KEY == "transcription"
    assert config.get_secret(config.TRANSCRIPTION_KEY, config.Settings()) == "from-env"


def test_cli_can_set_the_transcription_secret(monkeypatch):
    from chopshop import cli

    stored: dict[str, str] = {}
    monkeypatch.setattr(cli.config, "set_secret", lambda k, v: stored.update({k: v}) or True)
    monkeypatch.setattr(cli.paths, "ensure_layout", lambda: None)
    runner = CliRunner()
    result = runner.invoke(cli.app, ["config", "set-secret", "transcription"], input="gsk-test\n")
    assert result.exit_code == 0, result.output
    assert stored == {"transcription": "gsk-test"}
    assert "transcription" in runner.invoke(cli.app, ["config", "set-secret", "--help"]).output
