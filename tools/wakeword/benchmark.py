"""Compare installed ASR engines on local Piper clips without writing or playing audio."""

import argparse
import gc
import re
import statistics
import time
from typing import Callable

import numpy as np

from core.config import config
from services.voice import stt as speech

COMMANDS = (
    "what time is it", "mute voice", "start focus for twenty minutes", "open visual studio code",
    "what does my linear algebra schedule look like", "when is my next class",
    "open notepad", "show the database systems project", "stop", "quiet", "launch firefox",
    "remind me to submit my discrete mathematics assignment", "open obsidian",
    "tell me about professor nisha rao", "show me the friday project",
    "is my computer networks exam tomorrow",
)
HINTS = ("Visual Studio Code", "Linear Algebra", "Database Systems", "Discrete Mathematics",
         "Nisha Rao", "FRIDAY", "Computer Networks", "Obsidian")


def clips():
    from piper import PiperVoice, SynthesisConfig

    model = config.MEMORY_DIR / "piper" / (config.PIPER_VOICE + ".onnx")
    voice = PiperVoice.load(str(model))
    settings = SynthesisConfig(noise_scale=0, noise_w_scale=0)
    output = []
    for text in COMMANDS:
        chunks = list(voice.synthesize(text, syn_config=settings))
        rate = chunks[0].sample_rate
        pcm = np.concatenate([chunk.audio_float_array for chunk in chunks])
        times = np.arange(len(pcm) * speech.SAMPLE_RATE // rate) * rate / speech.SAMPLE_RATE
        output.append(np.interp(times, np.arange(len(pcm)), pcm).astype(np.float32))
    return output


def words(text):
    return re.findall(r"[a-z0-9]+", re.sub(r"\b20\b", "twenty", text.lower()).replace("'", ""))


def word_error(expected, actual):
    before, after = words(expected), words(actual)
    row = list(range(len(after) + 1))
    for i, left in enumerate(before, 1):
        previous, row[0] = row[0], i
        for j, right in enumerate(after, 1):
            current = row[j]
            row[j] = min(row[j] + 1, row[j - 1] + 1, previous + (left != right))
            previous = current
    return row[-1], len(before)


def trial(decode: Callable, samples):
    scores = []
    for expected, pcm in zip(COMMANDS, samples):
        start = time.perf_counter()
        actual = decode(pcm)
        elapsed = (time.perf_counter() - start) * 1000
        errors, count = word_error(expected, actual)
        scores.append((elapsed, errors, count))
        if errors:
            print(f"  {expected} -> {actual}", flush=True)
    times, errors, counts = zip(*scores)
    print(f"  median {statistics.median(times):.1f} ms  p90 {sorted(times)[14]:.1f} ms  "
          f"WER {sum(errors) / sum(counts):.1%}  exact {sum(n == 0 for n in errors)}/{len(scores)}", flush=True)


def main():
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("engine", choices=("parakeet", "vosk", "faster-whisper"))
    args.add_argument("--hints", action="store_true")
    options = args.parse_args()
    samples = clips()
    gc.collect()

    config.VOICE_STT_ENGINE = options.engine
    speech.vocabulary_hints = lambda: HINTS if options.hints else ()
    service = speech.SpeechToText()
    start = time.perf_counter()
    service.load()
    if service._engine != options.engine:
        raise RuntimeError(f"{options.engine} is unavailable.")
    print(f"{options.engine}, load+warm {(time.perf_counter() - start) * 1000:.1f} ms, "
          f"{len(samples)} commands; median clip {statistics.median(map(len, samples)) / speech.SAMPLE_RATE:.3f}s",
          flush=True)
    service.transcribe(samples[0])
    print("Clean", flush=True)
    trial(service.transcribe, samples)
    rng = np.random.default_rng(790)
    print("With Gaussian noise (relative PCM standard deviation 0.03)", flush=True)
    trial(service.transcribe, [(pcm + rng.normal(0, .03, pcm.size)).astype(np.float32) for pcm in samples])


if __name__ == "__main__":
    main()
