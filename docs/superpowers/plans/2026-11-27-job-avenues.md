# Job Avenues Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let a clipping job finish through more than one route, cheapest first, with automatic fallback, and give the owner a tool to judge whether a route's clips are good enough.

**Architecture:** Two stages get ordered "avenues". Clip picking gets named providers (several OpenAI-compatible endpoints at once) wrapped in a fallback provider that moves to the next avenue when one fails. Transcription gets a hosted backend (any OpenAI-compatible speech endpoint) alongside local Whisper, tried in a configured order. With both hosted, a job needs no GPU: reframing and rendering already fall back to CPU. A `chopshop compare` command runs the same transcript through several avenues and writes a blind side-by-side report.

**Tech Stack:** Python 3.11, existing `openai` SDK (already a dependency), pydantic settings, Typer CLI, pytest.

**Spec:** `docs/superpowers/specs/2026-11-25-chop-shop-service-design.md`, sections "Cost per job" and "Update 2026-11-27". Not in this plan: the order queue, the owner-machine worker, the cloud GPU worker and the website backend; those need the self-serve site and get their own plan.

## Global Constraints

- The package is `chopshop`; `tests/test_naming.py` must keep passing.
- No new dependencies. Ruff line length 100. Python 3.11/3.12.
- An existing `config.json` with none of the new fields must load and behave exactly as before. Defaults keep today's behaviour: one provider, local Whisper.
- Tests never touch the network, never call Ollama and never start a job; fakes only.
- API keys are read only through `config.get_secret`; none is logged, printed or written to a report.
- Errors shown to the user follow the existing pattern: a message plus a `hint` saying what to do.

## Review Focus

1. A free hosted avenue hits its rate limit halfway through a job → the remaining transcript windows go to the next avenue and the job still returns clips.
2. An avenue is listed but its API key is not set → it is skipped with a logged warning, not a crash, and the job uses the next one.
3. Audio longer than one upload allows → it is split, and word timings in later pieces are shifted by the piece's start so they line up with the video.
4. Every avenue fails → one error that names each avenue and why it failed.
5. `highlight_chain` or `whisper.order` contains an unknown name → rejected when settings load, with the valid names in the message.

---

### Task 1: Named providers and a clip-picking fallback chain

**Files:**
- Modify: `backend/chopshop/config.py` (`ProviderSettings`, `Settings`), `backend/chopshop/providers/__init__.py`, `backend/chopshop/providers/base.py`, `backend/chopshop/pipeline/highlights.py:138`, `backend/chopshop/pipeline/runner.py:334-335`
- Create: `backend/chopshop/providers/fallback.py`
- Test: `tests/test_providers.py`, `tests/test_config.py`

**Interfaces:**
- Produces: `ProviderSettings.kind: str = ""` — which adapter class to use; empty means "same as the entry's key". So `providers["groq"] = ProviderSettings(kind="openai", model=..., base_url="https://api.groq.com/openai/v1")` is a second OpenAI-compatible provider whose key is the secret named `groq`.
- Produces: `Settings.highlight_chain: list[str] = []` — avenue names, cheapest first. `Settings.active_provider` becomes `str`.
- Produces: `LLMProvider.is_local -> bool` property (true for the Ollama adapter).
- Produces: `FallbackProvider(providers: list[LLMProvider])` in `providers/fallback.py`, an `LLMProvider`.
- Produces: `build_chain(settings: Settings | None = None, first: str | None = None) -> LLMProvider` in `providers/__init__.py`, exported.

- [ ] **Step 1: Write the failing tests** (fake `LLMProvider` subclasses; no network)

```python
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
    # chain = ["groq", "ollama"]; no CHOPSHOP_GROQ_KEY set
    provider = build_chain(settings_with_chain)
    assert provider.name == "ollama"

def test_named_provider_uses_its_kind_and_own_secret(settings_with_chain, monkeypatch):
    monkeypatch.setenv("CHOPSHOP_GROQ_KEY", "k")
    provider = build_provider("groq", settings_with_chain)
    assert isinstance(provider, OpenAIProvider) and provider.api_key == "k"

def test_job_provider_overrides_the_chain(settings_with_chain):
    assert build_chain(settings_with_chain, first="ollama").name == "ollama"

def test_unknown_chain_name_is_rejected_on_load():
    with pytest.raises(ValidationError, match="groq"):
        Settings(highlight_chain=["nope"], providers={"groq": ProviderSettings(kind="openai")})

def test_old_config_without_new_fields_is_unchanged():
    assert Settings().highlight_chain == [] and Settings().provider("openai").kind == ""
```

- [ ] **Step 2: Run** `pytest tests/test_providers.py tests/test_config.py -v` — expected: FAIL, `FallbackProvider` not defined.
- [ ] **Step 3: Implement.**
  - `build_provider` resolves the adapter with `PROVIDERS[settings.kind or key]` and reads the secret named by the entry's key.
  - `build_chain`: names are `[first]` when `first` is given, else `settings.highlight_chain or [settings.active_provider]`. Entries whose adapter needs a key that is not set are skipped with `log.warning`. One usable entry returns that provider itself; several return a `FallbackProvider`; none raises `ProviderError` naming every skipped entry.
  - `FallbackProvider.detect_highlights` tries avenues in order, skipping dropped ones. A `ProviderError` counts a strike and falls through to the next avenue for that window; `MAX_STRIKES = 2` strikes in a row drops the avenue for the rest of this instance's life; a success resets its strikes. `name` and `model` report the first avenue not dropped. `is_local` is true if any avenue is local. `health_check` returns the first healthy avenue's status.
  - `highlights.detect` uses `provider.is_local` in place of the name comparison at line 138.
  - `runner._stage_highlights` calls `build_chain(self.settings, first=self.job.provider or None)`.
  - Find every other use of `ProviderName` and `build_provider` (grep `backend/` and `frontend/src/api.ts`) and keep them working: the API and Settings UI may keep listing the four built-in names.
- [ ] **Step 4: Run** the two test files, then the fast suite once (`pytest -m "not slow and not e2e and not golden" -q`) — expected: PASS.
- [ ] **Step 5: Commit** `feat: clip-picking avenues with automatic fallback`.

### Task 2: Hosted transcription avenue

**Files:**
- Create: `backend/chopshop/pipeline/transcribe_api.py`
- Modify: `backend/chopshop/config.py` (`WhisperSettings`, the list of settable secrets), `backend/chopshop/pipeline/transcribe.py`, `backend/chopshop/pipeline/runner.py:273-287`, `backend/chopshop/cli.py` (the `config set-secret` help text)
- Test: `tests/test_transcribe_api.py`

**Interfaces:**
- Produces: `WhisperSettings.order: list[Literal["local", "api"]] = ["local"]`, `WhisperSettings.api_base_url: str = "https://api.groq.com/openai/v1"`, `WhisperSettings.api_model: str = "whisper-large-v3-turbo"`.
- Produces: secret name `TRANSCRIPTION_KEY = "transcription"` in `config.py` (env `CHOPSHOP_TRANSCRIPTION_KEY`).
- Produces: `transcribe_api(audio: Path, settings: WhisperSettings, *, api_key: str | None, duration_s: float | None = None, on_progress: Callable[[float], None] | None = None, cancelled: Callable[[], bool] | None = None, client: Any = None) -> Transcript` in `transcribe_api.py`.
- Produces: `transcribe_any(audio, settings, *, api_key, duration_s=None, on_progress=None, cancelled=None) -> Transcript` in `transcribe.py`: tries `settings.order` in turn.

- [ ] **Step 1: Check the endpoint contract.** Read the current documentation for the OpenAI-compatible `audio/transcriptions` endpoint (OpenAI's and Groq's) and confirm how word-level timestamps are requested and returned (`response_format="verbose_json"`, `timestamp_granularities`). Record what you found in the report. If the two differ, support what both accept.
- [ ] **Step 2: Write the failing tests** (a fake `client` object and a monkeypatched `_split_audio`; no network, no ffmpeg)

```python
def test_words_in_later_pieces_are_shifted(tmp_path, monkeypatch):
    monkeypatch.setattr(transcribe_api, "_split_audio",
                        lambda audio, chunk_s, out: [(tmp_path / "a.flac", 0.0), (tmp_path / "b.flac", 600.0)])
    client = FakeClient(words=[("hello", 1.0, 1.4), ("there.", 1.5, 2.0)])
    t = transcribe_api.transcribe_api(tmp_path / "x.wav", WhisperSettings(), api_key="k", client=client)
    assert [w.start for w in t.words] == [1.0, 1.5, 601.0, 601.5]
    assert t.source == "api" and t.model == "whisper-large-v3-turbo"
    assert t.segments and t.segments[-1].last_word == 3

def test_missing_key_says_how_to_set_it(tmp_path):
    with pytest.raises(TranscriptionError) as err:
        transcribe_api.transcribe_api(tmp_path / "x.wav", WhisperSettings(), api_key=None)
    assert "chopshop config set-secret transcription" in err.value.hint

def test_progress_reaches_one_and_cancel_stops_between_pieces(...): ...

def test_order_falls_back_to_the_next_backend(monkeypatch, tmp_path):
    monkeypatch.setattr(transcribe, "transcribe", boom)            # local fails
    monkeypatch.setattr(transcribe_api, "transcribe_api", lambda *a, **k: Transcript(source="api"))
    t = transcribe.transcribe_any(tmp_path / "x.wav", WhisperSettings(order=["local", "api"]), api_key="k")
    assert t.source == "api"

def test_every_backend_failing_names_each(monkeypatch, tmp_path): ...  # message contains "local" and "api"

def test_unknown_backend_is_rejected_on_load():
    with pytest.raises(ValidationError):
        WhisperSettings(order=["cloud"])
```

- [ ] **Step 3: Run** `pytest tests/test_transcribe_api.py -v` — expected: FAIL, module not found.
- [ ] **Step 4: Implement.**
  - `_split_audio(audio, chunk_s, out_dir) -> list[tuple[Path, float]]` cuts 16 kHz mono FLAC pieces of `CHUNK_S = 600` seconds with the project's existing ffmpeg helper, returning each piece with its start time. Mark it `# ponytail: fixed 10-minute cuts can split a word; cut on the silence map if boundary words come out wrong`.
  - `transcribe_api` builds the `openai` client from `api_base_url` and the key unless `client` is passed, sends each piece, shifts word and segment times by the piece's start, checks `cancelled` between pieces, reports progress as pieces finish, and assembles a `Transcript` the same way the local path does (reuse or extract its helper; do not duplicate the segment-building logic). Provider failures become `TranscriptionError` with a hint.
  - `transcribe_any` tries each backend in `settings.order`; on `TranscriptionError` it logs and tries the next; if all fail it raises one `TranscriptionError` naming each backend and its error.
  - `runner._stage_transcribe` calls `transcribe_any`, passing `get_secret(TRANSCRIPTION_KEY, self.settings)`; its first progress message names the backend being used. Diarization stays as it is.
  - `chopshop config set-secret transcription` works and is listed in the command's help.
- [ ] **Step 5: Run** the test file and the fast suite once — expected: PASS.
- [ ] **Step 6: Commit** `feat: hosted transcription avenue with local fallback`.

### Task 3: `chopshop compare` — judge an avenue's clips

**Files:**
- Create: `backend/chopshop/pipeline/compare.py`
- Modify: `backend/chopshop/cli.py` (new command), `README.md` (a short "Avenues" section: the two settings, the three secrets, and the compare command)
- Test: `tests/test_compare.py`

**Interfaces:**
- Consumes: `build_provider(name, settings)`, `detection_config(settings)`, `highlights.detect(...)` from Task 1's tree.
- Produces: `AvenueResult` dataclass `(name: str, model: str, clips: list[Clip], seconds: float, error: str | None)`; `async def run_avenues(transcript: Transcript, names: list[str], settings: Settings) -> list[AvenueResult]`; `def render_report(results: list[AvenueResult], transcript: Transcript, *, blind: bool, seed: int | None = None) -> tuple[str, str]` returning `(report_markdown, key_text)`.
- Produces: CLI `chopshop compare TARGET --providers a,b[,c] [--blind/--no-blind] [--out PATH]`. `TARGET` is a job id or a path to a `transcript.json`. Default `--blind`, default out `compare-<target>.md` in the current directory; the key goes to the same path with `.key.txt` appended.

- [ ] **Step 1: Write the failing tests** (monkeypatch `build_provider` to return fakes)

```python
async def test_each_avenue_runs_on_the_same_transcript(transcript, settings, fakes):
    results = await compare.run_avenues(transcript, ["a", "b"], settings)
    assert [r.name for r in results] == ["a", "b"] and all(r.clips for r in results)

async def test_a_failing_avenue_is_reported_not_raised(transcript, settings, fakes):
    results = await compare.run_avenues(transcript, ["a", "broken"], settings)
    assert results[1].error and not results[1].clips

def test_blind_report_hides_names_and_key_reveals_them(results, transcript):
    report, key = compare.render_report(results, transcript, blind=True, seed=1)
    assert "Avenue A" in report and "groq" not in report and "ollama" not in report
    assert "groq" in key and "ollama" in key

def test_report_shows_time_range_title_and_spoken_text(results, transcript):
    report, _ = compare.render_report(results, transcript, blind=False)
    assert "0:12" in report and results[0].clips[0].title in report

def test_no_secret_reaches_the_report(results, transcript, monkeypatch): ...
```

- [ ] **Step 2: Run** `pytest tests/test_compare.py -v` — expected: FAIL, module not found.
- [ ] **Step 3: Implement.** `run_avenues` runs avenues one after another (not in parallel, so a local model is not starved), timing each and catching `ProviderError`/`HighlightError` into `error`. It writes nothing to the database. `render_report` lists, per avenue, each clip's rank, start–end as clock times, length, score, title, hook and the first 240 characters of its spoken text, then a summary table (clips returned, seconds taken, error). With `blind`, avenues are shuffled with `seed` and labelled "Avenue A", "Avenue B", and the mapping goes only in the key text. The CLI resolves `TARGET` to a transcript, runs the avenues, writes both files and prints their paths.
- [ ] **Step 4: Run** the test file and the fast suite once; run `ruff check backend tests` — expected: PASS, clean.
- [ ] **Step 5: Commit** `feat: chopshop compare for judging clip-picking avenues`.
