"""
interfaces/api/routes/chat.py

The chat endpoint — the core of Phase 1.

FLOW FOR EVERY REQUEST:
  1. Receive user message
  2. Load recent conversation history from memory
  3. Call the active AI provider
  4. Save both messages (user + assistant) to memory
  5. Return the response

This file stays thin. Business logic belongs in services, not here.
"""

import asyncio

from fastapi import APIRouter
from pydantic import BaseModel, Field

from core.config import config
from core.logger import logger
from core.errors import MemoryError, ModelUnavailable
from providers.base_provider import Message
from providers.failover import complete_with_failover, is_quick_chat
from providers.registry import list_providers
from services.memory.sqlite_memory import MemoryService
from services.memory.semantic import semantic_memory
from services.memory.notes import is_note
from services.mind import humour, replies, talk
from services.automation.intent import (
    cancel_pending_confirmation,
    is_awaiting_confirmation,
    try_system_action,
)
from services.search.web_search import build_search_context
from services.files.assistant import build_file_context
from services.automation import command_cache
from services.voice.tts import tts
from interfaces.api.routes.voice import _speak_in_background
from services.vision.screen import ask_about_screen, extract_screen_question
from services.computer.agent import computer_agent, is_computer_command
from services.automation.intent import remote_request
from services.automation.command_words import rephrase_command
from services.telegram import commands as telegram_commands
from services.mind import cognition as cognition_service, cognition_commands
from services.computation.commands import match_command as computation_command


router = APIRouter()

# One memory instance shared across all requests in this process
_memory = MemoryService()


@router.get("/automation/status")
async def automation_status():
    from services.browser.service import automation
    if remote_request.get():
        return {"active": False, "state": "unavailable", "response": "Laptop only.", "awaiting_reply": False}
    reply = automation.status()
    return {"active": automation.active, "job_id": automation.job.id if automation.job else None,
            "state": automation.job.state if automation.job else "idle",
            "response": reply.message, "awaiting_reply": reply.awaiting_reply}


# ── Request / Response schemas ────────────────────────────────────────────────

class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=4000, description="The user's message")
    provider: str | None = Field(
        None,
        description="Override the active provider for this request only. "
                    "Options: openrouter | anthropic | openai | ollama"
    )
    max_tokens: int = Field(500, ge=1, le=4000)
    speak: bool = Field(False, description="Say the reply out loud too (the tray's \"Speak typed replies\" option)")


class ChatResponse(BaseModel):
    private: bool = False  # desktop must not persist/mirror private phone replies
    allow_speech: bool = True
    response: str
    provider: str  # the provider that actually answered (may be a fallback)
    model: str
    tokens_used: int
    action_success: bool | None = None  # None = normal chat reply, not a system action
    awaiting_reply: bool = False  # FRIDAY asked a yes/no question and is waiting for the answer
    # Text/keys for the client to type into the app the user is using (see services/automation/keyboard.py)
    keyboard: list[dict] = []
    automation_job: str | None = None
    computation: dict | None = None
    odds: dict | None = None


class HistoryItem(BaseModel):
    role: str
    content: str


# ── Endpoints ─────────────────────────────────────────────────────────────────

@router.post("/chat", response_model=ChatResponse)
@cognition_service.turn("chat")
async def chat(request: ChatRequest):
    """
    Main chat endpoint.
    Send a message, get a response. Memory is handled automatically.
    """
    from services.activity import reconstruct
    from services.mind import milestones, routine, wagers
    if record_reply := await milestones.command(request.message):
        ok, message = record_reply
        return ChatResponse(response=message, provider='local', model='milestones', tokens_used=0,
                            private=True, allow_speech=False, action_success=ok)
    if wager_reply := await wagers.command(request.message):
        ok, message = wager_reply
        return ChatResponse(response=message, provider='local', model='wagers', tokens_used=0,
                            private=True, allow_speech=False, action_success=ok)
    if routine_reply := await routine.local_command(request.message):
        ok, message = routine_reply
        return ChatResponse(response=message, provider='local', model='routine', tokens_used=0,
                            private=True, allow_speech=False, action_success=ok)
    if reconstruct.match(request.message) is not None:
        return ChatResponse(response=reconstruct.LOCAL_ONLY, provider='local', model='activity_timeline', tokens_used=0,
                            private=True, allow_speech=False, action_success=False)

    from services import ocr_commands, scene_runtime, upgrade
    from services.plugin_runtime import try_clipboard
    from services.remote.context import remote_origin
    from services.study.commands import try_command as try_study
    from services.mind.emotion import observe_owner_interaction
    from services.mind.tells import chat_confirmation
    from services.mind import odds

    if (reference := odds.match(request.message)) is not None:
        estimate = await asyncio.to_thread(odds.run, reference)
        return ChatResponse(response=estimate.text, provider='local', model='odds', tokens_used=0, private=True,
                            allow_speech=False, action_success=estimate.ok, odds=estimate.card)

    if labelled := await chat_confirmation(request.message):
        return ChatResponse(response=labelled, provider='local', model='tells', tokens_used=0,
                            private=True, allow_speech=False)
    if await observe_owner_interaction(request.message):
        return ChatResponse(response='', provider='local', model='emotional_residue', tokens_used=0,
                            private=True, allow_speech=False)
    is_remote = remote_request.get() or remote_origin.get()
    if not is_remote and milestones.collecting():
        await asyncio.to_thread(milestones.note_first, 'chat', 'chat')
    for model, handler in (('screen_ocr', ocr_commands.try_command), ('work_order', upgrade.try_command),
                           ('study', try_study), ('smart_clipboard', try_clipboard)):
        if local := await handler(request.message, remote=is_remote):
            if request.speak and local.speech != '':
                _speak_in_background(local.speech or local.message, cache=False, local_only=True)
            return ChatResponse(response=local.message, provider='local', model=model, tokens_used=0, private=True,
                                allow_speech=local.speech != '', action_success=local.success, computation=local.computation)
    from services.mind import coaching_commands, care_safeguard
    coaching = await coaching_commands.try_command(request.message)
    if coaching is not None:
        await scene_runtime.dismiss_protocol()
        if coaching.message != care_safeguard.RESPONSE:
            cognition_service.reply(coaching.message, safe_text=coaching_commands.PRIVATE_MEMORY)
        if request.speak and coaching.speech:
            _speak_in_background(coaching.speech, cache=False, local_only=True)
        return ChatResponse(response=coaching.message, provider='local', model='coaching', tokens_used=0,
                            private=True, allow_speech=bool(coaching.speech), action_success=coaching.success,
                            awaiting_reply=coaching_commands.pending())
    from services.mind import graph_commands
    if graph_result := await graph_commands.try_command(request.message, remote=remote_request.get()):
        await scene_runtime.dismiss_protocol()
        cancel_pending_confirmation()
        cognition_service.reply(graph_result.message, safe_text=graph_commands.PRIVATE_MEMORY)
        if request.speak and graph_result.speech != '':
            _speak_in_background(graph_result.message, cache=False, local_only=True)
        return ChatResponse(response=graph_result.message, provider='local', model='life_graph', tokens_used=0,
                            private=True, allow_speech=graph_result.speech != '', action_success=graph_result.success)
    from services.remote.context import conversation_only
    if conversation_only.get():
        if computation_command(request.message):
            from services.computation.commands import run
            calculation = await asyncio.to_thread(run, request.message)
            return ChatResponse(response=calculation.message, provider="local", model="computation_engine",
                                tokens_used=0, action_success=calculation.success, private=True,
                                computation=calculation.computation)
        from services.remote.conversation import answer
        result = await answer(request.message)
        return ChatResponse(response=result.content, provider=result.provider, model=result.model,
                            tokens_used=result.tokens_used, private=True, allow_speech=replies.speech_allowed(result))
    if protocol := await scene_runtime.try_protocol(request.message):
        cognition_service.reply(protocol.message, safe_text=protocol.memory_message)
        if request.speak and protocol.speech:
            _speak_in_background(protocol.speech, cache=False, local_only=True)
        return ChatResponse(response=protocol.message, provider='local', model='protocols', tokens_used=0,
                            private=True, action_success=protocol.success, allow_speech=protocol.speech != '',
                            awaiting_reply=is_awaiting_confirmation())
    from services.mind import writers_room
    if review := await writers_room.handle(request.message, remote=remote_request.get()):
        return ChatResponse(response=review.message, provider="local", model="writers_room", tokens_used=0,
                            private=True, allow_speech=False, action_success=review.success)
    from services.presence.commands import try_command as presence_command
    presence_result = await presence_command(request.message)
    if presence_result is not None:
        cognition_service.reply(presence_result.message, safe_text=presence_result.memory_message)
        return ChatResponse(response=presence_result.message, provider='local', model='presence', tokens_used=0,
                            private=True, action_success=presence_result.success, awaiting_reply=is_awaiting_confirmation())
    from services.remote.companion_commands import try_command as companion_command
    companion = await companion_command(request.message)
    if companion is not None:
        cognition_service.reply(companion.message, safe_text=companion.memory_message)
        return ChatResponse(response=companion.message, provider='local', model='companion', tokens_used=0,
                            private=True, action_success=companion.success)
    from services.activity import phone_commands
    from services.mind import talk
    phone_answer = phone_commands.pending_reply(request.message)
    if phone_commands.match_command(request.message) or phone_answer:
        if phone_commands.match_command(request.message):
            local_phone = await phone_commands.handle(request.message)
            answer_text = local_phone.message
        else:
            talk.hear(request.message)
            answer_text = 'Your phone-pattern answer was handled locally.'
        cognition_service.reply(answer_text, safe_text=phone_commands.PRIVATE_MEMORY)
        return ChatResponse(response=answer_text, provider='local', model='phone_activity', tokens_used=0, private=True)
    from services.remote.local import try_command as try_remote_command
    remote_result = await try_remote_command(request.message)
    if remote_result is not None:
        return ChatResponse(response=remote_result.message, provider='local', model='system_control',
                            tokens_used=0, private=True, action_success=remote_result.success)
    logger.info(f"Chat request received — provider override: {request.provider or 'none'}")
    from services.briefing_runtime import try_command as try_briefing
    local_brief = await try_briefing(request.message, remote=remote_request.get())
    if local_brief is not None:
        cognition_service.reply(local_brief.message, safe_text=local_brief.memory_message)
        return ChatResponse(response=local_brief.message, provider='local', model='briefings', tokens_used=0,
                            private=True, action_success=local_brief.success)
    from services.plugin_runtime import try_private_search
    result = await try_private_search(request.message, remote=remote_request.get())
    if result is not None:
        cognition_service.reply(result.message, safe_text='Local search handled privately.')
        return ChatResponse(response=result.message, provider='local', model='semantic_search', tokens_used=0,
                            private=True, action_success=result.success)
    from services import activity_plugin
    scene_runtime.begin_turn()
    local_scene = await scene_runtime.try_command(request.message, remote=remote_request.get())
    if local_scene is not None:
        cognition_service.reply(local_scene.message, safe_text=scene_runtime.PRIVATE_MEMORY)
        if request.speak and local_scene.speech:
            _speak_in_background(local_scene.speech, cache=False, local_only=True)
        return ChatResponse(response=local_scene.message, provider='local', model='focus_scenes', tokens_used=0,
                            private=True, action_success=local_scene.success, awaiting_reply=scene_runtime.pending())
    activity_plugin.begin_turn()
    result = await activity_plugin.try_command(request.message, remote=remote_request.get())
    if result is not None:
        cognition_service.reply(result.message, safe_text=activity_plugin.PRIVATE_MEMORY)
        if request.speak and result.speech:
            _speak_in_background(result.speech, cache=False, local_only=True)
        return ChatResponse(response=result.message, provider='local', model='activity', tokens_used=0,
                            private=True, action_success=result.success)
    from services.phone import commands as phone_commands
    if phone_commands.private_turn(request.message):
        result = await phone_commands.handle(request.message, request.provider or config.ACTIVE_PROVIDER)
        cognition_service.reply(result.message, safe_text=result.memory_message)
        if request.speak:
            _speak_in_background(result.message, cache=False)
        return ChatResponse(response=result.message, provider="local", model="system_control", tokens_used=0, private=True,
                            action_success=result.success, awaiting_reply=is_awaiting_confirmation())
    from services.screen_watch import commands as screen_commands
    result = await screen_commands.handle(request.message, remote=remote_request.get())
    if result is not None:
        cognition_service.reply(result.message, safe_text=screen_commands.PRIVATE_MEMORY)
        if request.speak and result.speech != "":
            _speak_in_background(result.speech or result.message, cache=False, local_only=True)
        return ChatResponse(response=result.message, provider="local", model="system_control", tokens_used=0, private=True,
                            action_success=result.success, allow_speech=result.speech != "")
    from services.mind import app_verification
    from services.activity.log import activity_log
    result = await app_verification.handle(request.message, activity_log, remote=remote_request.get())
    if result is not None:
        app_verification.mark_returned(result.message, remote=remote_request.get())
        cognition_service.reply(result.message, safe_text=result.memory_message)
        if request.speak and result.speech != "":
            _speak_in_background(result.speech or result.message, cache=False)
        return ChatResponse(response=result.message, provider="local", model="system_control", tokens_used=0,
                            action_success=result.success, awaiting_reply=app_verification.awaiting(),
                            allow_speech=result.speech != "")
    from services.browser.commands import match_command as automation_command
    if automation_command(request.message):
        from services.browser.service import automation
        from services.mind import conversation_context
        await asyncio.to_thread(conversation_context.retire_dialogue, remote=remote_request.get())
        if not remote_request.get():
            cancel_pending_confirmation()
        if not remote_request.get() and computer_agent.session is not None:
            computer_agent.cancel()
        reply = await automation.handle(request.message, request.provider or config.ACTIVE_PROVIDER)
        cognition_service.reply("Automation task response")
        return ChatResponse(response=reply.message, provider="local", model="automation_task",
                            tokens_used=0, action_success=reply.success, awaiting_reply=reply.awaiting_reply,
                            automation_job=automation.job.id if reply.success and automation.job else None)
    if not remote_request.get():
        from services.browser.service import automation
        automation.abandon_pending()
    from services.mind import conversation_context
    brief_turn = await asyncio.to_thread(conversation_context.observe, request.message, remote=remote_request.get())

    # Computer tasks have their own ephemeral context. Keep their screen data,
    # proposed typing and user task out of history, learning, search and TTS caches.
    if is_computer_command(request.message):
        provider_name = request.provider or config.ACTIVE_PROVIDER
        if config.AI_ASSIST_ONLY:
            from services.mind.replies import REMARKS
            return ChatResponse(response=REMARKS["computer"], provider="local", model="friday",
                                tokens_used=0, action_success=False)
        if remote_request.get():
            return ChatResponse(response="Computer tasks are available at the laptop's command bar only.",
                                provider=provider_name, model="computer_agent", tokens_used=0, action_success=False)
        cancel_pending_confirmation()
        reply = await computer_agent.handle(request.message, provider_name)
        return ChatResponse(response=reply.message, provider=reply.provider or provider_name, model="computer_agent",
                            tokens_used=reply.tokens_used, action_success=reply.success, awaiting_reply=reply.awaiting_reply, private=True)
    # Switching to another command cancels any old desktop proposal. A later yes
    # cannot apply to something the user is no longer reviewing.
    if not remote_request.get() and computer_agent.session is not None:
        computer_agent.cancel()

    # 1. Load recent history from memory
    try:
        history_dicts = _memory.get_recent_history()
    except Exception as e:
        raise MemoryError(f"Could not load conversation history: {e}")

    # 2. Build message list: history + new user message
    messages = [
        Message(role=m["role"], content=m["content"])
        for m in history_dicts
    ]
    messages.append(Message(role="user", content=request.message))

    # 3. Pick provider
    provider_name = request.provider or config.ACTIVE_PROVIDER

    # Checked first: "look up X" would otherwise be classified as a Chrome search,
    # and "look at my screen" as a command.
    from services.mind import workspace_commands, reasoning_commands
    command_message = rephrase_command(request.message)
    cognition_command = (cognition_commands.match_command(command_message) or workspace_commands.match_command(command_message)
                         or reasoning_commands.match_command(command_message) or brief_turn)
    if not cognition_command:  # asking what she said is not an answer to her pending question
        humour.hear(request.message)
    note = is_note(command_message)  # "note look up flights" is saved, not searched
    telegram_command = telegram_commands.match_command(command_message)
    calculation = computation_command(request.message)
    screen_question = None if note or telegram_command or cognition_command or calculation else extract_screen_question(request.message)
    # Excerpts from the user's files or web results, for the AI to answer from
    search_context = None if screen_question or note or telegram_command or cognition_command or calculation else (
        await build_file_context(request.message) or await build_search_context(request.message)
    )
    if screen_question or search_context:
        cancel_pending_confirmation()

    system_result = None
    if not (screen_question or search_context):
        system_result = await try_system_action(request.message, provider_name)
    if system_result is not None and scene_runtime.private_turn():
        cognition_service.reply(system_result.message, safe_text=scene_runtime.PRIVATE_MEMORY)
        if request.speak and system_result.speech != "":
            _speak_in_background(system_result.speech or system_result.message, cache=False, local_only=True)
        return ChatResponse(response=system_result.message, provider='local', model='focus_scenes', tokens_used=0,
                            private=True, action_success=system_result.success, awaiting_reply=scene_runtime.pending())
    if system_result is not None and activity_plugin.private_turn():
        cognition_service.reply(system_result.message, safe_text=activity_plugin.PRIVATE_MEMORY)
        if request.speak and system_result.speech != "":
            _speak_in_background(system_result.speech or system_result.message, cache=False, local_only=True)
        return ChatResponse(response=system_result.message, provider='local', model='activity', tokens_used=0,
                            private=True, action_success=system_result.success)
    if system_result is not None:
        app_verification.mark_returned(system_result.message, remote=remote_request.get())
        calculation = calculation or system_result.computation
        success, message = system_result.success, system_result.message
        if (success and not is_awaiting_confirmation()
                and system_result.memory_message is None and not system_result.keyboard
                and system_result.speech is None and system_result.repeatable):
            from services.mind.wording import command_reply
            message = await command_reply(message, provider_name)
        cognition_service.reply(message, safe_text=system_result.memory_message)
        # Forwarding is a delivery operation: its confirmation must not replace
        # the answer that a repeated request should send. Voice does not save
        # system confirmations either.
        if not telegram_command or telegram_command["action"] != "telegram_answer":
            try:
                _memory.save_message("user", request.message)
                _memory.save_message("assistant", system_result.memory_message or message)
            except Exception as e:
                logger.warning(f"Could not save system action to memory: {e}")
        if calculation:
            if request.speak and system_result.speech != "":
                _speak_in_background(system_result.speech or message, cache=False, local_only=True)
        elif system_result.speech:  # "read this" is read aloud even when typed
            _speak_in_background(system_result.speech)
        elif request.speak and system_result.speech is None:
            _speak_in_background(message, cache=system_result.memory_message is None and system_result.repeatable)
        return ChatResponse(
            response=message,
            provider="local" if calculation else provider_name,
            model="computation_engine" if calculation else "system_control",
            tokens_used=0,
            action_success=success,
            allow_speech=system_result.speech != "",
            private=system_result.memory_message is not None,
            awaiting_reply=is_awaiting_confirmation() or conversation_context.awaiting_reply(remote=remote_request.get())
            or (not remote_request.get() and app_verification.awaiting()),
            keyboard=list(system_result.keyboard),
            computation=system_result.computation,
        )

    if not (cognition_command or screen_question or search_context):
        from services.screen_watch import companion
        private_reply = await companion.answer(request.message, messages[:-1], remote=remote_request.get(),
                                                max_tokens=request.max_tokens)
        if private_reply is not None:
            cognition_service.reply(private_reply.content, safe_text=companion.PRIVATE_MEMORY)
            allow_speech = replies.speech_allowed(private_reply)
            if request.speak:
                text = private_reply.content if allow_speech else "The screen interpretation is in chat."
                _speak_in_background(text, cache=False, local_only=True)
            return ChatResponse(response=private_reply.content, provider=private_reply.provider,
                                model=private_reply.model, tokens_used=private_reply.tokens_used, private=True,
                                allow_speech=allow_speech)
    if not remote_request.get() and not (cognition_command or screen_question or search_context):
        talk.hear(request.message)
    # 4. Call the AI — other configured providers are tried if this one fails
    if not (screen_question or search_context) and replies.remark_kind(request.message):
        result = await replies.answer(request.message, provider_name, model_assist=False)
    elif config.AI_ASSIST_ONLY or config.FRIDAY_LLM != "on":
        if config.FRIDAY_LLM == "on" and config.AI_LANGUAGE_ENABLED and not screen_question:
            from services.mind.language import answer
            result = await answer(request.message, provider_name, messages[:-1], request.max_tokens, search_context)
        else:
            from services.mind.replies import answer
            result = await answer(request.message, provider_name, search_context, bool(screen_question))
    elif screen_question:
        try:
            result = await ask_about_screen(screen_question, messages[:-1], provider_name, request.max_tokens)
        except ModelUnavailable:
            from services.mind.replies import answer
            result = await answer(request.message, provider_name, screen=True, model_assist=False)
    else:
        from services.mind import reasoning
        reasoned = await reasoning.analyze(request.message, provider_name)
        system_prompt = config.SYSTEM_PROMPT + replies.tone_instruction() + await semantic_memory.prompt_section(request.message)
        system_prompt += reasoning.questions_section(reasoned)
        if search_context:
            system_prompt += "\n\n" + search_context
        try:
            result = await complete_with_failover(
                provider_name, messages, system_prompt, request.max_tokens,
                prefer_local=is_quick_chat(request.message, provider_name, bool(search_context)),
            )
        except ModelUnavailable:
            from services.mind.replies import answer
            result = await answer(request.message, provider_name, search_context, model_assist=False)
        semantic_memory.learn_in_background(request.message, provider_name)
        humour.after_chat_reply()
    logger.info(
        f"Response received — provider: {result.provider} | model: {result.model} | tokens: {result.tokens_used}"
    )
    cognition_service.reply(result.content, public=True)

    # 5. Save both sides to memory
    try:
        _memory.save_message("user", request.message)
        _memory.save_message("assistant", result.content)
    except Exception as e:
        # Don't fail the whole request if memory save fails — just log it
        logger.warning(f"Could not save messages to memory: {e}")

    allow_speech = replies.speech_allowed(result)
    if request.speak and allow_speech:
        _speak_in_background(result.content)
    return ChatResponse(
        response=result.content,
        provider=result.provider,
        model=result.model,
        tokens_used=result.tokens_used,
        allow_speech=allow_speech,
    )


@router.get("/history", response_model=list[HistoryItem])
async def get_history(limit: int = 20):
    """Return recent conversation history."""
    try:
        return _memory.get_recent_history(limit=limit)
    except Exception as e:
        raise MemoryError(f"Could not retrieve history: {e}")


@router.delete("/history")
async def clear_history():
    """Wipe conversation history and the command/speech caches. User facts are preserved."""
    try:
        _memory.clear_history()
        from services.mind import conversation_context
        await asyncio.to_thread(conversation_context.clear)
        cognition_service.cognition.clear()
        # The caches hold wording from past messages too
        command_cache.clear()
        tts.clear_cache()
        logger.info("Conversation history cleared")
        return {"message": "Conversation history cleared."}
    except Exception as e:
        raise MemoryError(f"Could not clear history: {e}")


@router.get("/memory/facts")
async def get_facts():
    """Return all stored user facts."""
    try:
        return _memory.get_all_facts()
    except Exception as e:
        raise MemoryError(f"Could not retrieve facts: {e}")


@router.post("/memory/facts")
async def save_fact(key: str, value: str):
    """Store a user fact manually."""
    try:
        _memory.save_fact(key, value)
        logger.info(f"Fact saved: {key} = {value}")
        return {"message": f"Saved: {key} = {value}"}
    except Exception as e:
        raise MemoryError(f"Could not save fact: {e}")


@router.get("/providers")
async def get_providers():
    """Return available providers and which one is currently active."""
    return {
        "active": config.ACTIVE_PROVIDER,
        "available": list_providers(),
    }
