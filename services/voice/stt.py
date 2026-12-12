"""Offline recognition using cached Whisper and Parakeet or a local Vosk model."""

import asyncio
import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from itertools import chain
from pathlib import Path

import numpy as np

from core.config import config
from core.errors import FridayError
from core.logger import logger

SAMPLE_RATE = 16000
PARAKEET_MODEL = "nemo-parakeet-tdt-0.6b-v2"
VOSK_MODEL = "vosk-model-small-en-us-0.15"
MAX_STREAM_SAMPLES = 60 * SAMPLE_RATE


class STTError(FridayError):
    """The configured offline speech recognizer could not process the audio."""


def vocabulary_hints() -> tuple[str, ...]:
    from services.mind.graph import graph

    try:
        entities = graph.view().entities.values()
    except (OSError, sqlite3.Error, ValueError):
        return ()
    hints = {}
    for kind in ("course", "faculty", "app", "project"):
        names = (row["name"] for row in entities if row["kind"] == kind)
        aliases = (alias for row in entities if row["kind"] == kind for alias in row["aliases"])
        keys = set()
        for name in chain(names, aliases):
            key = name.casefold()
            if 2 <= len(name) <= 60 and key not in hints:
                hints[key] = name
                keys.add(key)
                if len(keys) == 10:
                    break
    return tuple(hints.values())


def _load_parakeet():
    from onnx_asr.loader import Manager
    from onnxruntime import SessionOptions

    options = SessionOptions()
    options.inter_op_num_threads = 1
    options.intra_op_num_threads = 4
    options.add_session_config_entry("session.intra_op.allow_spinning", "0")
    manager = Manager(sess_options=options, providers=["CPUExecutionProvider"])
    return manager.create_asr(PARAKEET_MODEL, quantization="int8", offline=True).recognize


def _load_whisper(device: str, compute_type: str):
    from faster_whisper import WhisperModel

    model = WhisperModel(config.WHISPER_MODEL, device=device, compute_type=compute_type,
                         local_files_only=True, cpu_threads=4)

    def recognize(audio: np.ndarray, *, hotwords: str | None = None, warmup=False) -> str:
        segments, _ = model.transcribe(audio, language="en", beam_size=1, vad_filter=not warmup,
                                       condition_on_previous_text=False, hotwords=hotwords)
        return " ".join(segment.text.strip() for segment in segments)

    return recognize


def _whisper_attempts():
    try:
        from ctranslate2 import get_cuda_device_count

        cuda = get_cuda_device_count()
    except (ImportError, RuntimeError):
        cuda = 0
    if cuda:
        yield "faster-whisper", "CUDA", lambda: _load_whisper("cuda", "float16")
    yield "faster-whisper", "CPU", lambda: _load_whisper("cpu", "int8")


class _VoskStream:
    def __init__(self, model):
        from vosk import KaldiRecognizer

        self._stream = KaldiRecognizer(model, SAMPLE_RATE)
        self._segments: list[str] = []

    def feed(self, audio: np.ndarray) -> None:
        pcm = np.clip(audio * 32768, -32768, 32767).astype("<i2").tobytes()
        if pcm and self._stream.AcceptWaveform(pcm):
            self._segments.append(json.loads(self._stream.Result())["text"])

    def prepare(self, end_sample: int) -> None:
        """Vosk has already processed the preceding samples."""

    def finish(self, end_sample: int | None = None) -> str:
        try:
            self._segments.append(json.loads(self._stream.FinalResult())["text"])
            return " ".join(filter(None, self._segments))
        finally:
            self.cancel()

    def cancel(self) -> None:
        self._stream = None
        self._segments.clear()


def _vosk_path():
    return Path(config.VOSK_MODEL_PATH).expanduser() if config.VOSK_MODEL_PATH else (
        config.MEMORY_DIR / "voice-models" / VOSK_MODEL
    )


@lru_cache(maxsize=1)
def _read_vosk(path):
    from vosk import Model, SetLogLevel

    if not path.is_dir():
        raise FileNotFoundError("The Vosk model directory is missing.")
    SetLogLevel(-1)
    return Model(model_path=str(path.absolute()))


def _load_vosk():
    return _read_vosk(_vosk_path())


def _matches_stop_word(model, audio: np.ndarray) -> bool:
    from vosk import KaldiRecognizer

    recognizer = KaldiRecognizer(model, SAMPLE_RATE, '["stop", "quiet", "[unk]"]')
    recognizer.SetWords(True)
    recognizer.AcceptWaveform(np.clip(audio * 32768, -32768, 32767).astype("<i2").tobytes())
    words = json.loads(recognizer.FinalResult()).get("result", [])
    return len(words) == 1 and words[0]["word"] in {"stop", "quiet"} and words[0]["conf"] >= .9


class _WindowStream:
    """Decode a growing Whisper/Parakeet utterance without blocking microphone reads."""

    def __init__(self, owner, executor):
        self._owner, self._executor = owner, executor
        self._chunks: list[np.ndarray] = []
        self._size = self._submitted_size = 0
        self._future = None
        self._next = SAMPLE_RATE + SAMPLE_RATE // 4

    def feed(self, audio: np.ndarray) -> None:
        remaining = MAX_STREAM_SAMPLES - self._size
        if not remaining or not audio.size:
            return
        chunk = audio[:remaining].astype(np.float32, copy=True)
        self._chunks.append(chunk)
        self._size += len(chunk)
        if self._size >= self._next and (self._future is None or self._future.done()):
            self._submit(self._size)
            self._next = 2 * self._size

    def prepare(self, end_sample: int) -> None:
        """Start the final decode while VAD waits to confirm the end of speech."""
        size = min(end_sample, self._size)
        if size > 0 and size != self._submitted_size and (self._future is None or self._future.done()):
            self._submit(size)

    def _submit(self, size: int) -> None:
        clip = np.concatenate(self._chunks)[:size]
        self._future = self._executor.submit(self._decode, clip)
        self._submitted_size = size

    def _decode(self, clip):
        try:
            return self._owner.transcribe(clip)
        finally:
            clip.fill(0)

    def finish(self, end_sample: int | None = None) -> str:
        size = self._size if end_sample is None else min(end_sample, self._size)
        try:
            if not size:
                return ""
            if self._submitted_size == size and self._future is not None:
                return self._future.result()
            if self._future is not None:
                self._future.cancel()
            return self._decode(np.concatenate(self._chunks)[:size])
        finally:
            self.cancel()

    def cancel(self) -> None:
        if self._future is not None:
            self._future.cancel()
        self._future = None
        for chunk in self._chunks:
            chunk.fill(0)
        self._chunks.clear()
        self._size = self._submitted_size = 0


class SpeechToText:
    def __init__(self):
        self._recognize = None
        self._engine = None
        self._cue_model = None
        self._load_lock = threading.RLock()
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="friday-stt")

    @property
    def ready(self) -> bool:
        return self._recognize is not None

    def _attempts(self):
        parakeet = [("parakeet", "CPU", _load_parakeet)]
        vosk = [("vosk", "CPU", _load_vosk)]
        preferred = config.VOICE_STT_ENGINE
        if preferred == "parakeet":
            yield from chain(parakeet, _whisper_attempts(), vosk)
        elif preferred == "vosk":
            yield from chain(vosk, _whisper_attempts(), parakeet)
        else:
            yield from chain(_whisper_attempts(), parakeet, vosk)

    def load(self) -> None:
        with self._load_lock:
            if self.ready:
                return
            silence = np.zeros(SAMPLE_RATE, dtype=np.float32)
            for name, device, load in self._attempts():
                try:
                    recognize = load()
                    if name == "vosk":
                        recognizer = _VoskStream(recognize)
                        recognizer.feed(silence)
                        recognizer.finish()
                    elif name == "faster-whisper":
                        recognize(silence, warmup=True)  # Silence must reach the encoder to check the CUDA runtime.
                    else:
                        recognize(silence)
                except Exception as error:
                    logger.warning("Offline speech model %s could not load on %s (%s)",
                                   name, device, type(error).__name__)
                    continue
                self._recognize, self._engine = recognize, name
                logger.info("Offline speech model %s ready on %s", name, device)
                return
            raise STTError("No local speech model could be loaded. Check the offline voice setup.", status_code=503)

    def stream(self):
        self.load()
        if self._engine == "vosk":
            return _VoskStream(self._recognize)
        return _WindowStream(self, self._executor)

    def stop_word(self, audio: np.ndarray) -> bool:
        """Recognize a short interruption cue on an already warmed Vosk model."""
        model = self._recognize if self._engine == "vosk" else self._cue_model
        if model is None or not SAMPLE_RATE // 5 <= audio.size <= SAMPLE_RATE:
            return False
        try:
            return _matches_stop_word(model, audio)
        except (ValueError, RuntimeError):
            return False

    def warm_stop_words(self):
        if self._engine != "vosk" and _vosk_path().is_dir():
            try:
                self._cue_model = _load_vosk()
            except (ImportError, OSError, RuntimeError, ValueError) as error:
                logger.debug("Short interruption cues unavailable (%s)", type(error).__name__)

    def transcribe(self, audio: np.ndarray, log: bool = False) -> str:
        """Convert 16 kHz mono float PCM to text entirely on this machine."""
        if not audio.size:
            return ""
        with self._load_lock:
            self.load()
            try:
                audio = audio.astype(np.float32, copy=False)
                if self._engine == "vosk":
                    recognizer = _VoskStream(self._recognize)
                    try:
                        recognizer.feed(audio)
                        text = recognizer.finish()
                    finally:
                        recognizer.cancel()
                elif self._engine == "faster-whisper":
                    text = self._recognize(audio, hotwords=", ".join(vocabulary_hints())[:512] or None)
                else:
                    text = self._recognize(audio)
            except Exception as error:
                raise STTError("The offline speech model could not transcribe the audio.") from error
        if log:
            logger.info("Transcribed %s characters locally", len(text))
        return text.strip()


stt = SpeechToText()


async def preload() -> bool:
    """Warm the selected local recognizer and report whether it is available."""
    try:
        await asyncio.to_thread(stt.load)
    except STTError as error:
        logger.warning("%s", error)
        return False
    await asyncio.to_thread(stt.warm_stop_words)
    return True
