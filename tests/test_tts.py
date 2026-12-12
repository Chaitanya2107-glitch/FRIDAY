import asyncio
from types import SimpleNamespace

import numpy as np
import pytest

from services.voice import options, tts


@pytest.fixture
def speakers(monkeypatch):
    state = SimpleNamespace(opened=[], events=[], on_write=lambda count: None)
    monkeypatch.setattr(options, "can_speak", lambda **_: True)

    def open_stream(**kwargs):
        stream = SimpleNamespace(bytes=[])

        def write(data):
            stream.bytes.append(data)
            state.events.append("write")
            state.on_write(len(stream.bytes))

        stream.write = write
        stream.get_output_latency = lambda: .03
        stream.stop_stream = lambda: state.events.append("drain")
        stream.close = lambda: state.events.append("close")
        state.opened.append(stream)
        return stream

    monkeypatch.setattr("pyaudio.PyAudio", lambda: SimpleNamespace(
        open=open_stream, terminate=lambda: None, get_default_output_device_info=lambda: {"name": "Speakers"},
    ))
    monkeypatch.setattr(tts.render, "push", lambda *a: None)
    return state


def test_piper_starts_with_the_first_sentence_and_stops_during_a_frame(speakers, monkeypatch):
    speaker = tts.TextToSpeech()

    def chunks(*args):
        for sentence in range(3):
            speakers.events.append(f"sentence {sentence}")
            yield np.full(1600, .25, dtype=np.float32), 16000

    monkeypatch.setattr(speaker, "_chunks", chunks)
    speakers.on_write = lambda count: speaker.stop() if count == 2 else None
    speaker._speak_piper("One. Two. Three.", speaker.generation)
    assert speakers.events == ["sentence 0", "write", "write", "close"]
    assert all(len(block) == 320 * 4 for block in speakers.opened[0].bytes)


def test_piper_completes_and_drains_playback(speakers, monkeypatch):
    speaker = tts.TextToSpeech()
    monkeypatch.setattr(speaker, "_chunks", lambda *a: iter([(np.ones(320, np.float32), 16000)]))
    speaker._speak_piper("One.", speaker.generation)
    assert speakers.events == ["write", "drain", "close"]


def test_spoken_reply_uses_piper_and_quiet_turn_never_opens_the_audio_thread(monkeypatch):
    speaker, called = tts.TextToSpeech(), []
    monkeypatch.setattr(options, "can_speak", lambda **_: False)
    monkeypatch.setattr(speaker, "_speak_piper", lambda *a: called.append(a[0]))
    asyncio.run(speaker.speak("Quiet."))
    assert called == []
    monkeypatch.setattr(options, "can_speak", lambda **_: True)
    asyncio.run(speaker.speak("Friday is ready."))
    assert called == ["Friday is ready."]


def test_piper_voice_missing_is_reported():
    with pytest.raises(tts.TTSError, match="Install the Piper model"):
        tts.TextToSpeech()._get_piper()


def test_mood_adjustments_stay_bounded():
    for band in ("bright", "calm", "focused", "neutral", "unknown"):
        speed, pitch = tts.prosody({"emotion": {"band": band}})
        assert .94 <= speed <= 1.06 and .975 <= pitch <= 1.025
