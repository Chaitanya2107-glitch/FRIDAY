"""Shared limits and phrasing for FRIDAY's locally written voice."""

from datetime import timedelta
import json
import re

from core.config import config

VOICE = json.loads((config.ROOT_DIR / 'memory' / 'mind' / 'signature.json').read_text(encoding='utf-8'))
ADDRESS = VOICE['address']
BOOT = VOICE['boot']
LIMITS = VOICE['word_limits']
COOLDOWN = timedelta(days=VOICE['no_repeat_days'])
_BANNED = tuple(re.compile(pattern, re.I) for pattern in VOICE['banned_patterns'])
_STYLED_CLEANUP = re.compile(r'[\s\x00-\x1f]+')


def fits(kind, line):
    return (bool(line.strip()) and '\n' not in line and '\r' not in line and len(line.split()) <= LIMITS[kind]
            and not any(pattern.search(line) for pattern in _BANNED))


def compact(value, words, chars=160):
    """Bound a display slot while keeping the start of its source text."""
    value = _STYLED_CLEANUP.sub(' ', str(value)).strip()
    clipped = ' '.join(value.split()[:words])[:chars].rstrip()
    return clipped if clipped == value else clipped + '…'


def report(headline, specifics, next_step=None):
    parts = [headline, *specifics[:VOICE['report']['max_specifics']]]
    if next_step:
        parts.append(next_step)
    return '\n'.join(parts)
