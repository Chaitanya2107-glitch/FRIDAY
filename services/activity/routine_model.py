"""Hour-of-week exposure, transition and dwell probabilities from local activity."""
from __future__ import annotations

import json
from bisect import bisect_left, insort
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, tzinfo
from math import log
from pathlib import Path
from statistics import median
from typing import Annotated

from pydantic import Field, model_validator

from core.alive_config import Settings

STATES = ('away', 'class', 'coding', 'study', 'game', 'media', 'social', 'idle', 'other')
Hour = Annotated[int, Field(ge=0, le=23)]
Days = Annotated[int, Field(ge=1, le=180)]
Minutes = Annotated[int, Field(ge=1, le=1440)]
Weight = Annotated[float, Field(ge=0, le=1)]
Scale = Annotated[float, Field(gt=0, le=100)]
CONFIG = Path(__file__).resolve().parents[2] / 'config/routine.json'


class RoutineSettings(Settings):
    history_days: Days
    min_history_days: Days
    min_observed_days: Days
    min_day_minutes: Minutes
    min_slot_days: Days
    min_slot_minutes: Minutes
    calibration_days: Days
    min_calibration_points: Annotated[int, Field(ge=2, le=10000)]
    prior_minutes: Minutes
    transition_prior: Scale
    transition_weight: Weight
    dwell_weight: Weight
    scale_floor: Scale
    surprise_threshold: Scale
    min_dwell_minutes: Minutes
    tick_seconds: Annotated[int, Field(ge=1, le=3600)]
    fresh_seconds: Annotated[int, Field(ge=1, le=3600)]
    dominant_probability: Annotated[float, Field(gt=.5, le=1)]
    night_start_hour: Hour
    night_end_hour: Hour
    early_hour: Hour
    retry_minutes: Minutes
    pending_hours: Annotated[int, Field(ge=1, le=72)]
    urgency: Annotated[float, Field(ge=0, lt=.9)]
    feedback_minutes: Minutes
    threshold_step: Scale
    max_threshold_increase: Scale
    explained_hours: Annotated[int, Field(ge=1, le=720)]
    receipt_days: Days
    exam_minutes: Minutes
    schedule_overlap_minutes: Annotated[int, Field(ge=1, le=60)]

    @model_validator(mode='after')
    def consistent(self):
        if (self.history_days <= self.min_history_days or self.history_days < self.calibration_days
                or self.history_days < self.min_observed_days or self.night_start_hour <= self.night_end_hour):
            raise ValueError('Use a history window longer than the warm-up and a night spanning midnight.')
        return self


def load_settings() -> RoutineSettings:
    data = json.loads(CONFIG.read_text(encoding='utf-8-sig'))
    if not isinstance(data, dict):
        raise TypeError('Routine settings must be a JSON object.')
    data.pop('_comments', None)
    return RoutineSettings.model_validate(data)


@dataclass(frozen=True)
class Span:
    start: float
    end: float
    state: str


def runs(rows: list[Span]) -> list[Span]:
    result: list[Span] = []
    for row in rows:
        if row.end <= row.start:
            continue
        if result and row.start == result[-1].end and row.state == result[-1].state:
            result[-1] = Span(result[-1].start, row.end, row.state)
        else:
            result.append(row)
    return result


def slot(when: datetime) -> int:
    return when.weekday() * 24 + when.hour


def hours(start: float, end: float, zone: tzinfo | None):
    """Split at local hour boundaries, including partial hours and repeated DST hours."""
    while start < end:
        when = datetime.fromtimestamp(start, zone)
        into_hour = when.minute * 60 + when.second + when.microsecond / 1_000_000
        stop = min(end, start + 3600 - into_hour)
        yield when, stop - start, stop
        start = stop


@dataclass(frozen=True)
class Surprise:
    expected: str
    expected_probability: float
    activity: float
    transition: float | None
    dwell: float | None
    raw: float
    normalized: float
    calibration_points: int


class Week:
    def __init__(self, settings: RoutineSettings, rows: list[Span], now: datetime):
        self.settings, self.zone = settings, now.tzinfo
        self.buckets: dict[int, Counter] = defaultdict(Counter)
        self.daily_hour: dict[int, Counter] = defaultdict(Counter)
        self.dates: dict[int, set] = defaultdict(set)
        self.days: Counter = Counter()
        self.transitions: dict[tuple[int, str], Counter] = defaultdict(Counter)
        self.durations: dict[str, list[float]] = defaultdict(list)
        self.calibration: list[float] = []
        self.first = rows[0].start if rows else now.timestamp()
        self.last = None
        calibration_start = (now - timedelta(days=settings.calibration_days)).timestamp()
        for row in rows:
            previous = self.last.state if self.last and self.last.end == row.start else None
            slices = list(hours(row.start, row.end, self.zone))
            for when, seconds, end in slices:
                key = slot(when)
                if (end >= calibration_start and self.buckets[key]
                        and end - row.start >= settings.min_dwell_minutes * 60):
                    self.calibration.append(self._raw(row.state, previous, key, row.start, end)[-1])
            for when, seconds, _ in slices:
                key = slot(when)
                self.buckets[key][row.state] += seconds
                self.daily_hour[when.hour][row.state] += seconds
                self.days[when.date()] += seconds
                self.dates[key].add(when.date())
            if previous:
                self.transitions[(slot(datetime.fromtimestamp(row.start, self.zone)), previous)][row.state] += 1
            insort(self.durations[row.state], row.end - row.start)
            self.last = row

    def probabilities(self, key: int) -> dict[str, float]:
        exact, pooled = self.buckets[key], self.daily_hour[key % 24]
        prior = self.settings.prior_minutes * 60
        # A small uniform share keeps an unseen state possible, even with a strong pooled history.
        pooled_total, exact_total = pooled.total() + prior, exact.total() + prior
        return {state: (exact[state] + prior * (pooled[state] + prior / len(STATES)) / pooled_total) / exact_total
                for state in STATES}

    def _raw(self, state, previous, key, start, end):
        base = self.probabilities(key)[state]
        transition = dwell = None
        value = -log(base)
        if previous and (counts := self.transitions[(slot(datetime.fromtimestamp(start, self.zone)), previous)]):
            prior = self.settings.transition_prior
            transition = (counts[state] + prior * base) / (counts.total() + prior)
            value -= self.settings.transition_weight * log(transition)
        if durations := self.durations[state]:
            remaining = len(durations) - bisect_left(durations, end - start)
            dwell = (remaining + 1) / (len(durations) + 1)
            value -= self.settings.dwell_weight * log(dwell)
        return base, transition, dwell, value

    @property
    def observed_days(self) -> int:
        return sum(seconds >= self.settings.min_day_minutes * 60 for seconds in self.days.values())

    def ready(self, now: datetime) -> bool:
        cfg = self.settings
        return now.timestamp() - self.first >= cfg.min_history_days * 86400 and self.observed_days >= cfg.min_observed_days

    def score(self, current: Span, now: datetime) -> tuple[Surprise | None, str]:
        cfg = self.settings
        if not self.ready(now):
            return None, 'not enough observed history'
        key = slot(datetime.fromtimestamp(current.end - .000001, self.zone))
        if len(self.dates[key]) < cfg.min_slot_days or self.buckets[key].total() < cfg.min_slot_minutes * 60:
            return None, 'not enough comparable weekdays and hours'
        if len(self.calibration) < cfg.min_calibration_points:
            return None, 'not enough recent comparison scores'
        if current.end - current.start < cfg.min_dwell_minutes * 60:
            return None, 'current activity has not lasted long enough'
        previous = self.last.state if self.last and self.last.end == current.start else None
        base, transition, dwell, raw = self._raw(current.state, previous, key, current.start, current.end)
        center = median(self.calibration)
        mad = median(abs(point - center) for point in self.calibration)
        normalized = (raw - center) / max(cfg.scale_floor, 1.4826 * mad)
        probabilities = self.probabilities(key)
        expected = max(probabilities, key=probabilities.__getitem__)
        return Surprise(expected, probabilities[expected], base, transition, dwell, raw, normalized,
                        len(self.calibration)), 'scored'
