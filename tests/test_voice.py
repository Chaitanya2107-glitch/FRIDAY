import asyncio
import time
from contextlib import contextmanager
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi.testclient import TestClient

from core.config import config
from interfaces.api.app import create_app
from interfaces.api.routes import voice as voice_route
from services.automation import actions, intent
from services.voice import recorder as recorder_module
from services.voice import stt as stt_module
from services.voice.recorder import Recorder, RecorderError

SR = recorder_module.SAMPLE_RATE
CHUNK = recorder_module.CHUNK_SAMPLES
LOCAL = "http://127.0.0.1:8000"


# ── Recorder ──────────────────────────────────────────────────────────────────

@pytest.fixture
def fake_mic(monkeypatch):
    """
    A microphone that never runs out, and a stand-in for the speech detector:
    set `speech = (start_s, end_s)` for when the user is talking, relative to
    the start of the recording. `on_read(n)` runs as chunk n is read.
    """
    state = SimpleNamespace(chunks_read=0, speech=None, on_read=None)

    @contextmanager
    def open_microphone():
        def read_chunk():
            state.chunks_read += 1
            if state.on_read:
                state.on_read(state.chunks_read)
            return np.zeros(CHUNK, dtype=np.float32)
        yield read_chunk

    def speech_segments(window):
        if state.speech is None:
            return []
        window_end = state.chunks_read * CHUNK
        window_start = window_end - len(window)
        start = max(int(state.speech[0] * SR), window_start)
        end = min(int(state.speech[1] * SR), window_end)
        return [(start - window_start, end - window_start)] if start < end else []

    monkeypatch.setattr(recorder_module, "_open_microphone", open_microphone)
    monkeypatch.setattr(recorder_module, "_speech_segments", speech_segments)
    monkeypatch.setattr(recorder_module, "_beep", lambda tone: None)
    return state


def seconds(audio):
    return len(audio) / SR


def test_stops_once_the_speaker_goes_quiet(fake_mic):
    fake_mic.speech = (0.5, 2.0)
    audio = Recorder().record()
    quiet_from = 2.0 + recorder_module.SILENCE_SECONDS
    assert quiet_from <= seconds(audio) <= quiet_from + 0.4


def test_keeps_listening_while_the_speaker_talks(fake_mic):
    fake_mic.speech = (0.3, 6.0)
    assert seconds(Recorder().record()) >= 6.0 + recorder_module.SILENCE_SECONDS


def test_pressing_the_hotkey_again_stops_immediately(fake_mic):
    recorder = Recorder()
    fake_mic.speech = (0.0, 999)  # still talking
    fake_mic.on_read = lambda n: n == 10 and recorder.stop()
    assert len(recorder.record()) == 10 * CHUNK


def test_gives_up_when_nothing_is_said(fake_mic):
    assert seconds(Recorder().record()) == pytest.approx(recorder_module.NO_SPEECH_SECONDS, abs=0.35)


def test_time_limit_stops_a_very_long_recording(fake_mic, monkeypatch):
    monkeypatch.setattr(recorder_module, "MAX_SECONDS", 2)
    fake_mic.speech = (0.0, 999)
    assert len(Recorder().record()) == 2 * SR


def test_second_listen_while_listening_is_refused(fake_mic):
    recorder = Recorder()

    def listen_again(n):
        if n == 1:
            with pytest.raises(RecorderError, match="already listening"):
                recorder.record()
            recorder.stop()
    fake_mic.on_read = listen_again

    recorder.record()
    assert not recorder.is_recording


def test_stop_when_not_listening_does_nothing():
    assert Recorder().stop() is False


# ── Speech-to-text ────────────────────────────────────────────────────────────

class FakeWhisperModel:
    fail_on_gpu = False
    devices = []

    def __init__(self, name, device, compute_type, *, local_files_only, cpu_threads):
        assert local_files_only and cpu_threads > 0
        if device == "cuda" and FakeWhisperModel.fail_on_gpu:
            raise RuntimeError("cuDNN not found")
        FakeWhisperModel.devices.append((device, compute_type))

    def transcribe(self, audio, language, **options):
        return iter([SimpleNamespace(text=" Remind me"), SimpleNamespace(text=" to stretch. ")]), None


def no_parakeet():
    raise RuntimeError("no model")


@pytest.fixture
def fake_whisper(monkeypatch):
    """Use a cached Whisper stand-in without loading a model or downloading anything."""
    FakeWhisperModel.fail_on_gpu, FakeWhisperModel.devices = False, []
    monkeypatch.setattr(stt_module, "_load_parakeet", no_parakeet)
    monkeypatch.setattr("faster_whisper.WhisperModel", FakeWhisperModel)
    monkeypatch.setattr(config, "VOICE_STT_ENGINE", "faster-whisper")
    monkeypatch.setattr("ctranslate2.get_cuda_device_count", lambda: 1)
    return FakeWhisperModel


def test_parakeet_can_be_selected(fake_whisper, monkeypatch):
    monkeypatch.setattr(config, "VOICE_STT_ENGINE", "parakeet")
    monkeypatch.setattr(stt_module, "_load_parakeet", lambda: lambda audio: " Hey Friday, work mode. ")
    speech = stt_module.SpeechToText()
    assert speech.transcribe(np.zeros(SR, dtype=np.float32)) == "Hey Friday, work mode."
    assert fake_whisper.devices == []


def test_transcribe_joins_segments_and_loads_on_gpu(fake_whisper):
    speech = stt_module.SpeechToText()
    assert speech.transcribe(np.zeros(SR, dtype=np.float32)) == "Remind me to stretch."
    assert fake_whisper.devices == [("cuda", "float16")]


def test_falls_back_to_cpu_when_the_gpu_fails(fake_whisper):
    fake_whisper.fail_on_gpu = True
    speech = stt_module.SpeechToText()
    speech.load()
    assert fake_whisper.devices == [("cpu", "int8")]


def test_whisper_warmup_catches_missing_cuda_libraries(fake_whisper, monkeypatch):
    class DelayedGpuFailure(fake_whisper):
        def __init__(self, name, device, compute_type, **kwargs):
            super().__init__(name, device, compute_type, **kwargs)
            self.device = device

        def transcribe(self, audio, language, **options):
            if self.device == "cuda" and not options["vad_filter"]:
                raise RuntimeError("CUDA library missing")
            return super().transcribe(audio, language, **options)

    monkeypatch.setattr("faster_whisper.WhisperModel", DelayedGpuFailure)
    speech = stt_module.SpeechToText()
    speech.load()
    assert speech.ready and fake_whisper.devices == [("cuda", "float16"), ("cpu", "int8")]


# ── Voice route: background speech ────────────────────────────────────────────

def test_reply_is_not_held_up_by_speech(monkeypatch):
    order = []

    async def slow_speak(text, cache=False, expected_generation=None):
        await asyncio.sleep(0.05)
        order.append(f"spoke: {text}")
    monkeypatch.setattr(voice_route.tts, "speak", slow_speak)

    async def handle_request():
        voice_route._speak_in_background("hello")
        order.append("replied")
        await asyncio.sleep(0.1)

    asyncio.run(handle_request())
    assert order == ["replied", "spoke: hello"]


def test_speech_failures_are_logged_not_raised(monkeypatch):
    async def broken_speak(text, cache=False, expected_generation=None):
        raise RuntimeError("no audio device")
    monkeypatch.setattr(voice_route.tts, "speak", broken_speak)

    async def handle_request():
        voice_route._speak_in_background("hello")
        await asyncio.sleep(0.05)

    asyncio.run(handle_request())


def test_waits_until_friday_has_finished_speaking():
    voice_route._listen_cancelled.clear()
    order = []

    async def scenario():
        async def speech():
            await asyncio.sleep(0.15)
            order.append("finished speaking")
        task = asyncio.create_task(speech())
        voice_route._speech_tasks.add(task)
        task.add_done_callback(voice_route._speech_tasks.discard)

        assert await voice_route._wait_until_done_speaking() is True
        order.append("listening")

    asyncio.run(scenario())
    assert order == ["finished speaking", "listening"]


def test_cancelling_ends_the_wait_early():
    voice_route._listen_cancelled.clear()

    async def scenario():
        async def long_speech():
            await asyncio.sleep(5)
        task = asyncio.create_task(long_speech())
        voice_route._speech_tasks.add(task)
        asyncio.get_running_loop().call_later(0.15, voice_route._listen_cancelled.set)

        started = time.perf_counter()
        result = await voice_route._wait_until_done_speaking()
        waited = time.perf_counter() - started
        task.cancel()
        voice_route._speech_tasks.discard(task)
        return result, waited

    result, waited = asyncio.run(scenario())
    voice_route._listen_cancelled.clear()
    assert result is False and waited < 1


# ── Voice route: requests ─────────────────────────────────────────────────────

@pytest.fixture
def voice_api(monkeypatch):
    state = SimpleNamespace(heard="tell me a fun fact", spoken=[], events=[], not_cancelled=True)
    monkeypatch.setattr(voice_route, "record_command", lambda: state.events.append("record") or (state.heard, None))
    monkeypatch.setattr(config, "OLLAMA_BASE_URL", "http://127.0.0.1:11434")
    monkeypatch.setattr(config, "AI_ASSIST_ONLY", False)
    monkeypatch.setattr(voice_route.options, "can_speak", lambda **_: True)
    monkeypatch.setattr(voice_route.tts, "stop", lambda: state.events.append("stop speech"))

    async def wait_until_done_speaking():
        state.events.append("waited for speech")
        return state.not_cancelled
    monkeypatch.setattr(voice_route, "_wait_until_done_speaking", wait_until_done_speaking)

    monkeypatch.setattr(
        voice_route, "_speak_in_background", lambda text, cache=False, **_: state.spoken.append((text, cache))
    )
    monkeypatch.setattr(voice_route, "_memory", SimpleNamespace(
        get_recent_history=lambda: [], save_message=lambda role, content: None,
    ))

    async def stream(messages, system_prompt, max_tokens):
        for piece in ("Octopuses have ", "three hearts. They also ", "have blue blood."):
            state.events.append(f"streamed {piece!r}")
            yield piece

    async def complete(messages, system_prompt, max_tokens):
        return SimpleNamespace(content="Octopuses have three hearts. They also have blue blood.",
                               provider="ollama", model="m", tokens_used=9)
    monkeypatch.setattr(
        "providers.failover.get_provider",
        lambda name: SimpleNamespace(stream=stream, complete=complete, get_model_name=lambda: "m"),
    )

    state.client = TestClient(create_app(), base_url=LOCAL)
    return state


def test_listening_starts_by_stopping_friday_mid_sentence(voice_api):
    voice_api.client.post("/api/v1/voice", json={})
    assert voice_api.events[:2] == ["stop speech", "record"]


def test_answer_listen_waits_for_friday_to_finish_asking(voice_api):
    voice_api.client.post("/api/v1/voice", json={"after_speech": True})
    assert voice_api.events[:2] == ["waited for speech", "record"]


def test_answer_listen_cancelled_while_waiting_never_records(voice_api):
    voice_api.not_cancelled = False
    resp = voice_api.client.post("/api/v1/voice", json={"after_speech": True})
    assert resp.status_code == 409
    assert "record" not in voice_api.events


@pytest.mark.parametrize("command", ["youtube an example topic", "play album Kind of Blue"])
def test_voice_keeps_search_terms_out_of_media_services(voice_api, monkeypatch, command):
    def forbidden(*args):
        pytest.fail("A voice transcript reached an external media search.")

    monkeypatch.setattr(actions.system, "open_url", forbidden)
    monkeypatch.setattr(actions, "_play_collection", forbidden)
    voice_api.heard = command
    response = voice_api.client.post("/api/v1/voice", json={"speak": False})
    assert response.status_code == 200
    assert response.json()["action_success"] is False
    assert "Type those details" in response.json()["response"]


def test_voice_model_reply_is_returned_for_review(voice_api):
    body = voice_api.client.post("/api/v1/voice", json={}).json()
    assert (body["transcription"], body["response"]) == (
        "tell me a fun fact", "Octopuses have three hearts. They also have blue blood."
    )
    assert body["allow_speech"] is False
    assert voice_api.spoken == []


def test_unapproved_first_sentence_never_starts_playback(voice_api, monkeypatch):
    monkeypatch.setattr(
        voice_route, "_speak_in_background",
        lambda text, cache=False: voice_api.events.append(f"spoke {text!r}"),
    )
    voice_api.client.post("/api/v1/voice", json={})
    assert voice_api.events == ["stop speech", "record"]


def test_cutting_off_playback_during_model_work_preserves_silent_review(voice_api, monkeypatch):
    saved = []
    text = "Octopuses have three hearts. They also have blue blood."

    async def proposed(*args, **kwargs):
        voice_route.tts.stop()
        return SimpleNamespace(content=text, provider="openrouter", model="m", tokens_used=9)

    monkeypatch.setattr(voice_route, "complete_with_failover", proposed)
    monkeypatch.setattr(voice_route._memory, "save_message", lambda role, content: saved.append((role, content)))

    body = voice_api.client.post("/api/v1/voice", json={}).json()

    assert body["response"] == text and body["allow_speech"] is False
    assert saved == []
    assert voice_api.events == ["stop speech", "record", "stop speech"]
    assert voice_api.spoken == []


def test_nothing_is_streamed_or_spoken_when_speech_is_off(voice_api):
    body = voice_api.client.post("/api/v1/voice", json={"speak": False}).json()
    assert body["response"] == "Octopuses have three hearts. They also have blue blood."
    assert voice_api.spoken == []
    assert not any(event.startswith("streamed") for event in voice_api.events)


def test_voice_command_confirmation_is_spoken_with_caching(voice_api, monkeypatch):
    voice_api.heard = "set volume to 40"
    monkeypatch.setattr(intent.system, "set_volume", lambda level: f"Volume set to {level}%.")

    body = voice_api.client.post("/api/v1/voice", json={}).json()

    assert (body["action"], body["response"], body["awaiting_reply"]) == ("system", "Volume set to 40%.", False)
    assert voice_api.spoken == [("Volume set to 40%.", True)]


def test_quiet_voice_command_returns_its_card_without_scheduling_speech(voice_api, monkeypatch):
    voice_api.heard = "set volume to 40"
    monkeypatch.setattr(intent.system, "set_volume", lambda level: f"Volume set to {level}%.")
    monkeypatch.setattr(voice_route.options, "can_speak", lambda **_: False)

    body = voice_api.client.post("/api/v1/voice", json={}).json()
    assert body["response"] == "Volume set to 40%." and body["allow_speech"] is False
    assert voice_api.spoken == []


def test_voice_web_query_stays_local(voice_api, monkeypatch):
    voice_api.heard = "Look up Blue Lagoon."
    monkeypatch.setattr("services.search.web_search._search", lambda *a: pytest.fail("A transcript reached web search"))
    body = voice_api.client.post("/api/v1/voice", json={}).json()
    assert body["response"] == voice_route.VOICE_SEARCH_REPLY
    assert body["transcription"] == ""


def test_push_to_talk_reply_can_yield_to_a_spoken_follow_up(voice_api, monkeypatch):
    import threading

    captured = SimpleNamespace(identifier="captured-reply", interrupted=True, text="What time is it?",
                               score=None, cancelled=threading.Event(), reply_finished=threading.Event())
    monitor = SimpleNamespace(stop=lambda: None, start=lambda **kw: captured,
                              take=lambda identifier: captured if identifier == captured.identifier else None)
    monkeypatch.setattr(voice_route, "conversation_input", monitor)
    voice_api.heard = "What day is it?"
    initial = voice_api.client.post("/api/v1/voice", json={"monitor_playback": True})
    assert initial.json()["follow_up"] == captured.identifier
    assert voice_api.client.post("/api/v1/voice/follow-up?identifier=stale", json={}).json() is None
    heard = voice_api.client.post(f"/api/v1/voice/follow-up?identifier={captured.identifier}", json={}).json()
    assert heard["transcription"] == captured.text and heard["provider"] == "local"


def test_voice_settings_validate_and_persist_before_capture(voice_api):
    path = "/api/v1/customization/voice"
    prefs = voice_api.client.get(path).json()
    assert prefs["verify_speaker"] is False and "A recording can fool" in prefs["speaker_warning"]
    assert voice_api.client.put(path, json={"sensitivity": .01}).status_code == 422
    assert voice_api.client.put(path, json={"voice": "../outside"}).status_code == 400
    changed = voice_api.client.put(path, json={"microphone": False, "sensitivity": .65, "cooldown": 4.}).json()
    assert (changed["microphone"], changed["sensitivity"], changed["cooldown"]) == (False, .65, 4.)
    assert voice_api.client.get(path).json()["microphone"] is False


def test_voice_reply_says_when_friday_is_waiting_for_an_answer(voice_api, monkeypatch):
    voice_api.heard = "set volume to 40"
    monkeypatch.setattr(intent.system, "set_volume", lambda level: "Set it to 40%? Reply yes or no.")
    monkeypatch.setattr(voice_route, "is_awaiting_confirmation", lambda: True)

    assert voice_api.client.post("/api/v1/voice", json={}).json()["awaiting_reply"] is True


def test_private_replies_are_never_cached(voice_api, monkeypatch):
    voice_api.heard = "read my clipboard"
    monkeypatch.setattr(intent.system, "read_clipboard", lambda: "Your clipboard says: hunter2")

    voice_api.client.post("/api/v1/voice", json={})

    assert voice_api.spoken == [("Your clipboard says: hunter2", False)]


def test_speak_false_stays_silent(voice_api):
    voice_api.client.post("/api/v1/voice", json={"speak": False})
    assert voice_api.spoken == []


def test_no_speech_is_reported(voice_api):
    voice_api.heard = ""
    resp = voice_api.client.post("/api/v1/voice", json={})
    assert resp.status_code == 422
    assert resp.json()["message"] == "No speech detected. Please try again."


def test_stop_endpoint_stops_listening_and_speech(voice_api, monkeypatch):
    monkeypatch.setattr(voice_route.recorder, "stop", lambda: True)

    assert voice_api.client.post("/api/v1/voice/stop").json() == {"stopped": True}

    assert voice_api.events == ["stop speech"]
    assert voice_route._listen_cancelled.is_set()
    voice_route._listen_cancelled.clear()


def test_lets_talk_and_bye_start_and_end_conversation_mode(voice_api):
    voice_api.heard = "Let's talk."
    started = voice_api.client.post("/api/v1/voice", json={"speak": False}).json()
    assert started["conversation"] == "start" and started["response"] == "Voice channel open, Boss."
    voice_api.heard = "Okay, bye Friday!"
    assert voice_api.client.post("/api/v1/voice", json={"speak": False}).json()["conversation"] == "end"
    voice_api.heard = "let's talk about my exam"
    assert voice_api.client.post("/api/v1/voice", json={"speak": False}).json()["conversation"] is None
