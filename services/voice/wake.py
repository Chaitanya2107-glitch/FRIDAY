"""Optional openWakeWord standby. Wake history records counts and timing only."""

import json
import re
import threading
import time
from collections import deque
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import NamedTuple

from core.config import config
from core.errors import FridayError
from core.logger import logger
from services.voice import options
from services.voice.audio import BargeIn
from services.voice.recorder import _open_microphone, _speech_segments, finish_command, recorder

MAX_UTTERANCE_SECONDS = 12
TAKEOVER_SECONDS = 2
LOG_PATH = config.MEMORY_DIR / "wake_log.jsonl"  # tests point this elsewhere
STATS_DAYS = 7


class WakeTimeout(FridayError):
    """Nobody said the wake phrase before the auto-off time."""


class Wake(NamedTuple):
    command: str       # what followed the wake phrase ("" = nothing yet)
    interrupted: bool
    score: float | None = None


def _phrase_pattern(phrase: str) -> str:
    words = [re.escape(w) if w != "friday" else r"fri\s?day" for w in phrase.lower().split()]
    return r"[\s,.!?:;-]*".join(words)


def match_wake(
    text: str, phrases: list[str] | None = None, anywhere: bool = False, friday_is_saying: list[str] = (),
) -> str | None:
    """
    The command after a wake phrase at the start of `text` ("" if nothing followed),
    or None if `text` doesn't start with one. "Hey, Friday. Work mode." → "Work mode."
    anywhere=True (said over FRIDAY's voice): the phrase may come anywhere; the last one
    counts. A phrase in `friday_is_saying` (FRIDAY's own words right now) never counts.
    """
    phrases = config.wake_phrases() if phrases is None else phrases
    for phrase in phrases:
        pattern = rf"{_phrase_pattern(phrase)}\b[\s,.!?:;-]*"
        if not anywhere:
            match = re.match(rf"^\W*{pattern}", text, re.IGNORECASE)
        elif any(re.search(rf"\b{pattern}", said, re.IGNORECASE) for said in friday_is_saying):
            continue
        else:
            match = next(reversed(list(re.finditer(rf"(?<!\w){pattern}", text, re.IGNORECASE))), None)
        if match:
            return text[match.end():].strip()
    return None


class WakeListener:
    def __init__(self):
        self._busy = threading.Lock()
        self.armed = threading.Event()
        self._keyword = None

    def wait(
        self,
        cancelled: Callable[[], bool],
        timeout_seconds: float,
        paused: Callable[[], bool],
        friday_speech: Callable[[], list[str]] = list,
        interrupt: Callable[[], None] = lambda: None,
    ) -> Wake | None:
        from services.voice.keyword import Keyword, KeywordUnavailable

        if not self._busy.acquire(timeout=TAKEOVER_SECONDS):
            raise FridayError("Already listening for Friday.", status_code=409)
        try:
            if cancelled():
                return None
            if not options.load()["microphone"]:
                raise FridayError("The microphone is off in Voice settings.", status_code=403)
            if self._keyword is None:
                try:
                    self._keyword = Keyword()
                except KeywordUnavailable as error:
                    raise FridayError("Install a Friday wake model or use Ctrl+Alt+Space to talk.",
                                      status_code=503) from error
            deadline = time.monotonic() + timeout_seconds
            while not cancelled():
                if time.monotonic() >= deadline:
                    raise WakeTimeout("Nobody said Friday.", status_code=408)
                if paused():
                    time.sleep(.05)
                    continue
                try:
                    with _open_microphone() as read_chunk:
                        woke = self._listen(read_chunk, cancelled, deadline, paused, friday_speech, interrupt)
                except FridayError as error:
                    if error.status_code == 409 and paused():
                        continue
                    raise
                if woke is not None:
                    return woke
            return None
        finally:
            self.armed.clear()
            self._busy.release()

    def _listen(self, read_chunk, cancelled, deadline, paused, friday_speech, interrupt):
        from services.voice.stt import stt

        history = deque(maxlen=15)
        self._keyword.reset()
        barge = BargeIn(lambda pcm: _speech_segments(pcm, minimum=160), fast_stop=stt.stop_word)
        lag = getattr(read_chunk, "latency", 0.)
        while not (cancelled() or paused()):
            if time.monotonic() >= deadline:
                raise WakeTimeout("Nobody said Friday.", status_code=408)
            chunk = read_chunk()
            if cancelled() or paused():
                return None
            if friday_speech():
                _, hit, _ = barge.feed(chunk, end=time.monotonic() - lag)
                history.clear()
                if hit:
                    self.armed.set()
                    interrupt()
                    return self._capture(read_chunk, (*barge.recent,), cancelled, paused, barge, interrupted=True)
                continue
            history.append(chunk)
            prefs = options.load()
            if self._keyword.predict(chunk, prefs["sensitivity"], prefs["cooldown"]):
                self.armed.set()
                return self._capture(read_chunk, (*history,), cancelled, paused, barge)
        return None

    @staticmethod
    def _capture(read_chunk, initial, cancelled, paused, barge, *, interrupted=False):
        from services.voice.stt import stt

        stream = stt.stream()
        stopped = lambda: cancelled() or paused()
        lag = getattr(read_chunk, "latency", 0.)

        def read():
            chunk = read_chunk()
            if interrupted:
                chunk, _, _ = barge.feed(chunk, end=time.monotonic() - lag)
            return chunk
        try:
            audio = recorder._capture(read, stream=stream, initial=initial, stopped=stopped, limit=MAX_UTTERANCE_SECONDS)
            if stopped():
                audio.fill(0)
                return None
            text, score = finish_command(audio, stream)
        finally:
            stream.cancel()
        command = match_wake(text, phrases=[*config.wake_phrases(), "he friday", "friday"])
        if command is None and interrupted:
            command = text
        if not interrupted and not command:
            # A separate command can follow a bare wake without closing the stream first.
            stream = stt.stream()
            try:
                audio = recorder._capture(read, stream=stream, stopped=stopped, limit=3.)
                if stopped():
                    audio.fill(0)
                    return None
                command, score = finish_command(audio, stream)
            finally:
                stream.cancel()
        return Wake(command, interrupted, score)


def record(mistake: bool, interrupted: bool = False, now: datetime | None = None) -> None:
    """Log one wake: when, and whether it was a mistake — never what was heard."""
    entry = {"at": (now or datetime.now()).isoformat(timespec="seconds"), "mistake": mistake, "interrupted": interrupted}
    try:
        with LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
    except OSError as e:
        logger.warning(f"Couldn't log the wake: {e}")


def stats(now: datetime | None = None) -> str:
    since = ((now or datetime.now()) - timedelta(days=STATS_DAYS)).isoformat()
    try:
        entries = [json.loads(line) for line in LOG_PATH.read_text(encoding="utf-8").splitlines() if line.strip()]
    except (OSError, ValueError):
        entries = []
    recent = [e for e in entries if e.get("at", "") >= since]
    if not recent:
        return f"\"Hey Friday\" hasn't woken me in the last {STATS_DAYS} days."
    mistakes = sum(1 for e in recent if e.get("mistake"))
    return (f"In the last {STATS_DAYS} days \"Hey Friday\" woke me {len(recent)} time{'s' if len(recent) != 1 else ''}; "
            f"{mistakes} {'was a mistake' if mistakes == 1 else 'were mistakes'} ({round(100 * mistakes / len(recent))}%).")


wake_listener = WakeListener()
