"""Local openWakeWord spotting on mono 16 kHz microphone frames."""

import time
from pathlib import Path

import numpy as np

from core.config import config
from core.errors import FridayError

FRAME_SAMPLES = 1280


class KeywordUnavailable(FridayError):
    """Hands-free activation needs an installed ONNX model."""


class Keyword:
    def __init__(self, path: Path | None = None):
        path = path or config.MEMORY_DIR / "wakeword" / "friday.onnx"
        mel = path.with_name("melspectrogram.onnx")
        embedding = path.with_name("embedding_model.onnx")
        if not all(model.is_file() for model in (path, mel, embedding)):
            raise KeywordUnavailable(
                "Install the Friday wake model and its two ONNX feature models, or press Ctrl+Alt+Space.",
                status_code=409,
            )
        try:
            from openwakeword.model import Model

            self._model = Model(wakeword_models=[str(path)], inference_framework="onnx",
                                melspec_model_path=str(mel), embedding_model_path=str(embedding), ncpu=1)
            self._key = path.stem
            if self._model.model_outputs.get(self._key) != 1:
                raise ValueError("Expected one keyword score.")
        except Exception as error:
            raise KeywordUnavailable(
                "Could not load the Friday wake model. Press Ctrl+Alt+Space to talk.", status_code=409,
            ) from error
        self._last = float("-inf")
        self._pending = np.empty(0, dtype=np.int16)
        self._has_audio = False

    def reset(self) -> None:
        if self._has_audio:
            self._model.reset()
            self._has_audio = False
        self._pending = np.empty(0, dtype=np.int16)

    def predict(self, audio: np.ndarray, threshold: float, cooldown: float, *, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        pcm = np.clip(audio * 32768, -32768, 32767).astype(np.int16)
        pcm = np.concatenate((self._pending, pcm))
        stop = len(pcm) - len(pcm) % FRAME_SAMPLES
        hit = False
        for offset in range(0, stop, FRAME_SAMPLES):
            self._has_audio = True
            scores = self._model.predict(pcm[offset:offset + FRAME_SAMPLES])
            if scores[self._key] >= threshold and now - self._last >= cooldown:
                self._last, hit = now, True
        self._pending = pcm[stop:].copy()
        return hit
