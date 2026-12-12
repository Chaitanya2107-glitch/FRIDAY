"""Local voice preferences and the shared policy for spoken output."""

from datetime import datetime
import json
import re
import sqlite3

from core.config import config
from core.logger import logger
from services import settings_store

VOICE_NAME = re.compile(r"[a-z]{2,3}_[A-Z]{2}-[A-Za-z0-9_]+-(?:x_low|low|medium|high)")
DEFAULTS = dict(microphone=True, muted=False, verify_speaker=False, sensitivity=.5, cooldown=2.)
SPEAKER_WARNING = "A recording can fool voice matching. Risky actions still need their usual confirmation."


def directory():
    return config.MEMORY_DIR / "piper"


def voices():
    return sorted(path.stem for path in directory().glob("*.onnx")
                  if VOICE_NAME.fullmatch(path.stem) and path.with_suffix(".onnx.json").is_file())


def _path():
    return config.MEMORY_DIR / "voice-settings.json"


def _validate(value):
    if (not isinstance(value, dict) or set(value) - (DEFAULTS.keys() | {"voice"})
            or any(type(value.get(key, False)) is not bool for key in ("microphone", "muted", "verify_speaker"))
            or type(value.get("sensitivity", .5)) not in (float, int)
            or not .05 <= value.get("sensitivity", .5) <= .95
            or type(value.get("cooldown", 2.)) not in (float, int)
            or not 0 <= value.get("cooldown", 2.) <= 30
            or "voice" in value and (not isinstance(value["voice"], str) or not VOICE_NAME.fullmatch(value["voice"]))):
        raise ValueError("Check the voice, wake sensitivity (0.05–0.95), and cooldown (0–30 seconds).")
    return value


def load():
    defaults = DEFAULTS | {"voice": config.PIPER_VOICE}
    try:
        return defaults | _validate(json.loads(_path().read_text(encoding="utf-8")))
    except FileNotFoundError:
        return defaults
    except (OSError, ValueError):
        return defaults | dict(microphone=False, muted=True, verify_speaker=True)


def save(**changes):
    with settings_store.lock:
        if "voice" in changes and changes["voice"] not in voices():
            raise ValueError("Select an installed Piper voice.")
        value = _validate(load() | changes)
        settings_store.save(_path(), value)
    if value["muted"]:
        from services.voice.tts import tts

        tts.stop()
    return value


def _during_class(now):
    from services.schedule_adapter import classes_on

    return any(row.start and row.end and row.start.replace(tzinfo=now.tzinfo) <= now
               < row.end.replace(tzinfo=now.tzinfo) for row in classes_on(now.date()))


def can_speak(*, urgent=False, present=None, now=None):
    if load()["muted"]:
        return False
    if urgent:
        return True
    from services.mind import state

    try:
        now = now or datetime.now()
        if present is None:
            from services.quiet_mode import enabled

            if enabled() or state.focus_state()[2]:
                return False
            present = state.snapshot(now)
        presence = present.get("presence", {})
        return not (present.get("quiet") or present.get("focus")
                    or present.get("rhythm", {}).get("phase") == "asleep"
                    or presence.get("state") in {"asleep", "in_class"} and presence.get("confidence", 0) >= .6
                    or _during_class(now))
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
        logger.debug("Spoken output held while quiet state is unavailable (%s)", type(error).__name__)
        return False
