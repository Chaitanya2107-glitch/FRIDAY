"""Private local commands shared by the desktop voice turn."""

from pydantic import BaseModel

from services.automation.intent import cancel_pending_confirmation, is_awaiting_confirmation, remote_request
from services.mind import cognition as cognition_service, talk


class VoiceResponse(BaseModel):
    private: bool = False
    allow_speech: bool = True
    transcription: str   # What Whisper heard you say
    response:      str   # What FRIDAY replied or did
    provider:      str   # the provider that actually answered (may be a fallback)
    model:         str
    tokens_used:   int
    action:        str = "chat"  # "chat" or the system action taken
    action_success: bool | None = None  # None for normal chat replies
    awaiting_reply: bool = False  # FRIDAY asked a yes/no question and is waiting for the answer
    keyboard: list[dict] = []  # text/keys for the client to type into the focused app
    speaker_score: float | None = None
    follow_up: str | None = None
    conversation: str | None = None  # "start" / "end": conversation mode (services/voice/conversation.py)
    computation: dict | None = None


async def local_reply(transcription, request, provider_name, speak):
    from services import ocr_commands, upgrade
    from services.plugin_runtime import try_clipboard
    from services.remote.context import remote_origin
    from services.study.commands import try_command as try_study
    is_remote = remote_request.get() or remote_origin.get()
    for model, handler in (('screen_ocr', ocr_commands.try_command), ('work_order', upgrade.try_command),
                           ('study', try_study), ('smart_clipboard', try_clipboard)):
        if local := await handler(transcription, remote=is_remote):
            if request.speak and local.speech != '':
                speak(local.speech or local.message, cache=False, local_only=True)
            return VoiceResponse(transcription='', response=local.message, provider='local', model=model, tokens_used=0,
                                 private=True, allow_speech=local.speech != '', action='system', action_success=local.success,
                                 computation=local.computation)
    from services import scene_runtime
    from services.mind import coaching_commands, care_safeguard
    coaching = await coaching_commands.try_command(transcription)
    if coaching is not None:
        await scene_runtime.dismiss_protocol()
        if coaching.message != care_safeguard.RESPONSE:
            cognition_service.reply(coaching.message, safe_text=coaching_commands.PRIVATE_MEMORY)
        if request.speak and coaching.speech:
            speak(coaching.speech, cache=False, local_only=True)
        return VoiceResponse(transcription='', response=coaching.message, provider='local', private=True,
                             model='coaching', tokens_used=0, action='system', action_success=coaching.success)

    if protocol := await scene_runtime.try_protocol(transcription):
        cognition_service.reply(protocol.message, safe_text=protocol.memory_message)
        if request.speak and protocol.speech:
            speak(protocol.speech, cache=False, local_only=True)
        return VoiceResponse(transcription=transcription, response=protocol.message, provider='local', private=True,
                             model='protocols', tokens_used=0, action='system', action_success=protocol.success,
                             allow_speech=protocol.speech != '', awaiting_reply=is_awaiting_confirmation())

    from services.mind import graph_commands, writers_room
    if graph_result := await graph_commands.try_command(transcription, remote=remote_request.get()):
        cancel_pending_confirmation()
        cognition_service.reply(graph_result.message, safe_text=graph_commands.PRIVATE_MEMORY)
        if request.speak and graph_result.speech != '':
            speak(graph_result.message, cache=False, local_only=True)
        return VoiceResponse(transcription='', response=graph_result.message, provider='local', model='life_graph',
                             tokens_used=0, private=True, allow_speech=graph_result.speech != '',
                             action='system', action_success=graph_result.success)
    if review := await writers_room.handle(transcription, remote=remote_request.get()):
        return VoiceResponse(transcription="", response=review.message, provider="local", model="writers_room",
                             tokens_used=0, private=True, allow_speech=False, action="system", action_success=review.success)

    from services.remote.local import try_command as try_remote_command
    remote_result = await try_remote_command(transcription)
    if remote_result is not None:
        return VoiceResponse(transcription=transcription, response=remote_result.message, provider='local', private=True,
                             model='system_control', tokens_used=0, action='system', action_success=remote_result.success)

    from services.presence.commands import try_command as presence_command
    presence_result = await presence_command(transcription)
    if presence_result is not None:
        cognition_service.reply(presence_result.message, safe_text=presence_result.memory_message)
        if request.speak and presence_result.speech != '':
            speak(presence_result.speech or presence_result.message, cache=False, local_only=True)
        return VoiceResponse(transcription=transcription, response=presence_result.message, provider='local', private=True,
                             model='presence', tokens_used=0, action='system', action_success=presence_result.success,
                             allow_speech=presence_result.speech != '', awaiting_reply=is_awaiting_confirmation())
    from services.remote.companion_commands import try_command as companion_command
    companion = await companion_command(transcription)
    if companion is not None:
        cognition_service.reply(companion.message, safe_text=companion.memory_message)
        if request.speak:
            speak(companion.message, cache=False, local_only=True)
        return VoiceResponse(transcription=transcription, response=companion.message, provider='local', private=True,
                             model='companion', tokens_used=0, action='system', action_success=companion.success)
    from services.activity import phone_commands as activity_phone
    if activity_phone.match_command(transcription) or activity_phone.pending_reply(transcription):
        if activity_phone.match_command(transcription):
            phone_result = await activity_phone.handle(transcription, provider_name)
            phone_text = phone_result.message
        else:
            talk.hear(transcription)
            phone_text = 'Your phone-pattern answer was handled locally.'
        cognition_service.reply(phone_text, safe_text=activity_phone.PRIVATE_MEMORY)
        if request.speak:
            speak(phone_text, cache=False, local_only=True)
        return VoiceResponse(transcription=transcription, response=phone_text, provider='local', private=True,
                             model='phone_activity', tokens_used=0, action='system', action_success=True)
    from services.briefing_runtime import try_command as try_briefing
    local_brief = await try_briefing(transcription, remote=remote_request.get())
    if local_brief is not None:
        cognition_service.reply(local_brief.message, safe_text=local_brief.memory_message)
        return VoiceResponse(transcription=transcription, response=local_brief.message, provider='local', private=True,
                             model='briefings', tokens_used=0, action='system', action_success=local_brief.success)
    from services.plugin_runtime import try_private_search
    result = await try_private_search(transcription, remote=remote_request.get())
    if result is not None:
        cognition_service.reply(result.message, safe_text='Local search handled privately.')
        return VoiceResponse(transcription=transcription, response=result.message, provider='local', private=True,
                             model='semantic_search', tokens_used=0, action='system', action_success=result.success)

    from services import activity_plugin
    scene_runtime.begin_turn()
    local_scene = await scene_runtime.try_command(transcription, remote=remote_request.get())
    if local_scene is not None:
        cognition_service.reply(local_scene.message, safe_text=scene_runtime.PRIVATE_MEMORY)
        if request.speak and local_scene.speech:
            speak(local_scene.speech, cache=False, local_only=True)
        return VoiceResponse(transcription=transcription, response=local_scene.message, provider='local', private=True,
                             model='focus_scenes', tokens_used=0, action='system', action_success=local_scene.success,
                             awaiting_reply=scene_runtime.pending())
    activity_plugin.begin_turn()
    result = await activity_plugin.try_command(transcription, remote=remote_request.get())
    if result is not None:
        cognition_service.reply(result.message, safe_text=activity_plugin.PRIVATE_MEMORY)
        if request.speak and result.speech:
            speak(result.speech, cache=False, local_only=True)
        return VoiceResponse(transcription=transcription, response=result.message, provider='local', private=True,
                             model='activity', tokens_used=0, action='system', action_success=result.success)
    from services.phone import commands as phone_commands
    if phone_commands.private_turn(transcription):
        result = await phone_commands.handle(transcription, provider_name)
        cognition_service.reply(result.message, safe_text=result.memory_message)
        if request.speak:
            speak(result.message, cache=False)
        return VoiceResponse(transcription=transcription, response=result.message, provider="local", private=True,
                             model="system_control", tokens_used=0, action="system", action_success=result.success,
                             awaiting_reply=is_awaiting_confirmation())

    from services.screen_watch import commands as screen_commands
    result = await screen_commands.handle(transcription, remote=remote_request.get())
    if result is not None:
        cognition_service.reply(result.message, safe_text=screen_commands.PRIVATE_MEMORY)
        if request.speak and result.speech != "":
            speak(result.speech or result.message, cache=False, local_only=True)
        return VoiceResponse(transcription=transcription, response=result.message, provider="local", private=True,
                             model="system_control", tokens_used=0, action="system", action_success=result.success,
                             allow_speech=result.speech != "")
    from services.mind import app_verification
    from services.activity.log import activity_log
    result = await app_verification.handle(transcription, activity_log, remote=remote_request.get())
    if result is not None:
        app_verification.mark_returned(result.message, remote=remote_request.get())
        cognition_service.reply(result.message, safe_text=result.memory_message)
        if request.speak and result.speech != "":
            speak(result.speech or result.message, cache=False)
        return VoiceResponse(transcription=transcription, response=result.message, provider="local", model="system_control",
                             tokens_used=0, action="system", action_success=result.success,
                             awaiting_reply=app_verification.awaiting(), allow_speech=result.speech != "")
    return None
