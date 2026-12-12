"""Signed push-to-talk on the existing remote command and approval boundary."""

import asyncio
import base64
import re
import threading

from core.errors import FridayError
from providers.policy import local_voice_turn
from services.voice import options, speaker
from services.voice.audio import MAX_ENCODED_BYTES, decode_clip

from .commands import fields
from .security import Denied

PATH = "/remote/v1/voice"
MAX_BODY = MAX_ENCODED_BYTES + 964
_recognizing = threading.Lock()


def arguments(args):
    fields(args, ("audio",), ("speak",))
    encoded = args.pop("audio")
    speak = args.get("speak", False)
    if len(args) > 1 or type(speak) is not bool:
        raise Denied("invalid_arguments")
    try:
        return dict(samples=decode_clip(encoded), speak=speak)
    except ValueError:
        raise Denied("invalid_voice_clip") from None


def _recognize(samples):
    from services.voice.stt import stt

    try:
        if not _recognizing.acquire(blocking=False):
            raise Denied("voice_busy")
        try:
            score = speaker.match_score(samples)
            text = stt.transcribe(samples, log=False)
            return text[:4000], score if text else None
        finally:
            _recognizing.release()
    finally:
        samples.fill(0)


async def transcribe(service, device, args):
    try:
        text, score = await asyncio.to_thread(_recognize, args["samples"])
    except FridayError:
        raise Denied("local_voice_unavailable") from None
    return dict(text=text, score=score, speak=args["speak"])


_TARGETS = (
    (r"lock (?:the |my )?(?:laptop|computer|pc)", "lock_pc", None),
    (r"(?:sleep|put) (?:the |my )?(?:laptop|computer|pc)(?: to sleep)?", "sleep_pc", None),
    (r"open (.+)", "open_app", "name"),
    (r"send (?:a )?message (.+)", "send_message", "text"),
    (r"delete note (\d{1,6})", "delete_note", "number"),
    (r"clear (?:my |all )?notes", "clear_notes", None),
    (r"(?:start )?focus(?: (\d{1,4})(?: minutes?)?)?", "start_focus", "minutes"),
    (r"stop focus", "stop_focus", None),
    (r"(?:show |read )?(?:my )?(?:todos|to dos|tasks)", "read_todos", None),
    (r"(?:add (?:a )?note|note) (.+)", "add_note", "text"),
    (r"(?:start|set) (?:the )?scene (.+)", "set_scene", "name"),
)


def target(text):
    for pattern, command, name in _TARGETS:
        if match := re.fullmatch(pattern, text.strip(" .!?"), re.I):
            value = match[1] if name else None
            if value is not None and name in {"minutes", "number"}:
                value = int(value)
            return dict(command=command, args={name: value} if value is not None else {})
    return None


@local_voice_turn
async def respond(service, device, body, epoch, audit):
    """Use the same validated operations and approval challenge as phone controls."""
    try:
        captured = await service.command(device, dict(command="voice_command", args=body), epoch)
    finally:
        body.pop("audio", None)
    value = captured["data"]
    text, score, said = value["text"], value["score"], None
    allowed = True
    computation = None
    if not text:
        said, allowed = "I didn't hear speech. Hold the microphone button and try again.", False
    elif known := await speaker.harmless(text):
        said = known
    elif speaker.needs_confirmation(score):
        said, allowed = "I couldn't match your voice. Type the command or use the phone controls to confirm.", False
    elif effect := target(text):
        if effect["command"] == "send_message":
            said, allowed = "Type the message in the phone controls, then approve sending it.", False
        else:
            risk = service.registry.get(effect["command"]).risk
            if risk == "confirm":
                audit.update(command=effect["command"], risk=risk)
            result = await service.command(device, effect, epoch)
            if result["result"] == "approval_required":
                return result
            data = result["data"]
            said = data.get("text") or data.get("message") or "That phone command did not complete."
            allowed = result["result"] == "completed"
    else:
        result = await service.command(device, dict(command="ask", args={"text": text}), epoch)
        said = result["data"]["text"]
        allowed = result["data"].get("allow_speech", True)
        computation = result["data"].get("computation")
    service.check_epoch(epoch, device)
    reply = dict(text=said)
    if computation:
        reply["computation"] = computation
    if score is not None:
        reply["speaker_score"] = score
    if value["speak"] and allowed and await asyncio.to_thread(options.can_speak):
        from services.voice.tts import TTSError, tts

        try:
            audio = await tts.render_reply(computation["speech"] if computation else said)
            if audio and await asyncio.to_thread(options.can_speak):
                reply["audio"] = base64.b64encode(audio).decode("ascii")
        except (TTSError, OSError):
            pass  # Keep the text reply when Piper is unavailable.
    return dict(result="completed", data=reply)
