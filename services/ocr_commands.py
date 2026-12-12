"""Local-only capture commands for chat, voice and direct system actions."""

import asyncio
import re

from services.automation.command_words import strip_leading_filler
from services.automation.results import ActionResult

PATTERN = r"(?:solve (?:what is|what['’]s|the problem) on my screen|scan (?:a |my )?screen region|capture a problem)[?.!]*"
_COMMAND = re.compile(PATTERN, re.IGNORECASE)


async def try_command(message, *, remote=False):
    if not _COMMAND.fullmatch(strip_leading_filler(message)):
        return None
    from services.automation.intent import cancel_pending_confirmation
    from services.plugin_runtime import current_manager
    from services.remote.context import conversation_only

    if remote or conversation_only.get():
        return ActionResult(False, 'Screen capture is available at your laptop.', repeatable=False, speech='')
    cancel_pending_confirmation()
    manager = current_manager()
    study = manager.get_service('study') if manager else None
    if study is None:
        return ActionResult(False, 'Enable Study Tools for screen capture.', repeatable=False)
    try:
        message = await asyncio.to_thread(study.open_ocr)
    except (ValueError, OSError) as error:
        from services.failure_log import record

        record(None, 'ocr', 'open screen capture', type(error).__name__)
        return ActionResult(False, 'The local capture window is unavailable.', repeatable=False)
    return ActionResult(True, message, 'Private screen capture request.', repeatable=False, speech=message)
