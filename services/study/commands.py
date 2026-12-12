"""Explicit, laptop-only study commands shared by the text and voice routes."""

import asyncio
import re

from services.automation.command_words import strip_leading_filler
from services.automation.results import ActionResult
from .simulations import PATTERN as SIMULATION

_COUNT = r'[\da-z -]{1,25}'
_ITEM = r'[1-9][0-9]?|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve'
PATTERNS = {
    'quiz': r'quiz me(?: (?:on|about|for) (?P<topic>[^\n]{1,160}))?',
    'count': rf'(?P<count>{_COUNT}) (?:questions|problems) (?:on|about|for) (?P<topic>[^\n]{{1,160}})',
    'viva': r'viva (?:prep|practice)(?: (?:on|for|about) (?P<topic>[^\n]{1,160}))?',
    'answer': r'(?:my answer is|quiz answer|answer:)\s*(?P<text>[^\n]{1,1200})',
    'next': r'(?:next|skip)(?: quiz)? question|stop quiz|end quiz',
    'weakness': r'(?:show )?(?:my weaknesses|study weaknesses|quiz progress)',
    'plan': r'(?:(?:show|make|replan) (?:my |a |the )?)?study plan|plan (?:my )?study time',
    'page': r'(?P<direction>next|previous) study day|study plan (?P<after>next|previous)(?: day)?',
    'rules': rf'study plan with (?P<maximum>{_COUNT}?) minute blocks and (?P<rest>{_COUNT}?) minute breaks(?: and (?P<daily>{_COUNT}?) minutes (?:per day|a day))?',
    'block': rf'(?P<action>review|start|finish(?:ed)?|miss(?:ed)?) study block(?: (?P<number>{_ITEM}))?',
    'decision': r'(?P<action>confirm|cancel) study block',
    'lab': r'(?:open )?lab mode(?! from clipboard\b)(?:[.!?]*|[\s:]+(?P<readings>[\s\S]*))',
    'simulation': SIMULATION,
    'help': r'study (?:tools|help)',
}
_COMMANDS = {key: re.compile(pattern, re.I) for key, pattern in PATTERNS.items()}


def match(message):
    text = strip_leading_filler(message).strip()
    for kind, pattern in _COMMANDS.items():
        if parsed := pattern.fullmatch(text if kind == 'lab' else text.rstrip('.!?')):
            if kind == 'count':
                from .grading import number

                try:
                    number(parsed['count'])
                except (ValueError, ArithmeticError):
                    continue
            return kind, parsed
    return None


async def try_command(message, *, remote=False):
    from services.automation.intent import cancel_pending_confirmation
    from services.plugin_runtime import current_manager
    from services.remote.context import conversation_only

    parsed = match(message)
    if parsed is None:
        return None
    if remote or conversation_only.get():
        return ActionResult(False, 'Study tools are available at your laptop.', repeatable=False, speech='')
    cancel_pending_confirmation()
    manager = current_manager()
    study = manager.get_service('study') if manager else None
    if study is None:
        return ActionResult(False, 'The Study plugin is unavailable. Check “list plugins”.', repeatable=False)
    value = await asyncio.to_thread(manager.invoke, study.api, study.command, parsed, command=True)
    return ActionResult(value['ok'], value['text'], memory_message='Private study command.', repeatable=False,
                        speech=value.get('speech'), computation=value.get('computation'))


def coaching_hint(goal, now):
    from services.plugin_runtime import current_manager

    manager = current_manager()
    study = manager.get_service('study') if manager else None
    return study.plans.coaching_hint(goal, now) if study else ''
