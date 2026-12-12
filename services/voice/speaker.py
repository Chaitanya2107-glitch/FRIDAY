"""Optional voice matching. Enrollment keeps only the mean ECAPA embedding."""

from functools import lru_cache
import json
import re
import threading

import numpy as np

from core.config import config
from core.errors import FridayError
from core.logger import logger
from services import settings_store
from services.voice import options
from services.voice.audio import SAMPLE_RATE

PHRASES = (
    "Friday, tell me what time it is.", "The blue notebook is on my desk.",
    "I have a class early tomorrow.", "Open the calendar for this week.",
    "Let me know when the timer ends.", "My headphones are next to the laptop.",
    "I need a short break after lunch.", "The morning is quiet and clear.",
    "What is on my schedule today?", "Set aside some time for my project.",
)
THRESHOLD = .52
_lock = threading.RLock()
_embeddings = []
_recording = False
_epoch = 0


def profile_path():
    return config.MEMORY_DIR / "voice-models" / "speaker-profile.json"


def model_path():
    return config.MEMORY_DIR / "voice-models" / "ecapa.onnx"


@lru_cache(maxsize=1)
def _model(path):
    from onnxruntime import SessionOptions
    from onnx_asr.models.wespeaker import WespeakerEmbeddings
    from onnx_asr.preprocessors.numpy_preprocessor import KaldiPreprocessorNumpy

    session = SessionOptions()
    session.intra_op_num_threads = 2
    session.inter_op_num_threads = 1
    session.add_session_config_entry("session.intra_op.allow_spinning", "0")
    return WespeakerEmbeddings({"model": path}, KaldiPreprocessorNumpy,
                               dict(sess_options=session, providers=["CPUExecutionProvider"]))


def _unit(values):
    vector = np.asarray(values, dtype=np.float32)
    if vector.shape != (192,) or not np.isfinite(vector).all():
        raise ValueError("Invalid speaker embedding.")
    length = float(np.linalg.norm(vector))
    if length < 1e-6:
        raise ValueError("Invalid speaker embedding.")
    return vector / length


def embedding(audio):
    from services.voice.recorder import _speech_segments

    if not model_path().is_file():
        raise ValueError("Install the offline ECAPA model before enrolling a voice.")
    segments = _speech_segments(audio) if len(audio) >= SAMPLE_RATE // 3 else []
    if sum(end - start for start, end in segments) < SAMPLE_RATE * .4:
        raise ValueError("Speak a full phrase so Friday can compare your voice.")
    voiced = np.concatenate([audio[start:end] for start, end in segments])
    vector = _model(model_path()).embedding(voiced[None, :], np.array([len(voiced)], dtype=np.int64))[0]
    return _unit(vector)


def match_score(audio):
    if not options.load()["verify_speaker"]:
        return None
    try:
        with _lock:
            vector = _unit(json.loads(profile_path().read_text(encoding="utf-8")))
            score = np.dot(vector, embedding(audio))
        return round(float(np.clip(score, -1, 1)), 4)
    except Exception as error:
        logger.debug("Voice match unavailable (%s)", type(error).__name__)
        return -1.


def needs_confirmation(score):
    return options.load()["verify_speaker"] and (not profile_path().is_file() or score is None or score < THRESHOLD)


async def harmless(text):
    """Side-effect-free questions allowed without a matching voice."""
    import asyncio
    from services.automation.intent import clock_answer
    from services.proactive import briefing, timetable
    from datetime import datetime

    if answer := clock_answer(" ".join(text.split()).strip(" .!?")):
        return answer
    words = " ".join(re.findall(r"[a-z]+", text.casefold()))
    if words in {"weather", "what s the weather", "what is the weather", "what s the weather today",
                 "what is the weather today", "today s weather", "weather today"}:
        return await asyncio.to_thread(briefing.weather) or "The weather forecast is unavailable."
    if words in {"schedule", "today s schedule", "what s my schedule", "what is my schedule", "schedule today",
                 "what s on my schedule today", "what classes do i have today", "what is on my schedule today"}:
        return await asyncio.to_thread(timetable.today_line, datetime.now()) or "There are no classes today."
    if words in {"next class", "what s my next class", "when is my next class", "what is my next class"}:
        return await asyncio.to_thread(timetable.next_class, datetime.now()) or "No next class is scheduled."
    return None


def progress():
    with _lock:
        index = len(_embeddings)
        return dict(recorded=index, total=len(PHRASES), phrase=PHRASES[index],
                    enrolled=profile_path().is_file(), model_ready=model_path().is_file())


def enroll():
    from services.voice.recorder import recorder

    global _recording
    with _lock:
        if _recording:
            raise FridayError("A voice enrollment phrase is already being recorded.", status_code=409)
        if not model_path().is_file():
            raise ValueError("Install the offline ECAPA model before enrolling a voice.")
        _recording, epoch = True, _epoch
    try:
        audio = recorder.record()
        try:
            vector = embedding(audio)
        finally:
            audio.fill(0)
        with _lock:
            if epoch != _epoch or not options.load()["microphone"]:
                raise FridayError("Voice enrollment was stopped.", status_code=409)
            if len(_embeddings) + 1 == len(PHRASES):
                centroid = _unit(np.mean([*_embeddings, vector], axis=0))
                settings_store.save(profile_path(), centroid.tolist())
                _embeddings.clear()
                return progress() | dict(recorded=len(PHRASES), phrase=None)
            _embeddings.append(vector)
            return progress()
    finally:
        with _lock:
            _recording = False


def delete():
    global _epoch
    with _lock:
        _epoch += 1
        _embeddings.clear()
        profile_path().unlink(missing_ok=True)
        return progress()
