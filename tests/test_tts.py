"""TTS synthesis behaviour."""


def test_synth_chunk_retry_budget_outlasts_a_throttling_burst():
    """edge-tts answers NoAudioReceived while Microsoft is throttling. A long
    episode is hundreds of back-to-back requests, and ep. 299 (13k words, run
    straight after four other interviews) burned the whole six-attempt budget
    inside 45s — twice — losing the episode. The budget must span minutes."""
    import inspect

    from app import tts

    attempts = inspect.signature(tts._synth_chunk).parameters["attempts"].default
    backoffs = [min(5 * a, 60) for a in range(1, attempts)]
    assert attempts >= 9
    assert sum(backoffs) >= 240, f"only {sum(backoffs)}s across {attempts} attempts"


def test_synth_chunk_backoff_is_capped_so_a_dead_service_still_fails():
    """Retrying must not turn an outage into an unbounded hang."""
    import inspect

    from app import tts

    attempts = inspect.signature(tts._synth_chunk).parameters["attempts"].default
    assert sum(min(5 * a, 60) for a in range(1, attempts)) <= 900


def test_has_speech_accepts_ordinary_prose():
    from app.tts import has_speech
    assert has_speech("Hello there.")
    assert has_speech("2026 was a year.")
    assert has_speech("Bare ét ord")          # non-ASCII letters count


def test_has_speech_rejects_chunks_with_nothing_to_pronounce():
    """edge-tts answers NoAudioReceived for these and no amount of retrying
    helps — a stray '~~' cost ep. 299 three full re-renders."""
    from app.tts import has_speech
    for junk in ("~~", "", "   ", "---", "***", "  •  ", "…", "|  |  |"):
        assert not has_speech(junk), junk


def test_has_speech_needs_a_latin_letter_for_a_latin_script_voice():
    """An English or Danish voice answers NoAudioReceived for text with no
    Latin letter or digit, every time: a Japanese poem quoted in an ACX review
    (ep. 780) failed eleven retries twice. Mixed text is fine."""
    from app.tts import has_speech
    for foreign in ("わくらばにゆきあふみちをたのみしも", "源氏物語", "Ελληνικά", "Привет мир"):
        assert not has_speech(foreign, "en-AU-NatashaNeural"), foreign
        assert not has_speech(foreign, "da-DK-JeppeNeural"), foreign
    assert has_speech("The poem わくらばに reads well.", "en-US-AndrewNeural")
    assert has_speech("Æble på øen", "da-DK-JeppeNeural")
    assert has_speech("123", "en-US-AndrewNeural")
    # a voice for that script can say it
    assert has_speech("わくらばに", "ja-JP-NanamiNeural")
    assert has_speech("Привет", "ru-RU-DmitryNeural")


def test_scrub_light_strips_strikethrough_markers():
    from app.summarize import scrub_light
    assert scrub_light("~~struck out~~ but readable") == "struck out but readable"
    assert scrub_light("~~") == ""


def test_elevenlabs_failure_falls_back_to_the_episodes_own_voice():
    """A Danish source that hit an ElevenLabs error finished in a US English
    voice reading Danish, because the fallback was a hardcoded constant."""
    import asyncio
    from pathlib import Path

    from app import tts

    used = {}

    class _FakeComm:
        def __init__(self, text, voice):
            used["voice"] = voice

        async def save(self, path):
            Path(path).write_bytes(b"\xff\xfb\x00")

    async def _boom(text, voice_id):
        raise RuntimeError("eleven down")

    import types
    fake = types.SimpleNamespace(synth=_boom)
    import sys
    sys.modules["app.elevenlabs"] = fake
    old = tts.edge_tts.Communicate
    tts.edge_tts.Communicate = _FakeComm
    try:
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "x.mp3"
            asyncio.get_event_loop().run_until_complete(
                tts._synth_chunk("hej", "eleven:abc", out, fallback_voice="da-DK-JeppeNeural")
            )
    finally:
        tts.edge_tts.Communicate = old
        del sys.modules["app.elevenlabs"]
    assert used["voice"] == "da-DK-JeppeNeural"


def test_a_silent_block_does_not_open_a_zero_length_chapter():
    """A chapter was registered before synthesis, so a block whose text is all
    punctuation produced a chapter with end == start in the ID3 TOC."""
    import inspect

    from app import tts

    src = inspect.getsource(tts.synthesize_blocks)
    appended = src.index("chapters.append")
    guarded = src.index("if not has_speech(chunk")
    assert guarded < appended, "chapter must open only after a speakable chunk"


def _synth_with_failing_voice(monkeypatch, tmp_path, voice, bad_voices):
    """Run one chunk against a fake service that never answers for bad_voices.
    Returns the voices tried, in order."""
    import asyncio
    from pathlib import Path

    from app import tts

    tried = []

    class _FakeComm:
        def __init__(self, text, voice):
            self.voice = voice

        async def save(self, path):
            tried.append(self.voice)
            if self.voice in bad_voices:
                raise RuntimeError("No audio was received.")
            Path(path).write_bytes(b"\xff\xfb\x00")

    async def _no_wait(_seconds):
        return None

    monkeypatch.setattr(tts.edge_tts, "Communicate", _FakeComm)
    monkeypatch.setattr(tts.asyncio, "sleep", _no_wait)
    # Not asyncio.run: it clears the current loop, which older tests rely on.
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(
            tts._synth_chunk("Hello there.", voice, tmp_path / "x.mp3"))
    except RuntimeError:
        tried.append("RAISED")
    finally:
        loop.close()
    return tried


def test_a_failing_andrew_chunk_switches_to_his_stand_in(monkeypatch, tmp_path):
    """Ten episodes were lost in December 2026 because Andrew alone kept
    answering NoAudioReceived while other voices worked."""
    tried = _synth_with_failing_voice(
        monkeypatch, tmp_path, "en-US-AndrewNeural", {"en-US-AndrewNeural"})
    assert tried == ["en-US-AndrewNeural"] * 3 + ["en-US-AndrewMultilingualNeural"]


def test_a_voice_without_a_stand_in_keeps_its_full_retry_budget(monkeypatch, tmp_path):
    tried = _synth_with_failing_voice(
        monkeypatch, tmp_path, "en-US-BrianNeural", {"en-US-BrianNeural"})
    assert tried == ["en-US-BrianNeural"] * 11 + ["RAISED"]
