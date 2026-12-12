"""Collect and interpret opted-in desktop activity without entering the conversation pipeline."""
from __future__ import annotations

import json
import re
import unicodedata
from bisect import bisect_left, bisect_right
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path, PureWindowsPath
from typing import Annotated, Literal, NamedTuple

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .policy import Sample

Hour = Annotated[int, Field(ge=0, le=23)]
DayPart = Literal['morning', 'afternoon', 'evening', 'night']
CONFIG = Path(__file__).resolve().parents[2] / 'config/activity_timeline.json'


class TimelineSettings(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)
    sample_seconds: Annotated[float, Field(ge=1, le=60)]
    max_gap_seconds: Annotated[float, Field(ge=2, le=300)]
    retention_days: Annotated[int, Field(ge=1, le=3650)]
    compact_hour: Hour
    activity_gap_minutes: Annotated[float, Field(gt=0, le=60)]
    focus_minutes: Annotated[float, Field(gt=0, le=1440)]
    typing_focus_minutes: Annotated[float, Field(gt=0, le=1440)]
    typing_keys_per_minute: Annotated[float, Field(gt=0, le=1000)]
    typing_coverage: Annotated[float, Field(gt=0, le=1)]
    around_minutes: Annotated[int, Field(ge=1, le=360)]
    exam_hours: Annotated[int, Field(ge=1, le=24)]
    dayparts: dict[DayPart, tuple[Hour, Hour]]
    metadata_chars: Annotated[int, Field(ge=32, le=1024)]
    media_timeout_seconds: Annotated[float, Field(gt=0, le=2)]
    redact_patterns: list[str]
    query_days: Annotated[int, Field(ge=1, le=31)]
    query_segment_limit: Annotated[int, Field(ge=1, le=24000)]
    wire_page_chars: Annotated[int, Field(ge=16000, le=60000)]

    @field_validator('redact_patterns')
    @classmethod
    def valid_patterns(cls, patterns):
        for pattern in patterns:
            try:
                re.compile(pattern)
            except re.error as error:
                raise ValueError('Invalid timeline redaction pattern.') from error
        return patterns

    @model_validator(mode='after')
    def valid_settings(self):
        if (self.max_gap_seconds < self.sample_seconds or self.typing_focus_minutes > self.focus_minutes
                or self.dayparts.keys() != {'morning', 'afternoon', 'evening', 'night'}
                or any(start == end for start, end in self.dayparts.values())):
            raise ValueError('Inconsistent activity timeline timings.')
        return self


def load_settings() -> TimelineSettings:
    data = json.loads(CONFIG.read_text(encoding='utf-8'))
    if not isinstance(data, dict):
        raise TypeError('Activity timeline settings must be a JSON object.')
    data.pop('_comments', None)
    return TimelineSettings.model_validate(data)


class WindowDetails(NamedTuple):
    title: str
    file: str


class Reading(NamedTuple):
    process: str
    app: str
    title: str
    file: str
    media_title: str
    media_artist: str
    idle: bool
    screen: str
    category: str


class Timeline:
    def __init__(self, api, policy, store, settings: TimelineSettings, *, redact: Callable[[str], str] | None = None):
        self.api, self.policy, self.store, self.settings = api, policy, store, settings
        self.redact = redact
        self.patterns = [re.compile(pattern, re.IGNORECASE) for pattern in settings.redact_patterns]
        self.display = None
        self.next_compact: datetime | None = None
        self.reading: Reading | None = None
        self.rowid: int | None = None
        self.start = self.seen = self.saved = 0.
        self.media: tuple[str, str] = ('', '')
        self.media_key: tuple[str, str] | None = None
        self.media_due = 0.
        self.last_decision = 'Detailed activity logging requires explicit permission.'

    def _metadata(self, text: str) -> str:
        value = ''.join(' ' if unicodedata.category(char).startswith('C') else char for char in text).strip()
        if self.redact is not None:
            value = self.redact(value)
        for pattern in self.patterns:
            value = pattern.sub('[redacted]', value)
        return value[:self.settings.metadata_chars]

    def details(self, sample: Sample, raw_title: str) -> WindowDetails | None:
        """Run at the collection boundary before the raw title can leave the provider."""
        if sample.private or not sample.process or self.policy.timeline_denied(sample.process, raw_title):
            return None
        title = self._metadata(raw_title)
        # Only use an absolute path supplied by the window. Never scan open handles or guess a file.
        for part in title.split(' - '):
            candidate = part.strip().strip('"')
            path = PureWindowsPath(candidate)
            if (path.is_absolute() and re.fullmatch(r'[a-zA-Z]:', path.drive) and '..' not in path.parts
                    and path.suffix and '[redacted]' not in candidate and not re.search(r'[<>|?*]', candidate)):
                return WindowDetails(title, str(path))
        return WindowDetails(title, '')

    def screen(self) -> str:
        if self.display is None:
            from services.friday_island_server.desk_pet_sources import DisplayMonitor

            self.display = DisplayMonitor()
            self.display.start()
        return self.display.snapshot()[0]

    def _playing(self, process: str, title: str, now: float) -> tuple[str, str]:
        from services.activity.categories import APPS, BROWSERS
        from services.automation.media_control import playing_metadata

        key = (process, title)
        if self.media_key != key or now >= self.media_due:
            self.media_key, self.media_due = key, now + self.settings.sample_seconds
            source, track, artist = playing_metadata(process, timeout=self.settings.media_timeout_seconds,
                                                     background=tuple(app + '.exe' for app in sorted(APPS['music'])))
            # A browser's playing tab can be private even when a different tab is foreground.
            clean_track = self._metadata(track)
            trusted_tab = (source.removesuffix('.exe') not in BROWSERS
                           or bool(clean_track and '[redacted]' not in clean_track and clean_track.casefold() in title.casefold()))
            if track and trusted_tab and not self.policy.timeline_denied(source, f'{track} {artist}'):
                self.media = clean_track, self._metadata(artist)
            else:
                self.media = '', ''
        return self.media

    def sample(self, sample: Sample, details: WindowDetails | None, idle: bool, screen: str, now: float):
        if screen not in {'off', 'locked'} and (sample.private or (sample.process is not None and details is None)):
            if self.reading is not None:
                self.boundary()
                self.record_decision('window excluded', now, chosen='leave a gap')
            return
        if screen in {'off', 'locked'}:
            self.media_key, self.media = None, ('', '')
            reading = Reading('', '', '', '', '', '', True, screen, 'idle')
        elif idle:
            track, artist = self._playing(sample.process, details.title, now) if details and sample.process else ('', '')
            reading = Reading('', '', '', '', track, artist, True, screen, 'idle')
        elif details is None:
            self.boundary()
            return
        else:
            track, artist = self._playing(sample.process, details.title, now)
            reading = Reading(sample.process, sample.app_name or sample.process, *details, track, artist,
                              False, screen, category(sample))
        self.observe(reading, now)

    def observe(self, reading: Reading, now: float):
        if self.reading is not None and not 0 < now - self.seen <= self.settings.max_gap_seconds:
            self.boundary()
        if self.reading != reading:
            if self.reading is not None:
                # Never extend active dwell into a known idle or screen-off interval.
                self._save(self.seen if reading.idle and not self.reading.idle else now)
            self.reading, self.rowid, self.start, self.saved = reading, None, now, now
            self.record_decision('sample changed', now, chosen='start segment', category=reading.category,
                                 idle=reading.idle, screen=reading.screen)
        self.seen = now
        if now - self.saved >= self.settings.sample_seconds:
            self._save(now)

    def _save(self, end: float):
        if self.reading is not None and end > self.saved:
            action = 'insert' if self.rowid is None else 'extend'
            self.rowid = self.store.save_timeline(self.start, end, self.reading, self.rowid)
            self.saved = end
            self.api.log.debug('Activity timeline at=%.3f action=%s category=%s seconds=%.3f',
                               end, action, self.reading.category, end - self.start)

    def boundary(self):
        self._save(self.seen)
        self.reading, self.rowid = None, None
        self.media_key, self.media = None, ('', '')

    def stop(self):
        self.boundary()
        if self.display is not None:
            self.display.close()
            self.display = None

    def cutoff(self, now: datetime) -> float:
        return now.timestamp() - timedelta(days=self.settings.retention_days).total_seconds()

    def maintain(self, now: datetime):
        if self.next_compact is None or now >= self.next_compact:
            cutoff = self.cutoff(now)
            expired, clipped, merged = self.store.compact_timeline(cutoff, self.rowid)
            due = now.replace(hour=self.settings.compact_hour, minute=0, second=0, microsecond=0)
            self.next_compact = due if due > now else due + timedelta(days=1)
            if expired or clipped or merged:
                self.record_decision('retention and compaction', now.timestamp(), cutoff=cutoff,
                                     expired=expired, clipped=clipped, merged=merged)

    def record_decision(self, reason: str, stamp: float, **facts):
        self.last_decision = reason.replace('_', ' ').capitalize() + '.'
        if reason == 'activity reconstructed':
            self.last_decision = f"{facts['segments']} segments were grouped into {facts['groups']} activities."
        self.api.log.info('Activity timeline at=%.3f reason=%s inputs=%s', stamp, reason, facts)
        # Content stays in SQLite and in the direct local reply. Subscribers get only decision facts.
        self.api.publish('activity.timeline_updated', {'at': stamp, 'reason': reason, **facts})


def category(sample: Sample) -> str:
    from services.activity.categories import APPS, BROWSERS

    process = (sample.process or '').removesuffix('.exe')
    mapped = {'coding': 'coding', 'entertainment': 'media', 'games': 'game', 'communication': 'chat', 'social': 'chat'}
    if sample.category in mapped:
        return mapped[sample.category]
    if process in APPS['documents']:
        return 'writing'
    if process in BROWSERS:
        return 'browsing'
    return 'other'


def interpret(rows: list[dict], settings: TimelineSettings, typing: list[tuple[float, float]]) -> tuple[list[dict], dict]:
    """Group related windows and score focus using uninterrupted dwell and optional numeric typing."""
    groups: list[list[dict]] = []
    group: list[dict] = []
    switches = 0
    first = last = None
    previous_app = None
    max_gap = timedelta(minutes=settings.activity_gap_minutes).total_seconds()
    for row in rows:
        if row['idle']:
            group = []
            continue
        app = row['process'], row['app']
        first = row['start'] if first is None else first
        last = row['end']
        switches += int(previous_app is not None and previous_app != app)
        previous_app = app
        if not group or row['start'] - group[-1]['end'] >= max_gap or not related(group[-1], row):
            group = []
            groups.append(group)
        group.append(row)

    typing_starts = [window[0] for window in typing]
    typing_ends = [window[1] for window in typing]
    activities = []
    for group in groups:
        seconds_by_category: dict[str, float] = {}
        runs: list[tuple[float, float]] = []
        for row in group:
            start, end = row['start'], row['end']
            label = row['category']
            seconds_by_category[label] = seconds_by_category.get(label, 0.) + end - start
            if runs and runs[-1][1] == start:
                runs[-1] = runs[-1][0], end
            else:
                runs.append((start, end))
        focus = 0.
        assisted = False
        blocks = []
        for start, end in runs:
            dwell = end - start
            if dwell >= timedelta(minutes=settings.focus_minutes).total_seconds():
                focus = max(focus, dwell)
                blocks.append((start, end))
            elif dwell >= timedelta(minutes=settings.typing_focus_minutes).total_seconds():
                low, high = bisect_left(typing_starts, start), bisect_right(typing_ends, end)
                coverage = sum(b - a for a, b in typing[low:high]) / dwell
                if coverage >= settings.typing_coverage:
                    assisted, focus = True, max(focus, dwell)
                    blocks.append((start, end))
        activities.append({
            'start': group[0]['start'], 'end': group[-1]['end'],
            'category': max(seconds_by_category, key=seconds_by_category.__getitem__),
            'active_seconds': sum(seconds_by_category.values()), 'focus_seconds': focus,
            'typing_assisted': assisted, 'focus_blocks': blocks,
        })
    return activities, {
        'switches': switches, 'first_activity': first, 'last_activity': last,
        'longest_focus_seconds': max((row['focus_seconds'] for row in activities), default=0.),
    }


def related(left: dict, right: dict) -> bool:
    if left['file'] and right['file']:
        return PureWindowsPath(left['file']).parent == PureWindowsPath(right['file']).parent
    return (left['process'], left['app']) == (right['process'], right['app'])
