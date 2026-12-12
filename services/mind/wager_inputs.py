"""Fair lines and objective evidence from existing deadline and Activity stores."""
from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path, PureWindowsPath
from typing import Annotated, Literal

from pydantic import Field, TypeAdapter, model_validator

from core.alive_config import Settings
from core.alive_events import UnitScore
from services.mind.odds_inputs import Work
from services.schedule_facts_readonly import readonly

POSITIVE = Annotated[int, Field(gt=0, le=3600)]
CONFIG = Path(__file__).resolve().parents[2] / 'config'


class Rules(Settings):
    daily_limit: Annotated[int, Field(ge=1, le=12)]
    tick_seconds: POSITIVE
    offer_seconds: POSITIVE
    offer_gap_minutes: POSITIVE
    decline_step_minutes: POSITIVE
    decline_cap_minutes: POSITIVE
    line_hours: Annotated[int, Field(ge=1, le=168)]
    window_minutes: Annotated[int, Field(ge=1, le=120)]
    min_finish_minutes: POSITIVE
    focus_seconds: POSITIVE
    history_days: Annotated[int, Field(ge=1, le=90)]
    min_comparisons: Annotated[int, Field(ge=2, le=90)]
    fair_low: UnitScore
    fair_high: UnitScore
    resolution_grace_seconds: POSITIVE
    result_hours: POSITIVE
    result_retry_seconds: POSITIVE
    urgency: Annotated[float, Field(ge=0, lt=.9)]
    playful_moods: list[Literal['content', 'bright', 'playful', 'smug', 'curious']]

    @model_validator(mode='after')
    def consistent(self):
        if (not 0 < self.fair_low < .5 < self.fair_high < 1 or self.min_comparisons > self.history_days
                or self.focus_seconds >= self.window_minutes * 60 or
                self.offer_seconds >= min(self.window_minutes, self.min_finish_minutes) * 60):
            raise ValueError('Inconsistent wager thresholds or windows.')
        return self


class Stake(Settings):
    id: Annotated[str, Field(pattern='^[a-z][a-z0-9_-]{0,31}$')]
    category: Literal['music', 'wallpaper', 'fact', 'roast', 'stretch', 'project']
    label: Annotated[str, Field(min_length=1, max_length=80, pattern=r'^[^\x00-\x1f\x7f]+$')]
    line: Annotated[str, Field(min_length=1, max_length=220, pattern=r'^[^\x00-\x1f\x7f]+$')]

    def revision(self) -> str:
        return hashlib.sha256(self.model_dump_json().encode()).hexdigest()


def settings() -> Rules:
    data = json.loads((CONFIG / 'wagers.json').read_text(encoding='utf-8-sig'))
    if not isinstance(data, dict):
        raise TypeError('Wager settings must be a JSON object.')
    data.pop('_comments', None)
    return Rules.model_validate(data)


def stakes() -> dict[str, Stake]:
    rows = TypeAdapter(list[Stake]).validate_json((CONFIG / 'wager_forfeits.json').read_bytes())
    result = {row.id: row for row in rows}
    if not result or len(result) != len(rows):
        raise ValueError('Give the forfeits unique IDs.')
    return result


@dataclass(frozen=True)
class Line:
    kind: str
    target: str
    until: float
    probability: float
    basis: str
    samples: int


@dataclass(frozen=True)
class Observation:
    start: float
    end: float
    category: str
    process: str
    file: str
    idle: bool


def activity(start: float, end: float) -> list[Observation]:
    from services.plugin_runtime import current_manager
    from services.plugin_storage import user_data_dir

    manager = current_manager()
    root = manager.data_root if manager is not None else user_data_dir()
    with readonly(root / 'plugins' / 'activity' / 'activity.sqlite3') as db:
        if db is None or not db.execute("SELECT 1 FROM sqlite_master WHERE name='timeline_segments'").fetchone():
            return []
        return [Observation(max(start, a), min(end, b), category, proc, file, bool(idle))
                for a, b, category, proc, file, idle in db.execute(
                    'SELECT start,end,category,process,file,idle FROM timeline_segments WHERE end>? AND start<? ORDER BY start',
                    (start, end)) if category != 'private']


def task_key(task: Work, kind: str) -> str:
    # A changed deadline, title, or focus binding invalidates the original terms.
    value = (task.id, task.title, task.due.timestamp(), task.target if kind == 'start' else None)
    return hashlib.sha256(json.dumps(value, ensure_ascii=False).encode()).hexdigest()


def safe_label(task: Work) -> str:
    from services.activity.log import PRIVATE_TITLE
    from services.activity_plugin import current
    from services.screen_watch.capture import PRIVATE

    label = task.title
    tracker = current()
    if PRIVATE_TITLE.search(label) or PRIVATE.search(label) or (tracker and tracker.policy.timeline_denied('', label)):
        return 'your saved deadline'
    return label[:80]


def focus_match(row: Observation, target: tuple[str, str]) -> bool:
    kind, key = target
    if row.idle:
        return False
    if kind == 'app':
        return row.process.casefold().removesuffix('.exe') == key
    return bool(row.file and PureWindowsPath(row.file).as_posix().casefold() == key)


def activity_result(kind: str, target: tuple[str, str] | None, rows: list[Observation],
                    start: float, end: float, focus_seconds: int, *, complete=False) -> tuple[bool | None, float]:
    """Presence can prove an event. Absence needs uninterrupted foreground coverage."""
    cursor, dwell = start, 0.
    covered, observed = True, 0.
    matched_until = None
    for row in rows:
        if kind == 'no_game' and row.category == 'game' and not row.idle:
            observed = max(observed, row.end - row.start)
        elif kind == 'start' and target and focus_match(row, target):
            dwell = (dwell if matched_until == row.start else 0.) + row.end - row.start
            matched_until = row.end
            if dwell >= focus_seconds:
                observed = max(observed, dwell)
        else:
            matched_until = None
        if observed and not complete:
            return kind == 'start', observed
        if row.idle or row.start > cursor or (target and target[0] == 'file' and not row.file):
            covered = False
        cursor = max(cursor, row.end)
    if not covered or cursor < end:
        return None, 0.
    return (kind == 'start', observed) if observed else (kind == 'no_game', end - start)


def file_stamp(target: tuple[str, str]) -> tuple[int, ...] | None:
    if target[0] != 'file' or os.name != 'nt':
        return None
    from ctypes import windll

    from services.activity_plugin import current
    from services.files.extract import is_private
    from services.files.result_context import stamp

    tracker = current()
    path = Path(target[1])
    if (tracker is None or not path.is_absolute() or len(path.drive) != 2 or '..' in path.parts
            or any(is_private(part) for part in (path, *path.parents))
            or tracker.policy.timeline_denied('', str(path))):
        return None
    try:
        if windll.kernel32.GetDriveTypeW(path.anchor) != 3:  # DRIVE_FIXED
            return None
        # Resolve parent links before the shared leaf-file metadata check.
        if any(part.is_symlink() or part.is_junction() for part in path.parents):
            return None
        info = stamp(path)
        return tuple(info[1:]) if info else None
    except OSError:
        return None


def changed_while_focused(target, before, after, rows, start, end) -> bool:
    if before is None or after is None or before[0] != after[0] or after[-1] <= before[-1]:
        return False
    saved = after[-1] / 1_000_000_000
    return start <= saved <= end and any(row.start <= saved < row.end and focus_match(row, target) for row in rows)


def comparable(kind: str, target: tuple[str, str] | None, now: datetime, end: float, rules: Rules,
               read: Callable[[float, float], list[Observation]], history: list[Observation] | None = None) -> tuple[float, int]:
    # Exclude incomplete comparison windows, including idle and privacy gaps.
    outcomes = []
    duration = end - now.timestamp()
    for day in range(1, rules.history_days + 1):
        start = (now - timedelta(days=day)).timestamp()
        stop = start + duration
        rows = read(start, stop) if history is None else [
            Observation(max(start, row.start), min(stop, row.end), row.category, row.process, row.file, row.idle)
            for row in history if row.end > start and row.start < stop]
        won, _ = activity_result(kind, target, rows, start, stop, rules.focus_seconds, complete=True)
        if won is not None:
            outcomes.append(won)
    return (sum(outcomes) + 1) / (len(outcomes) + 2), len(outcomes)


def pick_line(odds, tasks: list[Work], now: datetime, rules: Rules, read, used, *, activity_on: bool) -> Line | None:
    from services.mind.odds_model import free_windows, horizon, sleep_windows

    if odds is None or not odds.ledger.enabled():
        return None
    stamp = now.timestamp()
    latest = min(horizon(now, odds.cfg), now + timedelta(hours=rules.line_hours))
    tasks = sorted((task for task in tasks if not task.done and now < task.due <= latest), key=lambda task: task.due)
    if not tasks:
        return None
    context = odds.context(now)
    busy = context[1] + sleep_windows(now, latest, odds.cfg)
    free = free_windows(stamp, latest.timestamp(), busy)
    if not free or free[0][0] != stamp:
        return None
    minimum = stamp + rules.min_finish_minutes * 60
    def fair(value):
        return rules.fair_low <= value <= rules.fair_high

    lines = []
    for task in tasks[:odds.cfg.watch_limit]:
        key = task_key(task, 'finish')
        if used('finish', key):
            continue
        forecast = odds.forecast(task, now, context, automatic=True)
        if forecast is None:
            continue
        result, observations = forecast
        due = task.due.timestamp()
        if fair(result.finish.probability) and due >= minimum:
            lines.append(Line('finish', key, due, result.finish.probability, 'odds_deadline', observations))
        elif result.finish.p50 is not None and minimum <= result.finish.p50 <= due:
            lines.append(Line('finish', key, result.finish.p50, .5, 'odds_median', observations))
    if activity_on:
        end = min(stamp + rules.window_minutes * 60, free[0][1], tasks[0].due.timestamp())
        if end >= stamp + rules.offer_seconds + rules.focus_seconds:
            history = read((now - timedelta(days=rules.history_days)).timestamp(), stamp)
            for task in tasks[:odds.cfg.watch_limit]:
                if task.target is None:
                    continue
                key = task_key(task, 'start')
                if used('start', key):
                    continue
                probability, samples = comparable('start', task.target, now, end, rules, read, history)
                if samples >= rules.min_comparisons and fair(probability):
                    lines.append(Line('start', key, end, probability, 'activity_and_schedule', samples))
            key = now.date().isoformat()
            if not used('no_game', key):
                probability, samples = comparable('no_game', None, now, end, rules, read, history)
                if samples >= rules.min_comparisons and fair(probability):
                    lines.append(Line('no_game', key, end, probability, 'activity_and_schedule', samples))
    return min(lines, key=lambda line: abs(line.probability - .5), default=None)
