import json
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi.testclient import TestClient

from interfaces.api.app import create_app
from interfaces.api.routes import voice as voice_route
from services.automation import intent
from services.voice import wake
from services.voice.recorder import CHUNK_SAMPLES
from services.voice.wake import Wake, WakeListener, WakeTimeout, match_wake

LOCAL = "http://127.0.0.1:8000"


# ── Wake phrases ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("heard, command", [
    ("Hey Friday, work mode.", "work mode."),
    ("Hey, Friday. What's the weather?", "What's the weather?"),
    ("hey friday", ""),
    ("Okay Friday brief me", "brief me"),
    ("Hi Fri day, mute", "mute"),
    ("Hey Friday!", ""),
    ("K Friday, work mode.", "work mode."),  # Parakeet hearing a quick "hey"
    ("See you on Friday.", None),        # the wake phrase has to come first
    ("Friday night we're going out", None),
    ("Hey Fridays are the best", None),
    ("they friday", None),
    ("", None),
])
def test_match_wake(heard, command):
    assert match_wake(heard) == command


# ── Keyword standby and handoff ────────────────────────────────────────────────

def test_only_a_keyword_hit_starts_command_capture(monkeypatch):
    from services.voice.stt import stt

    listener = WakeListener()
    heard, count = [], 0

    def predict(chunk, threshold, cooldown):
        heard.append((threshold, cooldown))
        return count == 3

    listener._keyword = SimpleNamespace(reset=lambda: None, predict=predict)
    monkeypatch.setattr(stt, "stop_word", lambda _: False)

    def read():
        nonlocal count
        count += 1
        return np.zeros(CHUNK_SAMPLES, dtype=np.float32)

    def capture(read, initial, cancelled, paused, barge):
        assert listener.armed.is_set()
        assert len(initial) == count == 3
        return Wake("what time is it", False)

    monkeypatch.setattr(listener, "_capture", capture)
    result = listener._listen(read, lambda: count > 5, float("inf"), lambda: False, list, lambda: None)
    assert result == Wake("what time is it", False)
    assert heard == [(.5, 2.)] * 3


def test_missing_keyword_does_not_open_microphone(monkeypatch, tmp_path):
    from services.voice import keyword

    def missing():
        raise keyword.KeywordUnavailable("No wake model")

    monkeypatch.setattr(keyword, "Keyword", missing)
    monkeypatch.setattr(wake, "_open_microphone", lambda: pytest.fail("A missing wake model opened the mic"))
    with pytest.raises(wake.FridayError, match=r"Ctrl\+Alt\+Space"):
        WakeListener().wait(lambda: False, 1, lambda: False)


def test_only_one_wait_at_a_time(monkeypatch):
    monkeypatch.setattr(wake, "TAKEOVER_SECONDS", 0.01)
    listener = WakeListener()
    listener._busy.acquire()
    with pytest.raises(wake.FridayError) as error:
        listener.wait(lambda: True, 1, lambda: False)
    assert error.value.status_code == 409


# ── The endpoint ──────────────────────────────────────────────────────────────

@pytest.fixture
def wake_api(monkeypatch):
    monkeypatch.setattr(voice_route.options, "can_speak", lambda **_: True)
    state = SimpleNamespace(command="set volume to 40", spoken=[], recorded=0, sessions=[])

    def fake_wait(cancelled, timeout_seconds, paused, friday_speech, interrupt):
        state.sessions.append(cancelled())
        if isinstance(state.command, Exception):
            raise state.command
        if cancelled():
            return None
        return state.command if isinstance(state.command, Wake) else Wake(state.command, False)
    monkeypatch.setattr(voice_route.wake_listener, "wait", fake_wait)
    state.heard = "take a screenshot"
    monkeypatch.setattr(voice_route, "record_command", lambda: setattr(state, "recorded", state.recorded + 1) or (state.heard, None))
    monkeypatch.setattr(voice_route, "_speak_in_background", lambda text, cache=False: state.spoken.append(text))
    monkeypatch.setattr(voice_route, "_memory", SimpleNamespace(
        get_recent_history=lambda: [], save_message=lambda role, content: None,
    ))
    monkeypatch.setattr(intent.system, "set_volume", lambda level: f"Volume set to {level}%.")
    monkeypatch.setattr(intent.system, "take_screenshot", lambda: "Screenshot saved.")
    state.client = TestClient(create_app(), base_url=LOCAL)
    return state


def test_command_after_the_wake_phrase_runs_straight_away(wake_api):
    body = wake_api.client.post("/api/v1/voice/wake", json={"session": "a"}).json()
    assert (body["transcription"], body["response"]) == ("set volume to 40", "Volume set to 40%.")
    assert wake_api.recorded == 0
    assert wake_api.spoken == ["Volume set to 40%."]


def test_bare_wake_phrase_listens_for_the_command(wake_api):
    wake_api.command = ""
    body = wake_api.client.post("/api/v1/voice/wake", json={"session": "a"}).json()
    assert wake_api.recorded == 1
    assert body["response"] == "Screenshot saved."


def test_stopping_a_session_ends_its_wait_even_if_it_starts_later(wake_api):
    assert wake_api.client.post("/api/v1/voice/wake/stop", json={"session": "b"}).status_code == 200
    resp = wake_api.client.post("/api/v1/voice/wake", json={"session": "b"})
    assert resp.status_code == 409
    assert wake_api.client.post("/api/v1/voice/wake", json={"session": "c"}).status_code == 200  # a new switch-on


def test_auto_off_is_a_408(wake_api):
    wake_api.command = WakeTimeout("Nobody said it.", status_code=408)
    assert wake_api.client.post("/api/v1/voice/wake", json={"session": "d"}).status_code == 408


def test_a_session_id_is_required(wake_api):
    assert wake_api.client.post("/api/v1/voice/wake", json={}).status_code == 422


def test_hey_friday_stop_over_friday_just_goes_quiet(wake_api):
    wake_api.command = Wake("stop.", interrupted=True)
    body = wake_api.client.post("/api/v1/voice/wake", json={"session": "e"}).json()
    assert (body["response"], body["action"]) == ("Okay.", "system")
    assert wake_api.spoken == [] and wake_api.recorded == 0


def test_a_new_question_over_friday_is_answered(wake_api):
    wake_api.command = Wake("set volume to 40", interrupted=True)
    body = wake_api.client.post("/api/v1/voice/wake", json={"session": "f"}).json()
    assert body["response"] == "Volume set to 40%."


def test_stop_when_friday_was_not_talking_is_a_normal_command(wake_api, monkeypatch):
    seen = []

    async def commands(message, provider_name):
        seen.append(message)
        return intent.ActionResult(True, "Paused.")
    monkeypatch.setattr(voice_route, "try_system_action", commands)
    wake_api.command = Wake("stop", interrupted=False)
    body = wake_api.client.post("/api/v1/voice/wake", json={"session": "g"}).json()
    assert seen == ["stop"] and body["response"] == "Paused."


def test_false_wakes_are_logged_and_counted(wake_api, monkeypatch):
    wake_api.client.post("/api/v1/voice/wake", json={"session": "h"})  # a real command
    wake_api.command = "I wasn't talking to you."
    body = wake_api.client.post("/api/v1/voice/wake", json={"session": "h"}).json()
    assert body["response"] == "Sorry — my mistake." and wake_api.spoken == ["Volume set to 40%."]
    wake_api.command = ""  # woke, then nothing was said
    wake_api.heard = ""
    assert wake_api.client.post("/api/v1/voice/wake", json={"session": "h"}).status_code != 200
    assert [e["mistake"] for e in map(json.loads, wake.LOG_PATH.read_text().splitlines())] == [False, True, True]
    assert "woke me 3 times; 2 were mistakes (67%)" in wake.stats()
