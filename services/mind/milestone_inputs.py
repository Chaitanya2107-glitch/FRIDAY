"""Read only the fields needed from FRIDAY's existing local records."""
from __future__ import annotations

import json
import logging
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from math import isfinite
from pathlib import Path
from unicodedata import category

from core.alive_events import EventName
from core.errors import FridayError
from services.schedule_facts_readonly import readonly

logger = logging.getLogger(__name__)
READ_ERRORS = (FridayError, OSError, ValueError, TypeError, KeyError, sqlite3.Error)
PROCESS = re.compile(r'[a-z0-9][a-z0-9._ -]{0,79}\Z', re.ASCII)


@dataclass(frozen=True)
class Mark:
    metric: str
    at: float
    amount: float = 1.
    subject: str = ''


@dataclass(frozen=True)
class Interval:
    start: float
    end: float
    app: str = ''
    song: str = ''


@dataclass
class History:
    marks: list[Mark] = field(default_factory=list)
    focus: list[Interval] = field(default_factory=list)
    desktop: list[Interval] = field(default_factory=list)
    first_chat: float | None = None


def tables(db) -> set[str]:
    return {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")} if db is not None else set()


def data_root() -> Path:
    from services.plugin_runtime import current_manager
    from services.plugin_storage import user_data_dir

    manager = current_manager()
    return manager.data_root if manager is not None else user_data_dir()


def numeric(value) -> bool:
    return type(value) in (int, float) and isfinite(value)


def clean_label(value: str) -> str:
    from services.activity.log import PRIVATE_TITLE
    from services.screen_watch.capture import PRIVATE

    if not isinstance(value, str) or PRIVATE_TITLE.search(value) or PRIVATE.search(value):
        return ''
    return ' '.join(''.join(' ' if category(char).startswith('C') else char for char in value).split())[:96]


def academic(now: datetime) -> list[Mark]:
    from services.college.work import is_exam
    from services.proactive.deadlines import load

    marks = []
    for row in load(include_done=True):
        if row.get('done') is not True or not row.get('completed_at'):
            continue
        when = datetime.fromisoformat(row['completed_at'])
        at = (when.replace(tzinfo=now.tzinfo) if when.tzinfo is None else when).timestamp()
        kind = 'exams' if is_exam(row) else ('assignments' if row.get('kind') in (None, 'assignment', 'homework') else 'other_completed')
        marks.append(Mark(kind, at))
        due = datetime.fromisoformat(row.get('completed_due', row['due'])).replace(tzinfo=now.tzinfo).timestamp()
        if at < due:
            marks.append(Mark('early_finishes', at))
    return marks


def focus(root: Path) -> tuple[list[Mark], list[Interval]]:
    path = root / 'plugins' / 'focus' / 'focus.json'
    if not path.is_file():
        return [], []
    rows = json.loads(path.read_text(encoding='utf-8'))
    marks, intervals, seen = [], [], set()
    for row in rows['history']:
        ident = row.get('session_id') if isinstance(row, dict) else None
        if not isinstance(ident, str) or not ident or ident in seen or row.get('remote_origin') is True:
            continue
        seen.add(ident)
        spans = [Interval(a, b) for a, b in row.get('segments', []) if numeric(a) and numeric(b) and 0 <= a < b]
        intervals.extend(spans)
        if spans and row.get('completed') is True:
            marks.append(Mark('focus_sessions', max(span.end for span in spans)))
    return marks, intervals


def desktop(root: Path, end: float, *, start=0., labels=False) -> list[Interval]:
    path = root / 'plugins' / 'activity' / 'activity.sqlite3'
    with readonly(path) as db:
        if 'timeline_segments' not in tables(db):
            return []
        metadata = 'process,media_title,media_artist' if labels else "'', '', ''"
        rows = db.execute(f"SELECT start,end,{metadata} FROM timeline_segments "
                          "WHERE end>? AND start<? AND idle=0 AND screen NOT IN ('off','locked') "
                          "AND category!='private' ORDER BY start", (start, end))
        periods = []
        for left, stop, process, title, artist in rows:
            app = process.casefold().removesuffix('.exe') if isinstance(process, str) else ''
            if not PROCESS.fullmatch(app) or not clean_label(app):
                app = ''
            title, artist = (clean_label(title), clean_label(artist)) if labels else ('', '')
            song = f'{title} · {artist}' if title and artist else title
            if numeric(left) and numeric(stop) and 0 <= left < stop:
                periods.append(Interval(max(start, left), min(stop, end), app, song))
        return periods


def native_first_launches() -> list[tuple[str, float]]:
    from services.friday_island_server.config import RecentApp, config_path

    path = config_path()
    if not path.is_file():
        return []
    if path.stat().st_size > 1024 * 1024:
        raise ValueError('Island config exceeds 1 MiB')
    data = json.loads(path.read_text(encoding='utf-8-sig'))
    rows = [RecentApp.model_validate(row) for row in data.get('recent_apps', [])]
    return [(row.id, row.last_used) for row in rows if row.count == 1]


def sql_history(store) -> tuple[list[Mark], float | None]:
    marks, first_chat = [], None
    with store.connection() as db:
        names = tables(db)
        if 'foundation_event_log' in names:
            for at, topic in db.execute('SELECT at,topic FROM foundation_event_log WHERE topic IN (?,?) ORDER BY at',
                                       (EventName.BOND_TIER_UP, EventName.OWNER_MESSAGE)):
                if topic == EventName.OWNER_MESSAGE:
                    if first_chat is None:
                        first_chat = at
                    marks.append(Mark('conversations', at))
                else:
                    marks.append(Mark('bond_tier_ups', at))
        if 'wager_outcomes' in names:
            marks.extend(Mark('bets_won' if winner == 'me' else 'bets_lost', at) for at, winner in
                         db.execute("SELECT at,winner FROM wager_outcomes WHERE winner IN ('me','friday')"))
        if 'body_double_sessions' in names:
            marks.extend(Mark('body_doubles', row[0]) for row in db.execute(
                'SELECT ended FROM body_double_sessions WHERE completed=1 AND ended IS NOT NULL AND focus_seconds>0'))
        if {'joke_uses', 'joke_callbacks', 'joke_decisions'} <= names:
            marks.extend(Mark('jokes', row[0]) for row in db.execute("""
                SELECT COALESCE((SELECT MIN(COALESCE(json_extract(d.inputs,'$.resolved_at'),d.at)) FROM joke_decisions d WHERE d.callback=u.callback
                                 AND d.action='liked' AND json_extract(d.inputs,'$.proposal')=u.proposal), u.seen)
                FROM joke_uses u JOIN joke_callbacks c ON c.id=u.callback WHERE u.outcome='liked' AND u.seen IS NOT NULL
            """))
        if 'milestone_firsts' in names:
            for kind, key, at in db.execute('SELECT kind,key,at FROM milestone_firsts'):
                if kind == 'chat':
                    first_chat = min(first_chat, at) if first_chat is not None else at
                    marks.append(Mark('conversations', at))
                    continue
                marks.append(Mark('apps_first_launched' if kind == 'app' else 'features_first_used', at,
                                  subject=key if kind == 'feature' else ''))
    return marks, first_chat


def read(store, now: datetime, *, start=0., end=None, labels=False) -> History:
    """Keep independent sources available when a legacy file is temporarily unreadable."""
    root = data_root()
    marks, first_chat = sql_history(store)
    result = History(marks=marks, first_chat=first_chat)
    try:
        result.marks.extend(academic(now))
    except READ_ERRORS as error:
        logger.debug('Milestone academic input unavailable (%s)', type(error).__name__)
    try:
        sessions, result.focus = focus(root)
        result.marks.extend(sessions)
    except (*READ_ERRORS, AttributeError) as error:
        logger.debug('Milestone focus input unavailable (%s)', type(error).__name__)
    try:
        result.desktop = desktop(root, now.timestamp() if end is None else end, start=start, labels=labels)
    except READ_ERRORS as error:
        logger.debug('Milestone Activity input unavailable (%s)', type(error).__name__)
    return result
