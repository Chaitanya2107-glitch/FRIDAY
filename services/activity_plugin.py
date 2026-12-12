"""Small private/local handoff to the optional activity plugin."""
import asyncio
from contextvars import ContextVar
import os
from pathlib import Path
import re

from services.automation.results import ActionResult

PRIVATE_MEMORY = 'Local activity request handled privately.'
_private_turn = ContextVar('private_activity_turn', default=False)


def begin_turn():
    _private_turn.set(False)


def private_turn():
    return _private_turn.get()


def installed():
    # Fail closed during installation too, before the manifest becomes discoverable.
    return (Path(__file__).resolve().parents[1] / 'plugins/activity/main.py').is_file()


def privacy_active():
    # Failed/disabled tracking must never reactivate the legacy title collector.
    return installed() or current() is not None


def current():
    from services.plugin_runtime import current_manager
    manager = current_manager()
    return manager.get_service('activity') if manager else None


def approved_foreground() -> dict | None:
    """A transient foreground sample under the shared Activity title and process exclusions."""
    from plugins.activity.policy import DEFAULTS
    from services.activity.log import PASSWORD_MANAGERS, PRIVATE_TITLE
    from services.plugin_runtime import current_manager
    from services.plugin_storage import Settings, user_data_dir
    from services.screen_watch.capture import PRIVATE, foreground

    window = foreground()
    if not window or window['scope']['pid'] == os.getpid():
        return None
    app, title = window['app'], window['title']
    if (not title.strip() or app in PASSWORD_MANAGERS | {'logonui', 'lockapp', 'credentialuibroker'}
            or PRIVATE_TITLE.search(title) or PRIVATE.search(title)):
        return None
    tracker = current()
    if tracker is not None:
        return None if tracker.paused() or tracker.policy.sanitize(app + '.exe', title).private else window
    manager = current_manager()
    root = manager.data_root if manager is not None else user_data_dir()
    prefs = Settings(root / 'plugins' / 'activity' / 'settings.json').get('activity', {})
    excluded = prefs.get('excluded_processes', DEFAULTS['excluded_processes'])
    fragments = prefs.get('excluded_title_fragments', DEFAULTS['excluded_title_fragments'])
    if (app + '.exe' in {str(item).casefold() for item in excluded}
            or any(str(item).casefold() in title.casefold() for item in fragments)):
        return None
    return window


async def try_command(text: str, *, remote: bool = False):
    from services.activity import reconstruct
    from services.mind import routine
    from services.plugin_runtime import current_manager
    from services.automation.command_words import normalize_command
    routine_command = routine.match(text)
    if reconstruct.match(text) is not None or routine_command is not None:
        _private_turn.set(True)
        guidance = routine.LOCAL_ONLY if routine_command is not None else reconstruct.LOCAL_ONLY
        return ActionResult(False, guidance, memory_message=PRIVATE_MEMORY, repeatable=False, speech='')
    manager = current_manager()
    if normalize_command(text) == 'show recent events' and privacy_active():
        # Debug events include app labels too: keep them out of history/cloud TTS.
        _private_turn.set(True)
        if remote:
            return ActionResult(False, 'Activity data is available only on this computer.',
                                memory_message=PRIVATE_MEMORY, repeatable=False, speech='')
        try:
            value = await asyncio.to_thread(manager.management_command, 'show recent events')
            return ActionResult(value['ok'], value['text'], memory_message=PRIVATE_MEMORY,
                                repeatable=False, speech='')
        except Exception:
            return ActionResult(False, 'Local event history is unavailable. Check list plugins.',
                                memory_message=PRIVATE_MEMORY, repeatable=False, speech='')
    activity = current()
    if activity is None:
        if not installed():
            return None
        query = normalize_command(text)
        patterns = [r"what am i (?:doing|working on)(?: right now)?|show my current activity|what(?:'s| is) my current (?:app|activity)",
                    r"activity summary.*|what did i do (?:today|yesterday)|summari[sz]e my activity.*",
                    r"how (?:much time|long) .+ (?:today|yesterday|this week|last (?:7|seven) days)",
                    r"(?:pause|resume|stop|start) (?:activity )?tracking(?: my activity)?",
                    r"(?:confirm |cancel )?(?:delete|clear|deletion of|deleting) my activity data|categori[sz]e .+ as [a-z]+"]
        if not any(re.fullmatch(pattern, query, re.I) for pattern in patterns):
            return None
        _private_turn.set(True)
        return ActionResult(False, 'Local activity tracking is unavailable. Check list plugins.',
                            memory_message=PRIVATE_MEMORY, repeatable=False, speech='')
    if not activity.handles(text):
        return None
    _private_turn.set(True)
    if remote:
        return ActionResult(False, 'Activity data is available only on this computer.',
                            memory_message=PRIVATE_MEMORY, repeatable=False, speech='')
    value = await asyncio.to_thread(manager.invoke, activity.api, activity.handle_command, text, command=True)
    return ActionResult(value['ok'], value['text'], memory_message=PRIVATE_MEMORY,
                        repeatable=False, speech=value.get('speech', value['text']))


def suspend_legacy(log):
    """Drop the previous in-memory observation without flushing its raw title."""
    with log._lock:
        log.app = log.title = log.project = log.title_since = log.app_since = None
        log.last_foreground = log.last_app = None
        log.last_window = (None, None)
