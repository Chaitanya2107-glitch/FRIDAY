"""Desktop microphone requests, local command replies and playback handoff."""

import asyncio
import contextvars
import re
import threading

from fastapi import APIRouter
from pydantic import BaseModel, Field

from core.config import config
from core.logger import logger
from core.errors import MemoryError, FridayError, ModelUnavailable, ProviderError
from providers.base_provider import Message
from providers.failover import complete_with_failover, is_quick_chat
from services.memory.sqlite_memory import MemoryService
from services.memory.semantic import semantic_memory
from services.voice.recorder import record_command, recorder
from services.voice import options, speaker
from services.voice.local_replies import VoiceResponse, local_reply
from providers.policy import local_voice_turn
from services.voice.conversation import END_REPLY, START_REPLY, match_conversation
from services.automation.command_words import rephrase_command
from services.voice.tts import tts
from services.voice import wake as wake_log
from services.voice.conversation_input import conversation_input
from services.voice.wake import wake_listener
from services.automation.intent import (
    cancel_pending_confirmation,
    is_awaiting_confirmation,
    try_system_action,
    remote_request,
)
from services.search.web_search import VOICE_SEARCH_REPLY, build_search_context
from services.files.assistant import build_file_context
from services.vision.screen import ask_about_screen, extract_screen_question
from services.memory.notes import is_note
from services.mind import humour, replies, talk
from services.mind.emotion import observe_owner_interaction
from services.telegram import commands as telegram_commands
from services.mind import cognition as cognition_service, cognition_commands
from services.computation.commands import match_command as computation_command

router = APIRouter()

_memory = MemoryService()

_speech_tasks: set[asyncio.Task] = set()
_speech_generation = contextvars.ContextVar("voice_speech_generation", default=None)
_conversation_request = asyncio.Lock()

_listen_cancelled = threading.Event()
_listen_discarded = threading.Event()  # stopped because the answer was typed instead: drop the audio
# "Hey Friday" sessions the user switched off (POST /voice/wake/stop). One id per
# time it's switched on, so a stop that lands just before the next wait still counts.
_stopped_wake_sessions: set[str] = set()


class VoiceRequest(BaseModel):
    barge_in: bool = Field(False, description="Conversation mode: retain spoken interruptions during reply playback.")
    monitor_playback: bool = False
    provider: str | None = Field(None, description="Provider preference for this request.")
    max_tokens: int = Field(500, ge=1, le=4000)
    speak: bool = Field(True, description="Request spoken replies when the current state allows them.")
    after_speech: bool = Field(False, description="Wait for FRIDAY to finish speaking before listening.")


class WakeRequest(VoiceRequest):
    session: str = Field(..., min_length=1, max_length=64,
                         description="Id of this switch-on of \"Hey Friday\"; /voice/wake/stop ends it.")


class WakeStopRequest(BaseModel):
    session: str = Field(..., min_length=1, max_length=64)


def _speak_in_background(text: str, cache: bool = False, *, local_only: bool = False) -> None:
    generation = _speech_generation.get()
    if generation is None:
        generation = tts.generation
    async def speak():
        try:
            if tts.generation != generation:
                return
            if local_only:
                await tts.speak(text, cache=False, expected_generation=generation, local_only=True)
            else:
                await tts.speak(text, cache=cache, expected_generation=generation)
        except Exception as e:
            logger.warning(f"Couldn't speak the reply: {e}")

    task = asyncio.create_task(speak())
    _speech_tasks.add(task)
    task.add_done_callback(_speech_tasks.discard)


async def _wait_until_done_speaking() -> bool:
    """Wait for FRIDAY to finish speaking. Returns False if the listen was cancelled meanwhile."""
    while _speech_tasks and not _listen_cancelled.is_set():
        await asyncio.wait(list(_speech_tasks), timeout=0.1)
    return not _listen_cancelled.is_set()


@router.post("/voice", response_model=VoiceResponse)
async def voice(request: VoiceRequest):
    """Listen until the hotkey or voice activity detection ends the turn."""
    if request.barge_in:
        return await _conversation_voice(request)
    await asyncio.to_thread(conversation_input.stop)
    logger.info(f"Voice request — listening | speak: {request.speak} | after speech: {request.after_speech}")
    _listen_cancelled.clear()
    _listen_discarded.clear()

    if request.after_speech:
        if not await _wait_until_done_speaking():
            raise FridayError("Stopped listening.", status_code=409)
    else:
        tts.stop()  # the user wants to talk — don't talk over them, or record FRIDAY's own voice

    transcription, score = await _record_command()
    if _listen_discarded.is_set():
        raise FridayError("Stopped listening.", status_code=409)
    return await _monitored_reply(transcription, request, score)


async def _monitored_reply(transcription, request, score):
    if not (request.monitor_playback and request.speak and await asyncio.to_thread(options.can_speak)):
        return await _reply(transcription, request, score)
    generation = _speech_generation.set(tts.generation)
    monitor = conversation_input.start(replying=True)
    try:
        result = await _reply(transcription, request, score)
    except BaseException:
        await asyncio.to_thread(conversation_input.stop)
        raise
    finally:
        _speech_generation.reset(generation)
    if result.awaiting_reply or result.conversation:
        await asyncio.to_thread(conversation_input.stop)
        return result

    async def finish():
        try:
            while _speech_tasks and not monitor.cancelled.is_set():
                await asyncio.wait(list(_speech_tasks), timeout=.1)
        finally:
            monitor.reply_finished.set()

    asyncio.create_task(finish())
    result.follow_up = monitor.identifier
    return result


@router.post("/voice/follow-up", response_model=VoiceResponse | None)
async def voice_follow_up(identifier: str, request: VoiceRequest):
    captured = await asyncio.to_thread(conversation_input.take, identifier)
    if captured is None or not captured.interrupted or not captured.text:
        return None
    if _means_stop_talking(captured.text):
        await _observe_interrupt(captured.text, captured.score)
        return None
    return await _monitored_reply(captured.text, request, captured.score)


async def _conversation_voice(request):
    if _conversation_request.locked():
        raise FridayError("Another conversation turn is already listening.", status_code=409)
    async with _conversation_request:
        _listen_cancelled.clear()
        _listen_discarded.clear()
        token, monitor = None, None
        try:
            captured = await asyncio.to_thread(conversation_input.take)
            if _listen_cancelled.is_set() or _listen_discarded.is_set():
                raise FridayError("Stopped listening.", status_code=409)
            if captured.interrupted and (not captured.text or _means_stop_talking(captured.text)):
                if captured.text and await _observe_interrupt(captured.text, captured.score):
                    return _quiet_residue_reply()
                return _quick_reply(captured.text, "Listening.")
            token = _speech_generation.set(tts.generation)
            monitor = conversation_input.start(replying=True, expected_epoch=captured.epoch)
            result = await _reply(captured.text, request, captured.score)
            if result.conversation == "end":
                await asyncio.to_thread(conversation_input.stop)
            return result
        except BaseException:
            await asyncio.to_thread(conversation_input.stop)
            raise
        finally:
            if monitor:
                monitor.replying.clear()
            if token is not None:
                _speech_generation.reset(token)


@router.post("/voice/conversation/stop")
async def stop_conversation_input(silence: bool = True):
    if silence:
        _listen_cancelled.set()
        tts.stop()
    await asyncio.to_thread(conversation_input.stop)
    return {"stopped": True}


@router.post("/voice/wake", response_model=VoiceResponse)
async def voice_wake(request: WakeRequest):
    """
    Wait until someone says "Hey Friday" (only while the user has it switched on),
    then answer like /voice. "Hey Friday, work mode" answers straight away; a bare
    "Hey Friday" beeps and listens for the command.
    408 = nobody said it for WAKE_AUTO_OFF_MINUTES; 409 = switched off meanwhile.
    """
    logger.info("Listening for the wake phrase")
    wake = await asyncio.to_thread(
        wake_listener.wait, lambda: request.session in _stopped_wake_sessions, config.WAKE_AUTO_OFF_MINUTES * 60,
        lambda: recorder.is_recording, lambda: tts.saying, tts.stop,
    )
    if wake is None:
        raise FridayError("Stopped listening for 'Hey Friday'.", status_code=409)
    if wake.interrupted and _means_stop_talking(wake.command):
        # FRIDAY has already gone quiet — that was all the user wanted
        wake_log.record(mistake=False, interrupted=True)
        if await _observe_interrupt(wake.command, wake.score):
            return _quiet_residue_reply()
        return _quick_reply(wake.command, "Okay.")
    command, score = wake.command, wake.score
    if not command:
        try:
            command, score = await _record_command()
        except FridayError:
            wake_log.record(mistake=True, interrupted=wake.interrupted)  # woke, then nobody said anything
            raise
    if _words(command) in FALSE_WAKE:
        wake_log.record(mistake=True, interrupted=wake.interrupted)
        return _quick_reply(command, "Sorry — my mistake.")
    wake_log.record(mistake=False, interrupted=wake.interrupted)
    return await _reply(command, request, score)


def _quick_reply(transcription: str, text: str) -> VoiceResponse:
    return VoiceResponse(
        transcription=transcription, response=text, provider="local",
        model="system_control", tokens_used=0, action="system", action_success=True,
    )


# Said over FRIDAY ("Hey Friday, stop"): just stop talking. At other times these go
# through the normal command flow ("stop" can mean pause the music).
STOP_TALKING = {
    "stop", "stop it", "stop talking", "ok stop", "okay stop", "shut up", "be quiet", "quiet", "hush",
    "silence", "enough", "that's enough", "thats enough", "never mind", "nevermind", "cancel",
    "thank you", "thanks", "got it", "ok", "okay",
}


# Said right after a wake: it wasn't meant for FRIDAY (logged as a false wake, services/voice/wake.py)
FALSE_WAKE = {
    "false alarm", "not you", "not you friday", "sorry not you", "i wasn't talking to you", "wasn't talking to you",
    "i'm not talking to you", "not talking to you", "i was not talking to you", "wrong person", "my mistake",
}


def _words(command: str) -> str:
    return " ".join(re.findall(r"[a-z']+", command.lower().replace("’", "'")))


def _means_stop_talking(command: str) -> bool:
    return _words(command) in STOP_TALKING


async def _observe_interrupt(text, score):
    from services.mind.bond import local_ledger
    from services.mind.emotion import local_inner_weather

    weather = local_inner_weather()
    if ((weather is not None and weather.residue is not None or local_ledger() is not None)
            and not speaker.needs_confirmation(score)):
        return await observe_owner_interaction(text, interrupted=True)
    return False


def _quiet_residue_reply() -> VoiceResponse:
    return VoiceResponse(transcription='', response='', provider='local', model='emotional_residue',
                         tokens_used=0, action='system', private=True, allow_speech=False)


@router.post("/voice/wake/stop")
async def stop_wake(request: WakeStopRequest):
    """The wake-word switch turned off: stop listening for "Hey Friday"."""
    _stopped_wake_sessions.add(request.session)
    return {"stopped": True}


async def _record_command():
    transcription, score = await asyncio.to_thread(record_command)
    if not transcription:
        raise FridayError("No speech detected. Please try again.", status_code=422)  # conversation mode counts these
    return transcription, score


@local_voice_turn
async def _reply(transcription: str, request: VoiceRequest, score=None) -> VoiceResponse:
    quiet = request.speak and not await asyncio.to_thread(options.can_speak)
    if quiet:
        request = request.model_copy(update={"speak": False})
    if speaker.needs_confirmation(score):
        known = await speaker.harmless(transcription)
        if known and request.speak:
            _speak_in_background(known, local_only=True)
        text = known or "I couldn't match your voice. Type the command or use the phone's approved controls."
        return _quick_reply(transcription if known else "", text).model_copy(
            update={"private": True, "allow_speech": bool(known) and not quiet, "speaker_score": score}
        )
    from services.mind import milestones, routine, wagers
    if record_reply := await milestones.command(transcription):
        ok, message = record_reply
        return VoiceResponse(transcription='', response=message, provider='local', model='milestones', tokens_used=0,
                             action='system', action_success=ok, private=True, allow_speech=False, speaker_score=score)
    if wager_reply := await wagers.command(transcription):
        ok, message = wager_reply
        return VoiceResponse(transcription='', response=message, provider='local', model='wagers', tokens_used=0,
                             action='system', action_success=ok, private=True, allow_speech=False, speaker_score=score)
    if routine_reply := await routine.local_command(transcription):
        ok, message = routine_reply
        return VoiceResponse(transcription='', response=message, provider='local', model='routine', tokens_used=0,
                             action='system', action_success=ok, private=True, allow_speech=False, speaker_score=score)
    result = await _execute_reply(transcription, request)
    result.speaker_score = score
    if quiet:
        result.allow_speech = False
    if result.action == "chat" and not result.private:
        try:
            await asyncio.to_thread(_memory.save_voice_reply, result.response)
        except Exception as error:
            logger.debug("Could not save the local voice reply (%s)", type(error).__name__)
    return result


@cognition_service.turn("voice")
async def _execute_reply(transcription: str, request: VoiceRequest) -> VoiceResponse:
    from services.activity import reconstruct
    from services.mind import odds

    if reconstruct.match(transcription) is not None:
        return VoiceResponse(transcription=transcription, response=reconstruct.LOCAL_ONLY, provider='local',
                             model='activity_timeline', tokens_used=0, action='system', action_success=False,
                             private=True, allow_speech=False)

    if (reference := odds.match(transcription)) is not None:
        estimate = await asyncio.to_thread(odds.run, reference)
        return VoiceResponse(transcription=transcription, response=estimate.text, provider='local', model='odds',
                             tokens_used=0, action='system', action_success=estimate.ok, private=True, allow_speech=False)
    if await observe_owner_interaction(transcription):
        return _quiet_residue_reply()
    provider_name = request.provider or config.ACTIVE_PROVIDER
    result = await local_reply(transcription, request, provider_name, _speak_in_background)
    if result is not None:
        return result

    from services import activity_plugin, scene_runtime
    from services.mind import app_verification
    from services.browser.commands import match_command as automation_command
    if command := automation_command(transcription):
        if command.kind not in {"status", "report", "cancel"}:
            return _quick_reply("", "Type that request in the command bar to use browser automation.")
        from services.browser.service import automation
        from services.mind import conversation_context
        await asyncio.to_thread(conversation_context.retire_dialogue, remote=remote_request.get())
        if not remote_request.get():
            cancel_pending_confirmation()
        reply = await automation.handle(transcription, provider_name)
        cognition_service.reply("Automation task response")
        preview = command.kind in {"status", "report"}
        if request.speak:
            if command.kind == "report" and reply.success:
                _speak_in_background("The research report is ready in the command bar.", cache=False)
            elif not preview:
                _speak_in_background(reply.message, cache=False)
        return VoiceResponse(transcription=transcription, response=reply.message, provider="local",
                             model="automation_task", tokens_used=0, action="system",
                             action_success=reply.success, awaiting_reply=reply.awaiting_reply, allow_speech=not preview)
    if not remote_request.get():
        from services.browser.service import automation
        automation.abandon_pending()

    from services.mind import conversation_context
    brief_turn = await asyncio.to_thread(conversation_context.observe, transcription, remote=remote_request.get())

    if mode := match_conversation(transcription):  # "let's talk" / "bye": the tray starts or ends the loop
        reply = START_REPLY if mode == "start" else END_REPLY
        if request.speak:
            _speak_in_background(reply, cache=True)
        return _quick_reply(transcription, reply).model_copy(update={"conversation": mode})

    from services.mind import workspace_commands, reasoning_commands
    command_message = rephrase_command(transcription)
    cognition_command = (cognition_commands.match_command(command_message) or workspace_commands.match_command(command_message)
                         or reasoning_commands.match_command(command_message) or brief_turn)
    if not cognition_command:
        humour.hear(transcription)
    note = is_note(command_message)  # "note look up flights" is saved, not searched
    telegram_command = telegram_commands.match_command(command_message)
    calculation = computation_command(transcription)
    screen_question = None if note or telegram_command or cognition_command or calculation else extract_screen_question(transcription)
    search_context = None if screen_question or note or telegram_command or cognition_command or calculation else (
        await build_file_context(transcription, cite=False)
        or await build_search_context(transcription, cite=False)
    )
    if search_context == VOICE_SEARCH_REPLY:
        return _quick_reply("", VOICE_SEARCH_REPLY)
    if screen_question or search_context:
        cancel_pending_confirmation()

    system_result = None
    if not (screen_question or search_context):
        system_result = await try_system_action(transcription, provider_name)

    if system_result is not None and scene_runtime.private_turn():
        cognition_service.reply(system_result.message, safe_text=scene_runtime.PRIVATE_MEMORY)
        if request.speak and system_result.speech != "":
            _speak_in_background(system_result.speech or system_result.message, cache=False, local_only=True)
        return VoiceResponse(transcription=transcription, response=system_result.message, provider='local', private=True,
                             model='focus_scenes', tokens_used=0, action='system', action_success=system_result.success,
                             awaiting_reply=scene_runtime.pending())
    if system_result is not None and activity_plugin.private_turn():
        cognition_service.reply(system_result.message, safe_text=activity_plugin.PRIVATE_MEMORY)
        if request.speak and system_result.speech != "":
            _speak_in_background(system_result.speech or system_result.message, cache=False, local_only=True)
        return VoiceResponse(transcription=transcription, response=system_result.message, provider='local', private=True,
                             model='activity', tokens_used=0, action='system', action_success=system_result.success)
    if system_result is not None:
        app_verification.mark_returned(system_result.message, remote=remote_request.get())
        calculation = calculation or system_result.computation
        if (system_result.success and not is_awaiting_confirmation()
                and system_result.memory_message is None and not system_result.keyboard
                and system_result.speech is None and system_result.repeatable):
            from services.mind.wording import command_reply
            system_result = system_result._replace(message=await command_reply(system_result.message, provider_name))
        cognition_service.reply(system_result.message, safe_text=system_result.memory_message)
        logger.info("System action completed: %s", system_result.memory_message or system_result.message)
        if calculation:
            if request.speak and system_result.speech != "":
                _speak_in_background(system_result.speech or system_result.message, cache=False, local_only=True)
        elif system_result.speech is not None:  # "read this": say the text itself, not "Reading it out"
            if request.speak and system_result.speech:
                _speak_in_background(system_result.speech)
        elif request.speak:
            # Command confirmations are short and repeat, so their audio is reused —
            # except replies that show private content (they set memory_message) or
            # change every time (stats, track names).
            cache = system_result.memory_message is None and system_result.repeatable
            _speak_in_background(system_result.message, cache=cache)
        return VoiceResponse(
            transcription=transcription,
            response=system_result.message,
            provider="local",
            model="computation_engine" if calculation else "system_control",
            tokens_used=0,
            action="system",
            action_success=system_result.success,
            allow_speech=system_result.speech != "",
            private=system_result.memory_message is not None,
            awaiting_reply=is_awaiting_confirmation() or conversation_context.awaiting_reply(remote=remote_request.get())
            or (not remote_request.get() and app_verification.awaiting()),
            keyboard=list(system_result.keyboard),
            computation=system_result.computation,
        )

    try:
        history_dicts = _memory.get_recent_history()
    except Exception as e:
        raise MemoryError(f"Could not load conversation history: {e}")

    messages = [
        Message(role=m["role"], content=m["content"])
        for m in history_dicts
    ]
    if not (cognition_command or screen_question or search_context):
        from services.screen_watch import companion
        private_reply = await companion.answer(transcription, messages, remote=remote_request.get(),
                                                max_tokens=request.max_tokens)
        if private_reply is not None:
            cognition_service.reply(private_reply.content, safe_text=companion.PRIVATE_MEMORY)
            allow_speech = replies.speech_allowed(private_reply)
            if request.speak:
                text = private_reply.content if allow_speech else "The screen interpretation is in chat."
                _speak_in_background(text, cache=False, local_only=True)
            return VoiceResponse(transcription=transcription, response=private_reply.content,
                                 provider=private_reply.provider, model=private_reply.model,
                                 tokens_used=private_reply.tokens_used, action="chat", private=True, allow_speech=allow_speech)
    if not remote_request.get() and not (cognition_command or screen_question or search_context):
        talk.hear(transcription)
    if not (screen_question or search_context) and replies.remark_kind(transcription):
        result = await replies.answer(transcription, provider_name, model_assist=False)
    elif config.AI_ASSIST_ONLY or config.FRIDAY_LLM != "on":
        if config.FRIDAY_LLM == "on" and config.AI_LANGUAGE_ENABLED and not screen_question:
            from services.mind.language import answer
            result = await answer(transcription, provider_name, messages, request.max_tokens, search_context)
        else:
            from services.mind.replies import answer
            result = await answer(transcription, provider_name, search_context, bool(screen_question))
    elif screen_question:
        try:
            result = await ask_about_screen(screen_question, messages, provider_name, request.max_tokens, spoken=True)
        except ProviderError:
            from services.mind.replies import answer
            result = await answer(transcription, provider_name, screen=True, model_assist=False)
    else:
        messages.append(Message(role="user", content=transcription))
        from services.mind import reasoning
        reasoned = await reasoning.analyze(transcription, provider_name)
        system_prompt = config.SYSTEM_PROMPT + replies.tone_instruction() + await semantic_memory.prompt_section(transcription)
        system_prompt += reasoning.questions_section(reasoned)
        if search_context:
            system_prompt += "\n\n" + search_context
        try:
            result = await complete_with_failover(
                provider_name, messages, system_prompt, request.max_tokens,
                prefer_local=is_quick_chat(transcription, provider_name, bool(search_context)),
            )
        except ModelUnavailable:
            from services.mind.replies import answer
            result = await answer(transcription, provider_name, search_context, model_assist=False)
        humour.after_chat_reply()
    logger.info(f"Response received — provider: {result.provider} | model: {result.model} | tokens: {result.tokens_used}")
    cognition_service.reply(result.content)

    allow_speech = replies.speech_allowed(result)
    if request.speak and allow_speech:
        _speak_in_background(result.content)

    return VoiceResponse(
        transcription=transcription,
        response=result.content,
        provider=result.provider,
        model=result.model,
        tokens_used=result.tokens_used,
        allow_speech=allow_speech,
        action="chat",
    )


@router.post("/voice/stop")
async def stop_listening(discard: bool = False):
    """
    The voice hotkey pressed again: stop listening now — or cancel a listen that's
    still waiting for FRIDAY to finish speaking — and stop any speech.
    discard=True: the answer was typed instead, so what was recorded is thrown away.
    """
    if discard:
        _listen_discarded.set()
    _listen_cancelled.set()
    tts.stop()
    await asyncio.to_thread(conversation_input.stop)
    return {"stopped": recorder.stop()}
