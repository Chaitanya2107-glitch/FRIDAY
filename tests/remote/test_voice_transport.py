import base64
import json

import numpy as np
import pytest

from services.remote.commands import Command, no_args
from services.remote.voice import PATH
from services.voice import options, speaker
from services.voice.audio import MAX_CLIP_SECONDS, SAMPLE_RATE, wav_bytes
from services.voice.stt import stt
from services.voice.tts import tts

from test_approval_pipeline import approval, enroll


def upload(remote, *, speak=False, seconds=2, signer=True, audio=None):
    if audio is None:
        samples = np.full(seconds * SAMPLE_RATE, .125, dtype=np.float32)
        audio = base64.b64encode(wav_bytes(samples, SAMPLE_RATE)).decode("ascii")
    raw = json.dumps(dict(audio=audio, speak=speak)).encode()
    headers = remote.signed("POST", PATH, raw) if signer else {"Content-Type": "application/json"}
    return remote.client.post(PATH, content=raw, headers=headers)


def test_phone_voice_is_signed_bounded_and_erases_input(remote, monkeypatch):
    observed = []

    def transcribe(audio, *, log):
        assert not log and audio.any()
        observed.append(audio)
        return "What time is it?"

    monkeypatch.setattr(stt, "transcribe", transcribe)
    assert upload(remote, signer=False).status_code == 404
    assert upload(remote, audio="not WAV").status_code == 404
    assert upload(remote, seconds=MAX_CLIP_SECONDS + 1).status_code == 404
    assert observed == []

    response = upload(remote, seconds=MAX_CLIP_SECONDS)
    assert response.status_code == 200
    assert response.json()["data"]["text"]
    assert "audio" not in response.json()["data"]
    assert len(observed[0]) == SAMPLE_RATE * MAX_CLIP_SECONDS and not observed[0].any()
    assert not list(remote.service.directory.rglob("*.wav"))
    assert "What time is it?" not in json.dumps(remote.service.audit.recent())


def test_phone_voice_error_erases_input(remote, monkeypatch):
    from services.voice.stt import STTError
    seen = []

    def fail(audio, **kwargs):
        seen.append(audio)
        raise STTError("Recognition stopped.")

    monkeypatch.setattr(stt, "transcribe", fail)
    assert upload(remote).status_code == 404
    assert seen and not seen[0].any()


def test_phone_spoken_reply_is_opt_in_and_quiet_gets_text(remote, monkeypatch):
    requests = []

    async def render(text):
        requests.append(text)
        return wav_bytes(np.zeros(1600, np.float32), SAMPLE_RATE)

    monkeypatch.setattr(tts, "render_reply", render)
    monkeypatch.setattr(stt, "transcribe", lambda *a, **kw: "What time is it?")
    monkeypatch.setattr(options, "can_speak", lambda: False)
    quiet = upload(remote, speak=True).json()["data"]
    assert quiet["text"] and "audio" not in quiet and not requests

    monkeypatch.setattr(options, "can_speak", lambda: True)
    assert "audio" not in upload(remote).json()["data"]
    value = upload(remote, speak=True).json()["data"]
    assert base64.b64decode(value["audio"]).startswith(b"RIFF") and requests == [value["text"]]


def test_phone_math_voice_uses_verified_speakable_answer(remote, monkeypatch):
    from services.remote import conversation
    spoken = []

    async def forbidden(*args):
        pytest.fail("The phone calculation went to a model.")

    async def render(text):
        spoken.append(text)
        return wav_bytes(np.zeros(1600, np.float32), SAMPLE_RATE)

    monkeypatch.setattr(conversation, "answer", forbidden)
    monkeypatch.setattr(stt, "transcribe", lambda *args, **kwargs: "solve two x plus five equals eleven")
    monkeypatch.setattr(speaker, "needs_confirmation", lambda score: False)
    monkeypatch.setattr(options, "can_speak", lambda: True)
    monkeypatch.setattr(tts, "render_reply", render)
    value = upload(remote, speak=True).json()["data"]
    assert "Verified." in value["text"] and base64.b64decode(value["audio"]).startswith(b"RIFF")
    assert value["computation"]["verification"]["status"] == "verified"
    assert len(spoken) == 1 and spoken[0].startswith("x equals three. Verified.")


def test_matching_speaker_does_not_bypass_existing_p0_approval(remote, monkeypatch):
    key, identity = enroll(remote)
    calls = []
    remote.service.registry.commands["lock_pc"] = Command(lambda *_: calls.append("lock") or {}, "confirm", no_args)
    monkeypatch.setattr(stt, "transcribe", lambda *a, **kw: "Lock the laptop.")
    monkeypatch.setattr(speaker, "match_score", lambda audio: .98)
    monkeypatch.setattr(speaker, "needs_confirmation", lambda score: False)
    challenge = upload(remote).json()
    assert challenge["result"] == "approval_required" and calls == []
    assert approval(remote, key, identity, challenge).json()["result"] == "completed"
    assert calls == ["lock"]


def test_unmatched_speaker_gets_only_harmless_answers(remote, monkeypatch):
    monkeypatch.setattr(speaker, "match_score", lambda _: .2)
    monkeypatch.setattr(speaker, "needs_confirmation", lambda score: True)
    monkeypatch.setattr(stt, "transcribe", lambda *a, **kw: "Lock the laptop.")
    value = upload(remote).json()["data"]
    assert "Type the command" in value["text"] and value["speaker_score"] == .2
    monkeypatch.setattr(stt, "transcribe", lambda *a, **kw: "What time is it?")
    value = upload(remote).json()["data"]
    assert value["text"] and "Type the command" not in value["text"]
