"""Local diagnostics shared by offline solvers and command routing."""

import json
import logging
import re
import threading
from datetime import datetime, timezone

_lock = threading.Lock()
_title_case = re.compile(r"\b[A-Z][a-z]{1,35}(?:[-'’][A-Za-z]+)?(?:[ \t]+[A-Z][a-z]{1,35}){0,3}\b")
_numbers = re.compile(r'\d+(?:[.,]\d+)*')
_secret = re.compile(r'(?i)\b(password|passcode|token|api[_ -]?key|secret)\s*[:=]\s*\S+')


def path():
    from core.config import config

    return config.MEMORY_DIR / 'computation' / 'failures.jsonl'


def clean(value, limit):
    from core.config import config
    from services.mind.cognition import redact

    text = _secret.sub(r'\1=[credential removed]', redact(str(value)[:limit * 2]))
    if config.FAILURE_LOG_REDACT:
        names = [name.strip() for name in config.FAILURE_LOG_NAMES.split(',') if name.strip()]
        if names:
            pattern = r'(?<!\w)(?:' + '|'.join(map(re.escape, sorted(names, key=len, reverse=True))) + r')(?!\w)'
            text = re.sub(pattern, '[name]', text, flags=re.IGNORECASE)
        text = _numbers.sub('[number]', _title_case.sub('[name]', text))
    return text[:limit]


def append(text, area, attempted, reason, *, now=None):
    entry = {"input": clean(text, 4000) if isinstance(text, str) else None, "area": area,
                 "attempted": clean(attempted, 500), "reason": clean(reason, 1000),
                 "timestamp": (now or datetime.now(timezone.utc)).isoformat()}
    payload = (json.dumps(entry, ensure_ascii=True, allow_nan=False) + '\n').encode('utf-8')
    target = path()
    with _lock:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open('ab', buffering=0) as stream:
            stream.write(payload)


def record(text, area, attempted, reason):
    try:
        append(text, area, attempted, reason)
    except (OSError, ValueError):
        logging.getLogger(__name__).warning('The local failure log is unavailable.')
        return False
    return True
