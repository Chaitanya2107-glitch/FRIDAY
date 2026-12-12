"""Replay public recorded speech through the Windows voice signal path."""

from datetime import datetime
import os
from pathlib import Path

import av
import numpy as np
import pytest

from core.config import config
from services.voice import options, speaker
from services.voice.audio import BargeIn, SAMPLE_RATE
from services.voice.recorder import CHUNK_SAMPLES, Recorder, RecorderError, _open_microphone, _speech_segments

FIXTURES = Path(__file__).parent / "fixtures" / "voice"


def recording(pattern):
    with av.open(str(next(FIXTURES.glob(pattern)))) as file:
        return np.concatenate([frame.to_ndarray().reshape(-1) for frame in file.decode(audio=0)]).astype(np.float32) / 32768


@pytest.mark.parametrize("delay_ms", (20, 40, 60))
def test_echo_only_never_interrupts_and_real_voice_interrupts_in_time(delay_ms):
    pytest.importorskip("pywebrtc_audio")
    playback, user = recording("7850*-0000.flac"), recording("3000*-0000.flac")

    class Reference:
        def read(self, start, size):
            offset = round(start * SAMPLE_RATE)
            return playback[offset:offset + size], False

    delay = delay_ms * SAMPLE_RATE // 1000
    echo = .52 * np.pad(playback, (delay, 0))[:len(playback)]
    echo += .11 * np.pad(playback, (delay + 240, 0))[:len(playback)]
    echo = echo[:5 * SAMPLE_RATE]
    onset = int(1.5 * SAMPLE_RATE)
    mixed = echo.copy()
    mixed[onset:onset + 12000] += .95 * user[5632:17632]

    def first(audio):
        barge = BargeIn(lambda frame: _speech_segments(frame, minimum=160), Reference())
        for at in range(0, len(audio), CHUNK_SAMPLES):
            end = (at + CHUNK_SAMPLES) / SAMPLE_RATE
            if barge.feed(audio[at:at + CHUNK_SAMPLES], end=end)[1]:
                return end
        return None

    assert first(echo) is None
    assert .25 <= first(mixed) - onset / SAMPLE_RATE <= .45


def test_silero_waits_for_the_end_of_a_recorded_utterance():
    spoken = recording("3000*-0000.flac")
    end = _speech_segments(spoken)[-1][1] / SAMPLE_RATE
    audio = np.pad(spoken, (0, 2 * SAMPLE_RATE))
    cursor = 0

    def read():
        nonlocal cursor
        frame = audio[cursor:cursor + CHUNK_SAMPLES]
        cursor += CHUNK_SAMPLES
        assert len(frame) == CHUNK_SAMPLES
        return frame

    captured = Recorder()._capture(read)
    assert .44 <= len(captured) / SAMPLE_RATE - end <= .85


def test_ecapa_accepts_a_second_recording_and_rejects_another_speaker(monkeypatch, tmp_path):
    model = os.environ.get("FRIDAY_ECAPA_FIXTURE_MODEL")
    if not model:
        pytest.skip("Set FRIDAY_ECAPA_FIXTURE_MODEL to the local ECAPA model.")
    monkeypatch.setattr(speaker, "model_path", lambda: Path(model))
    monkeypatch.setattr(config, "MEMORY_DIR", tmp_path)
    from services.settings_store import save

    enrolled = speaker.embedding(recording("7850*-0000.flac"))
    save(speaker.profile_path(), enrolled.tolist())
    options.save(verify_speaker=True)
    assert speaker.match_score(recording("7850*-0002.flac")) >= speaker.THRESHOLD
    assert speaker.match_score(recording("3000*-0000.flac")) < speaker.THRESHOLD
    speaker.delete()
    assert not speaker.profile_path().exists()


@pytest.mark.parametrize("state", [
    {"quiet": True}, {"focus": True}, {"rhythm": {"phase": "asleep"}},
    {"presence": {"state": "in_class", "confidence": .8}},
])
def test_quiet_state_uses_cards_unless_urgent(state, monkeypatch, tmp_path):
    monkeypatch.setattr(config, "MEMORY_DIR", tmp_path)
    assert not options.can_speak(present=state)
    assert options.can_speak(present=state, urgent=True)
    options.save(muted=True)
    assert not options.can_speak(present=state, urgent=True)


def test_class_window_is_quiet_without_phone_signals(monkeypatch, tmp_path):
    from services import schedule_adapter

    monkeypatch.setattr(config, "MEMORY_DIR", tmp_path)
    now = datetime(2026, 11, 24, 13, 30)
    item = schedule_adapter.ScheduleItem("class", "Course", start=now.replace(hour=13), end=now.replace(hour=14))
    monkeypatch.setattr(schedule_adapter, "classes_on", lambda day: [item])
    assert not options.can_speak(present={}, now=now)
    assert options.can_speak(present={}, now=now.replace(hour=14))


def test_microphone_off_never_opens_hardware(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "MEMORY_DIR", tmp_path)
    options.save(microphone=False)
    monkeypatch.setattr("pyaudio.PyAudio", lambda: pytest.fail("The disabled microphone opened"))
    with pytest.raises(RecorderError, match="microphone is off"):
        with _open_microphone():
            pytest.fail("Read from the disabled microphone")
