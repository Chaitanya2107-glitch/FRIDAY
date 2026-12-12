"""Bounded phone WAVs and the local speaker reference used for echo cancellation."""

import base64
import binascii
from collections import deque
from io import BytesIO
import struct
import threading
import time
import wave

import numpy as np

SAMPLE_RATE = 16000
MAX_CLIP_SECONDS = 15
MAX_PCM_BYTES = 2 * SAMPLE_RATE * MAX_CLIP_SECONDS
MAX_ENCODED_BYTES = 4 * ((44 + MAX_PCM_BYTES + 2) // 3)


def decode_clip(encoded):
    """Accept the fixed PCM16 mono 16 kHz WAV emitted by both phone clients."""
    if not isinstance(encoded, str) or not 44 <= len(encoded) <= MAX_ENCODED_BYTES:
        raise ValueError("Invalid voice clip.")
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        raise ValueError("Invalid voice clip.") from None
    if len(raw) < 44:
        raise ValueError("Invalid voice clip.")
    riff, size, wav, fmt, fmt_size, kind, channels, rate, byte_rate, align, bits, data, length = (
        struct.unpack_from("<4sI4s4sIHHIIHH4sI", raw)
    )
    if ((riff, wav, fmt, fmt_size, kind, channels, rate, byte_rate, align, bits, data)
            != (b"RIFF", b"WAVE", b"fmt ", 16, 1, 1, SAMPLE_RATE, 2 * SAMPLE_RATE, 2, 16, b"data")
            or size != len(raw) - 8 or length != len(raw) - 44 or length % 2 or not 0 < length <= MAX_PCM_BYTES):
        raise ValueError("Invalid voice clip.")
    return np.frombuffer(raw, dtype="<i2", offset=44).astype(np.float32) / 32768


def wav_bytes(samples, rate):
    output = BytesIO()
    with wave.open(output, "wb") as writer:
        writer.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        writer.writeframes((np.clip(samples, -1, 32767 / 32768) * 32768).astype("<i2").tobytes())
    return output.getvalue()


def resample(samples, source_rate, target_rate):
    if source_rate == target_rate or not len(samples):
        return samples
    return np.interp(np.arange(round(len(samples) * target_rate / source_rate)) * source_rate / target_rate,
                     np.arange(len(samples)), samples).astype(np.float32)


class PlaybackReference:
    """A short RAM-only window of submitted Piper frames with their output times."""

    def __init__(self):
        self.lock = threading.Lock()
        self.frames = deque()
        self.end = 0.
        self.headphones = False

    def push(self, samples, rate, latency, headphones):
        pcm = resample(samples, rate, SAMPLE_RATE)
        now = time.monotonic()
        with self.lock:
            start = max(now + latency, self.end)
            self.end = start + len(pcm) / SAMPLE_RATE
            self.headphones = headphones
            self.frames.append((start, pcm))
            self._expire(now)

    def truncate(self):
        with self.lock:
            now = time.monotonic()
            self.frames = deque((start, pcm) for start, pcm in self.frames if start <= now)
            self.end = now

    def _expire(self, now):
        while self.frames and self.frames[0][0] < now - .6:
            self.frames.popleft()

    def read(self, start, size):
        with self.lock:
            self._expire(start)
            if not self.frames:
                return None, False
            far = np.zeros(size, dtype=np.float32)
            for stamp, frame in self.frames:
                offset = round((stamp - start) * SAMPLE_RATE)
                left, right = max(offset, 0), min(offset + len(frame), size)
                if right > left:
                    far[left:right] = frame[left - offset:right - offset]
            return far, self.headphones


render = PlaybackReference()


class BargeIn:
    """Run the playback reference through WebRTC AEC before the shared Silero VAD."""

    def __init__(self, segments, reference=render, fast_stop=None):
        self.segments, self.reference = segments, reference
        self.fast_stop = fast_stop
        self.recent = deque(maxlen=4)  # 400 ms with the default microphone frames
        self.processor = None
        self.previous = np.zeros(SAMPLE_RATE // 10, dtype=np.float32)

    def feed(self, near, *, end=None):
        start = (time.monotonic() if end is None else end) - len(near) / SAMPLE_RATE
        far, headphones = self.reference.read(start, len(near))
        clean = near
        if far is None:
            self.recent.clear()
            self.previous.fill(0)
            return clean, False, False
        if not headphones:
            if self.processor is None:
                from pywebrtc_audio import AudioProcessor

                self.processor = AudioProcessor(sample_rate=SAMPLE_RATE, echo_cancellation=True)
            clean = self.processor.process(near, far)
            history = np.concatenate((self.previous, far))
            self.previous = far
            # Guard near-zero-delay playback leaks while the adaptive filter converges.
            near_energy = float(near @ near)
            if near_energy > 1e-6:
                energy = np.insert(np.cumsum(history * history, dtype=np.float64), 0, 0.)
                total = energy[len(near):] - energy[:-len(near)]
                denominator = np.sqrt(np.maximum(near_energy * total, 1e-10))
                similarity = np.max(np.abs(np.correlate(history, near, mode="valid")) / denominator)
                if similarity >= .88:
                    clean = np.zeros_like(clean)
        self.recent.append(clean)
        window = np.concatenate(self.recent)
        voiced = self.segments(window)
        hit = False
        if voiced and len(window) - voiced[-1][1] <= .08 * SAMPLE_RATE:
            begin, stop = voiced[-1]
            hit = stop - begin >= .25 * SAMPLE_RATE
            if not hit and self.fast_stop and stop - begin >= .16 * SAMPLE_RATE:
                hit = self.fast_stop(window[begin:stop])
        return clean, hit, True
