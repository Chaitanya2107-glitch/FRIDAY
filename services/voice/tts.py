"""Local, interruptible Piper synthesis on FRIDAY's existing audio thread."""

import asyncio
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
import re
import threading
import time
import wave

import numpy as np

from core.config import config
from core.errors import FridayError
from core.logger import logger
from services.voice import options
from services.voice.audio import SAMPLE_RATE, render, resample, wav_bytes

PIPER_DIR = config.MEMORY_DIR / "piper"
CACHE_ITEMS = 100
CACHE_FILES = 300
CACHE_DIR = config.MEMORY_DIR / "tts_cache"  # previous versions stored MP3s here
SPEED_PATH = config.MEMORY_DIR / "voice.json"
MIN_RATE, MAX_RATE = -50, 100
WINDOWS_VOICE_RATE = 175
DEVANAGARI = re.compile(r"[\u0900-\u097F]")
HEADPHONES = re.compile(r"headphones?|headset|earbuds?|airpods", re.I)
PREWARM_PHRASES = ("Muted.", "Unmuted.", "Okay, cancelled. Nothing was changed.")
MARKDOWN_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")
MARKDOWN_SYMBOLS = re.compile(r"[*_\x60#~>|]+")


class TTSError(FridayError):
    """Text-to-speech is unavailable."""


def spoken_text(text):
    text = MARKDOWN_LINK.sub(r"\1", text or "")
    text = re.sub(r"^\s*[-+]\s+", "", text, flags=re.MULTILINE)
    return re.sub(r"[ \t]+", " ", MARKDOWN_SYMBOLS.sub(" ", text)).strip()


def prosody(present):
    """Small mood adjustments in addition to the user's speech speed."""
    emotion = present.get("emotion", {})
    band = emotion.get("band")
    if not emotion.get('owner_stressed') and band not in {'calm', 'focused'}:
        from services.mind.emotion import mood_prosody

        if tone := mood_prosody():
            return tone
    if band == "bright":
        return 1.06, 1.025
    if band == "calm":
        return .94, .975
    if band == "focused":
        return .97, 1.
    return 1., 1.


class TextToSpeech:
    def __init__(self):
        self._offline_engine = None
        self._piper = None
        self._voice_name = ""
        self._cache = OrderedDict()
        self._cache_lock = threading.Lock()
        self.cache_dir = CACHE_DIR
        self._generation = 0
        self._saying = []
        self.rate = self._load_rate()
        self._audio_thread = ThreadPoolExecutor(max_workers=1, thread_name_prefix="friday-audio")

    def stop(self):
        """Invalidate the current playback and anything queued behind it."""
        self._generation += 1

    @property
    def is_speaking(self):
        return bool(self._saying)

    @property
    def saying(self):
        return list(self._saying)

    @property
    def generation(self):
        return self._generation

    @staticmethod
    def _load_rate():
        try:
            return max(MIN_RATE, min(MAX_RATE, int(json.loads(SPEED_PATH.read_text(encoding="utf-8"))["rate"])))
        except (OSError, ValueError, KeyError, TypeError):
            return 0

    def set_rate(self, percent):
        from services.settings_store import save

        self.rate = max(MIN_RATE, min(MAX_RATE, int(percent)))
        try:
            save(SPEED_PATH, {"rate": self.rate})
        except OSError as error:
            logger.warning("Could not save speech speed (%s)", type(error).__name__)
        return self.rate

    async def _on_audio_thread(self, fn, *args):
        return await asyncio.get_running_loop().run_in_executor(self._audio_thread, fn, *args)

    def clear_cache(self):
        with self._cache_lock:
            self._cache.clear()
            for suffix in ("*.mp3", "*.wav"):
                for path in self.cache_dir.glob(suffix):
                    try:
                        path.unlink()
                    except OSError as error:
                        logger.warning("Could not delete cached speech (%s)", type(error).__name__)

    def _cache_file(self, key):
        return self.cache_dir / (hashlib.sha256(repr(key).encode()).hexdigest() + ".wav")

    def _cached(self, key):
        with self._cache_lock:
            if audio := self._cache.get(key):
                self._cache.move_to_end(key)
                return audio
            try:
                path = self._cache_file(key)
                with wave.open(str(path), "rb") as cached:
                    channels, size, rate, frames = cached.getparams()[:4]
                    if (channels, size) != (1, 2) or not 8000 <= rate <= 48000 or not 0 < frames <= rate * 24:
                        return None
                    audio = [(np.frombuffer(cached.readframes(frames), dtype="<i2").astype(np.float32) / 32768, rate)]
                os.utime(path)
                return audio
            except (OSError, EOFError, wave.Error):
                return None

    def _remember(self, key, audio):
        from services.settings_store import publish

        with self._cache_lock:
            self._cache[key] = audio
            self._cache.move_to_end(key)
            while len(self._cache) > CACHE_ITEMS:
                self._cache.popitem(last=False)
        rate = audio[0][1]
        pcm = np.concatenate([samples for samples, _ in audio])
        if len(pcm) > rate * 24:
            return
        try:
            publish(self._cache_file(key), wav_bytes(pcm, rate))
            files = sorted(self.cache_dir.glob("*.wav"), key=lambda item: item.stat().st_mtime)
            for old in files[:-CACHE_FILES]:
                old.unlink(missing_ok=True)
        except OSError as error:
            logger.debug("Could not save cached speech (%s)", type(error).__name__)

    def piper_voice_path(self):
        name = options.load()["voice"]
        if not options.VOICE_NAME.fullmatch(name):
            raise TTSError("The Piper voice name is invalid.")
        return PIPER_DIR / f"{name}.onnx"

    def _get_piper(self):
        model = self.piper_voice_path()
        if self._piper is None or self._voice_name != model.stem:
            if not model.is_file() or not model.with_suffix(".onnx.json").is_file():
                raise TTSError(f"Install the Piper model {model.stem} to use it.")
            try:
                from onnxruntime import InferenceSession, SessionOptions
                from piper import PiperVoice
                from piper.config import PiperConfig

                session = SessionOptions()
                session.intra_op_num_threads = 2
                session.inter_op_num_threads = 1
                session.add_session_config_entry("session.intra_op.allow_spinning", "0")
                piper = InferenceSession(str(model), sess_options=session, providers=["CPUExecutionProvider"])
                voice = PiperConfig.from_dict(json.loads(model.with_suffix(".onnx.json").read_text(encoding="utf-8")))
                self._piper = PiperVoice(piper, voice, use_tashkeel=False)
                self._voice_name = model.stem
                logger.info("Local Piper voice ready: %s", self._voice_name)
            except Exception as error:
                raise TTSError("Could not load the local Piper voice.") from error
        return self._piper

    def _chunks(self, text, cache, tone):
        from piper import SynthesisConfig

        voice = self._get_piper()
        speed, pitch = tone
        key = (self._voice_name, self.rate, tone, text)
        if cache and (cached := self._cached(key)):
            yield from cached
            return
        length = voice.config.length_scale * pitch / (speed * (1 + self.rate / 100))
        synthesis = SynthesisConfig(length_scale=length, noise_scale=voice.config.noise_scale,
                                    noise_w_scale=voice.config.noise_w_scale)
        collected = []
        for chunk in voice.synthesize(text, synthesis):
            samples = np.asarray(chunk.audio_float_array, dtype=np.float32)
            if pitch != 1:
                samples = resample(samples, round(chunk.sample_rate * pitch), chunk.sample_rate)
            pair = samples, chunk.sample_rate
            if cache:
                collected.append(pair)
            yield pair
        if cache and collected:
            self._remember(key, collected)

    def _speak_piper(self, text, generation, cache=False, tone=(1., 1.), urgent=False):
        import pyaudio

        audio = pyaudio.PyAudio()
        stream = None
        aborted = False
        try:
            headphones = bool(HEADPHONES.search(audio.get_default_output_device_info()["name"]))
            try:
                wasapi = audio.get_host_api_info_by_type(pyaudio.paWASAPI)
                headphones |= bool(HEADPHONES.search(audio.get_device_info_by_index(wasapi["defaultOutputDevice"])["name"]))
            except (AttributeError, ValueError, OSError):
                pass
            recheck = time.monotonic() + .3
            for samples, rate in self._chunks(text, cache, tone):
                size = rate // 50
                if stream is None and generation == self._generation:
                    stream = audio.open(format=pyaudio.paFloat32, channels=1, rate=rate, output=True,
                                        frames_per_buffer=size)
                for offset in range(0, len(samples), size):
                    if generation != self._generation:
                        return
                    if time.monotonic() >= recheck:
                        if not options.can_speak(urgent=urgent):
                            aborted = True
                            return
                        recheck = time.monotonic() + .3
                    frame = samples[offset:offset + size]
                    render.push(frame, rate, stream.get_output_latency(), headphones)
                    stream.write(frame.tobytes())
        except TTSError:
            raise
        except Exception as error:
            if stream is not None:
                aborted = True
                logger.warning("Local playback stopped (%s)", type(error).__name__)
                return
            raise TTSError("Local audio playback failed.") from error
        finally:
            if stream is not None:
                if generation == self._generation and not aborted:
                    stream.stop_stream()
                else:
                    render.truncate()
                stream.close()
            audio.terminate()

    def _get_offline_engine(self):
        if self._offline_engine is None:
            import comtypes
            import pyttsx3

            comtypes.CoInitialize()
            self._offline_engine = pyttsx3.init()
            for voice in self._offline_engine.getProperty("voices"):
                if "zira" in voice.name.lower():
                    self._offline_engine.setProperty("voice", voice.id)
                    break
        return self._offline_engine

    def _speak_offline(self, text, generation, cache=False, tone=(1., 1.), urgent=False):
        if generation != self._generation or not options.can_speak(urgent=urgent):
            return
        if not DEVANAGARI.search(text) or options.load()["voice"].startswith("hi_"):
            try:
                self._speak_piper(text, generation, cache, tone, urgent)
                return
            except TTSError as error:
                logger.warning("%s Using the Windows voice.", error)
        if generation != self._generation:
            return
        engine = self._get_offline_engine()
        engine.setProperty("rate", int(WINDOWS_VOICE_RATE * (1 + self.rate / 100) * tone[0]))
        callback = engine.connect("started-word", lambda **_: engine.stop() if generation != self._generation else None)
        try:
            engine.say(text)
            engine.runAndWait()
        finally:
            engine.disconnect(callback)

    async def speak(self, text, cache=False, expected_generation=None, *, local_only=False, urgent=False):
        """Speak with Piper, one sentence at a time, on the desktop audio thread."""
        from services.mind import state
        from services.mind.cognition import cognition

        generation = self._generation if expected_generation is None else expected_generation
        text = spoken_text(text)
        if not text or generation != self._generation or not options.can_speak(urgent=urgent):
            return
        tone = prosody(state.snapshot()) if not urgent else (1., 1.)
        self._saying.append(text)
        try:
            with cognition.operation("speech", "voice", "Spoken output") as event:
                if generation == self._generation:
                    await self._on_audio_thread(self._speak_offline, text, generation,
                                                cache and not local_only and len(text) <= 180, tone, urgent)
                if generation != self._generation:
                    event.finish("cancelled")
        finally:
            self._saying.remove(text)

    def _render_reply(self, text):
        parts = []
        remaining = 18 * SAMPLE_RATE
        for samples, rate in self._chunks(spoken_text(text)[:1200], False, (1., 1.)):
            samples = resample(samples, rate, SAMPLE_RATE)[:remaining]
            parts.append(samples)
            remaining -= len(samples)
            if remaining <= 0:
                break
        return wav_bytes(np.concatenate(parts), SAMPLE_RATE) if parts else None

    async def render_reply(self, text):
        return await self._on_audio_thread(self._render_reply, text)

    def _prewarm(self):
        for text in PREWARM_PHRASES:
            tuple(self._chunks(text, True, (1., 1.)))

    async def prewarm(self):
        try:
            await self._on_audio_thread(self._prewarm)
        except TTSError as error:
            logger.info("%s", error)


tts = TextToSpeech()
