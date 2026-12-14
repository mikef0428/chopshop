"""Hosted transcription — an OpenAI-compatible ``audio/transcriptions`` API.

The audio is cut into fixed pieces small enough for the endpoint's upload
limit, each piece is transcribed with word timestamps, and the pieces are
stitched back into the same :class:`Transcript` the local path produces.
"""

from __future__ import annotations

import logging
import math
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..config import TRANSCRIPTION_KEY, WhisperSettings
from . import ffmpeg
from .prepare import AUDIO_SAMPLE_RATE
from .transcribe import TranscriptionError, _add_segment, _finish
from .transcript import Transcript

log = logging.getLogger(__name__)

#: Seconds of audio per request. Ten minutes of 16 kHz mono FLAC is roughly
#: 10 MB, comfortably under the 25 MB upload limit these endpoints share.
CHUNK_S = 600


def _split_audio(audio: Path, chunk_s: int, out_dir: Path) -> list[tuple[Path, float]]:
    """Cut ``audio`` into 16 kHz mono FLAC pieces; return each with its start time."""
    # ponytail: fixed 10-minute cuts can split a word; cut on the silence map if
    # boundary words come out wrong
    total = ffmpeg.probe(audio).duration_s
    pieces: list[tuple[Path, float]] = []
    for index in range(max(1, math.ceil(total / chunk_s))):
        start = index * chunk_s
        piece = out_dir / f"piece_{index:04d}.flac"
        # One run per piece with an input seek, so every piece starts exactly
        # where its offset says; the segment muxer cuts on packet boundaries.
        ffmpeg.run(
            ["-ss", str(start), "-t", str(chunk_s), "-i", str(audio)]
            + ["-vn", "-ac", "1", "-ar", str(AUDIO_SAMPLE_RATE), "-c:a", "flac", str(piece)]
        )
        pieces.append((piece, float(start)))
    return pieces


def _field(item: Any, name: str, default: Any = None) -> Any:
    """Read ``name`` from an SDK model or a plain dict (non-OpenAI servers vary)."""
    if isinstance(item, dict):
        return item.get(name, default)
    return getattr(item, name, default)


def _add_piece(transcript: Transcript, response: Any, offset: float) -> None:
    """Append one piece's words and segments, shifted by the piece's start."""
    words = [
        (str(_field(w, "word", "")), float(_field(w, "start")), float(_field(w, "end")))
        for w in _field(response, "words") or []
    ]
    segments = [
        (str(_field(s, "text", "")), float(_field(s, "start")), float(_field(s, "end")))
        for s in _field(response, "segments") or []
    ]
    if not segments and words:
        segments = [(str(_field(response, "text", "")), words[0][1], words[-1][2])]

    # The response lists words and segments side by side; a word belongs to the
    # segment it starts in, and the last segment takes whatever is left.
    cursor = 0
    for index, (text, start, end) in enumerate(segments):
        stop = cursor
        while stop < len(words) and (index == len(segments) - 1 or words[stop][1] < end):
            stop += 1
        group = words[cursor:stop]
        cursor = stop

        # Hosted word lists come back without punctuation, and clip boundaries
        # are placed on sentence ends, so take each word's spelling from the
        # segment text when the two line up one to one.
        # ponytail: a count mismatch (numbers, hyphens) keeps that segment's
        # bare words; align token by token if boundaries get worse with "api"
        tokens = text.split()
        if len(tokens) == len(group):
            group = [(token, s, e) for token, (_, s, e) in zip(tokens, group, strict=True)]

        _add_segment(
            transcript,
            text,
            start + offset,
            end + offset,
            ((w, s + offset, e + offset) for w, s, e in group),
        )


def _provider_error(exc: Exception, settings: WhisperSettings) -> TranscriptionError:
    reason = (str(exc).strip().splitlines() or [type(exc).__name__])[0][:200]
    if getattr(exc, "status_code", None) == 401:
        hint = f"Re-add the key with `chopshop config set-secret {TRANSCRIPTION_KEY}`."
    else:
        hint = (
            f"Check whisper.api_base_url ({settings.api_base_url}) and whisper.api_model "
            f'({settings.api_model}), or put "local" in whisper.order.'
        )
    return TranscriptionError(f"Hosted transcription failed: {reason}", hint=hint)


def transcribe_api(
    audio: Path,
    settings: WhisperSettings,
    *,
    api_key: str | None,
    duration_s: float | None = None,  # unused: kept so both backends take the same call
    on_progress: Callable[[float], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
    client: Any = None,
) -> Transcript:
    """Transcribe ``audio`` through the hosted API into a :class:`Transcript`."""
    if client is None:
        if not api_key:
            raise TranscriptionError(
                "Hosted transcription needs an API key.",
                hint=f"Add one with `chopshop config set-secret {TRANSCRIPTION_KEY}`.",
            )
        from openai import OpenAI

        client = OpenAI(api_key=api_key, base_url=settings.api_base_url)

    log.info("Transcribing with %s at %s", settings.api_model, settings.api_base_url)
    transcript = Transcript(language=settings.language, model=settings.api_model, source="api")

    with tempfile.TemporaryDirectory(prefix="chopshop-stt-") as tmp:
        try:
            pieces = _split_audio(audio, CHUNK_S, Path(tmp))
        except ffmpeg.FFmpegError as exc:
            raise TranscriptionError(f"Could not split the audio for upload: {exc}") from exc

        for index, (piece, offset) in enumerate(pieces):
            if cancelled is not None and cancelled():
                raise TranscriptionError("Transcription cancelled.")
            try:
                response = client.audio.transcriptions.create(
                    file=piece,
                    model=settings.api_model,
                    response_format="verbose_json",
                    timestamp_granularities=["word", "segment"],
                    **({"language": settings.language} if settings.language else {}),
                )
            except Exception as exc:
                raise _provider_error(exc, settings) from exc

            _add_piece(transcript, response, offset)
            transcript.language = transcript.language or str(_field(response, "language", "") or "")
            if on_progress and index + 1 < len(pieces):
                on_progress((index + 1) / len(pieces))

    return _finish(transcript, on_progress)
