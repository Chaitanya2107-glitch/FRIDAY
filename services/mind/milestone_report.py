"""Milestone rules, calendar-aware rollups, and local recap formatting."""
from __future__ import annotations

import json
import os
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from itertools import pairwise
from pathlib import Path
from string import Template
from typing import Annotated, Literal

from pydantic import Field, field_validator, model_validator

from core.alive_config import Settings, WallTime
from core.alive_events import Identifier, UnitScore
from services.mind.milestone_inputs import History, Interval, Mark, numeric

CONFIG = Path(__file__).resolve().parents[2] / 'config' / 'milestones.json'
TONE = Literal['standard', 'familiar', 'bright', 'quiet']
POSITIVE = Annotated[int, Field(ge=1, le=10000)]
LINE = Annotated[str, Field(min_length=1, max_length=170, pattern=r'^[^\x00-\x1f\x7f]+$')]
LABELS = {
    'assignments': 'Assignments completed', 'exams': 'Exams completed', 'other_completed': 'Other deadlines completed',
    'early_finishes': 'Finishes ahead of a deadline', 'focus_sessions': 'Completed focus sessions',
    'focus_hours': 'Focus hours', 'longest_focus_minutes': 'Longest continuous focus (min)',
    'best_focus_streak': 'Best focus streak (days)', 'active_days': 'Active days',
    'active_streak': 'Current active streak (days)', 'best_active_streak': 'Best active streak (days)',
    'late_nights': 'Recorded late nights', 'all_nighters': 'Recorded overnight stretches',
    'jokes': 'Jokes that landed', 'bets_won': 'Friendly wagers won', 'bets_lost': 'Friendly wagers lost',
    'body_doubles': 'Completed Body Double sessions', 'bond_tier_ups': 'Bond tier upgrades',
    'apps_first_launched': 'First recorded Island app launches', 'features_first_used': 'Features first used',
    'days_since_install': 'Days since install', 'days_since_first_chat': 'Days since first recorded chat',
}


class Rule(Settings):
    id: Identifier
    metric: Identifier
    kind: Literal['threshold', 'record', 'first', 'each', 'anniversary']
    label: LINE
    template: Identifier
    values: list[POSITIVE] = Field(default_factory=list)
    minimum: POSITIVE | None = None
    step: POSITIVE | None = None
    major: bool = False


class Rules(Settings):
    scan_seconds: POSITIVE
    notice_hours: POSITIVE
    decision_retention_days: POSITIVE
    urgency: UnitScore
    major_threshold: POSITIVE
    familiar_tier: Annotated[int, Field(ge=1, le=4)]
    quiet_moods: list[Identifier]
    bright_moods: list[Identifier]
    thresholds: Annotated[list[POSITIVE], Field(min_length=1)]
    install_date: date | None
    top_apps: Annotated[int, Field(ge=1, le=12)]
    night_end: WallTime
    late_minutes: POSITIVE
    all_night_share: Annotated[float, Field(gt=0, le=1)]
    night_gap_minutes: POSITIVE
    rules: Annotated[list[Rule], Field(min_length=1, max_length=60)]
    templates: dict[Identifier, dict[TONE, LINE]]
    wrapped_takes: dict[Literal['focus', 'activity', 'counts', 'empty'], LINE]

    @field_validator('install_date', mode='before')
    @classmethod
    def install_day(cls, value):
        return date.fromisoformat(value) if isinstance(value, str) else value

    @model_validator(mode='after')
    def check_rules(self):
        if len({rule.id for rule in self.rules}) != len(self.rules):
            raise ValueError('Milestone rule IDs must be unique.')
        if self.wrapped_takes.keys() != {'focus', 'activity', 'counts', 'empty'}:
            raise ValueError('Configure the four Wrapped takes.')
        if self.late_minutes >= int(self.night_end[:2]) * 60 + int(self.night_end[3:]):
            raise ValueError('The late-night window must contain the minimum observed time.')
        for kind, variants in self.templates.items():
            if variants.keys() != {'standard', 'familiar', 'bright', 'quiet'}:
                raise ValueError(f'Configure all milestone tones for {kind}.')
            validate_templates(variants.values(), {'value', 'label', 'subject'})
        validate_templates(self.wrapped_takes.values(), {'hours', 'days', 'completions'})
        for rule in self.rules:
            allowed = {'install', 'first_chat'} if rule.kind == 'anniversary' else LABELS.keys()
            if (rule.metric not in allowed or rule.template not in self.templates
                    or (rule.kind == 'record' and (not rule.minimum or not rule.step))
                    or (rule.kind == 'anniversary' and not rule.values)
                    or (rule.kind == 'each' and rule.metric != 'features_first_used')):
                raise ValueError(f'Invalid milestone rule {rule.id}.')
        return self


def validate_templates(lines, allowed):
    for line in lines:
        template = Template(line)
        if not template.is_valid() or set(template.get_identifiers()) - allowed:
            raise ValueError('Invalid milestone template placeholder.')


def load_rules(path: Path | str | None = None) -> Rules:
    path = Path(path or os.getenv('FRIDAY_MILESTONES_CONFIG') or CONFIG).expanduser()
    data = json.loads(path.read_text(encoding='utf-8-sig'))
    if not isinstance(data, dict):
        raise TypeError('Milestone configuration must be a JSON object.')
    data.pop('_comments', None)
    return Rules.model_validate(data)


def month_window(value: str, now: datetime) -> tuple[str, float, float]:
    month = value or now.strftime('%Y-%m')
    if not re.fullmatch(r'[0-9]{4}-(?:0[1-9]|1[0-2])', month):
        raise ValueError('Use a month in YYYY-MM format.')
    day = date.fromisoformat(month + '-01')
    if not 1970 <= day.year < 9999 or day > now.date():
        raise ValueError('Choose a month up to the current month.')
    later = (day.replace(day=28) + timedelta(days=4)).replace(day=1)
    return month, stamp(day, now), min(stamp(later, now), now.timestamp())


def stamp(day: date, now: datetime, when: time = time()) -> float:
    return datetime.combine(day, when, now.tzinfo).timestamp()


def window(rows: list[Interval], start: float, end: float) -> list[Interval]:
    return [Interval(max(start, row.start), min(end, row.end), row.app, row.song) for row in rows
            if numeric(row.start) and numeric(row.end) and max(start, row.start) < min(end, row.end)]


def union(rows: list[Interval]) -> list[Interval]:
    result: list[Interval] = []
    for row in sorted(rows, key=lambda interval: interval.start):
        if result and row.start <= result[-1].end:
            result[-1] = Interval(result[-1].start, max(row.end, result[-1].end))
        else:
            result.append(Interval(row.start, row.end))
    return result


def by_day(rows: list[Interval], now: datetime) -> dict[date, list[Interval]]:
    days = defaultdict(list)
    for row in rows:
        start = row.start
        while start < row.end:
            day = datetime.fromtimestamp(start, now.tzinfo).date()
            stop = min(row.end, stamp(day + timedelta(days=1), now))
            days[day].append(Interval(start, stop))
            start = stop
    return days


def seconds(rows: list[Interval]) -> float:
    return sum(row.end - row.start for row in rows)


def streaks(dates: dict[date, float]) -> list[Mark]:
    previous, count = 0, 0
    values = []
    for day, at in sorted(dates.items()):
        ordinal = day.toordinal()
        count = count + 1 if ordinal == previous + 1 else 1
        previous = ordinal
        values.append(Mark('', at, count))
    return values


@dataclass
class Totals:
    values: dict[str, float | int | None]
    series: dict[str, list[Mark]]
    origins: dict[str, date]
    busiest_day: str | None
    busiest_seconds: int
    apps: list[dict]
    favourite_song: str | None
    observed_seconds: int
    first_chat_at: float | None


def summarize(history: History, now: datetime, rules: Rules, start=0., end=None, *, labels=False) -> Totals:
    now_at = now.timestamp()
    end = now_at if end is None else end
    focus = union(window(history.focus, start, end))
    desktop = window(history.desktop, start, end)
    desk_time = union(desktop)
    active = by_day(union(focus + desk_time), now)
    focus_days = by_day(focus, now)
    observed = {day: parts[0].end for day, parts in active.items()}
    series: dict[str, list[Mark]] = defaultdict(list)
    for mark in history.marks:
        if not numeric(mark.at) or not start <= mark.at <= end or mark.at == end < now_at:
            continue
        series[mark.metric].append(mark)
        if mark.metric != 'bond_tier_ups':
            day = datetime.fromtimestamp(mark.at, now.tzinfo).date()
            observed[day] = min(observed.get(day, mark.at), mark.at)
    for row in focus:
        series['focus_hours'].append(Mark('focus_hours', row.end, (row.end - row.start) / 3600))
        series['longest_focus_minutes'].append(Mark('longest_focus_minutes', row.end, (row.end - row.start) / 60))
    series['best_active_streak'] = streaks(observed)
    series['best_focus_streak'] = streaks({day: parts[0].end for day, parts in focus_days.items()})
    for day, rows in by_day(desk_time, now).items():
        left, right = stamp(day, now), stamp(day, now, time.fromisoformat(rules.night_end))
        night = window(rows, left, right)
        observed_seconds = seconds(night)
        if observed_seconds >= rules.late_minutes * 60:
            series['late_nights'].append(Mark('late_nights', night[-1].end))
            gaps = [night[0].start - left, right - night[-1].end,
                    *(later.start - prior.end for prior, later in pairwise(night))]
            if observed_seconds >= (right - left) * rules.all_night_share and max(gaps) <= rules.night_gap_minutes * 60:
                series['all_nighters'].append(Mark('all_nighters', night[-1].end))
    values = {key: sum(mark.amount for mark in series[key]) for key in LABELS}
    for key in ('longest_focus_minutes', 'best_focus_streak', 'best_active_streak'):
        values[key] = max((mark.amount for mark in series[key]), default=0)
    current = series['best_active_streak']
    values['active_days'] = len(observed)
    values['active_streak'] = current[-1].amount if current and max(observed) >= now.date() - timedelta(days=1) else 0
    origins = {}
    chat = history.first_chat
    if numeric(chat) and 0 <= chat <= now_at:
        origins['first_chat'] = datetime.fromtimestamp(chat, now.tzinfo).date()
    if rules.install_date and rules.install_date <= now.date():
        origins['install'] = rules.install_date
    for kind in ('install', 'first_chat'):
        values['days_since_' + kind] = (now.date() - origins[kind]).days if kind in origins else None

    apps, songs = defaultdict(list), defaultdict(list)
    if labels:
        for row in desktop:
            if row.app:
                apps[row.app].append(row)
            if row.song:
                songs[row.song].append(row)
    ranked = sorted(((name, seconds(union(rows))) for name, rows in apps.items()), key=lambda pair: (-pair[1], pair[0]))
    song = min(songs, key=lambda name: (-seconds(union(songs[name])), name), default=None)
    busiest = min(active, key=lambda day: (-seconds(active[day]), day), default=None)
    return Totals(values, series, origins, busiest.isoformat() if busiest else None,
                  round(seconds(active[busiest])) if busiest else 0,
                  [{'name': name, 'seconds': round(duration)} for name, duration in ranked[:rules.top_apps]],
                  song, round(seconds(desk_time)), chat if 'first_chat' in origins else None)


def report(totals: Totals, month: str, rules: Rules) -> dict:
    values = totals.values
    hours = float(values['focus_hours'])
    completions = int(values['assignments'] + values['exams'])
    take = 'focus' if hours else 'activity' if totals.observed_seconds else 'counts' if completions else 'empty'
    if take == 'empty' and values['active_days']:
        take = 'activity'
    return {'month': month, 'metrics': totals.values, 'apps': totals.apps, 'favourite_app': totals.apps[0]['name'] if totals.apps else None,
            'favourite_song': totals.favourite_song, 'busiest_day': totals.busiest_day, 'busiest_seconds': totals.busiest_seconds,
            'take': Template(rules.wrapped_takes[take]).substitute(hours=f'{hours:.1f}', days=values['active_days'], completions=completions)}


def formatted(value) -> str:
    return 'Unavailable' if value is None else f'{value:.2f}'.rstrip('0').rstrip('.')


def records(totals: Totals) -> str:
    return '\n'.join(['FRIDAY records', *(f'{label} · {formatted(totals.values[key])}' for key, label in LABELS.items())])


def markdown(view: dict) -> str:
    def escaped(value):
        return re.sub(r'([\\`*_{}\[\]()<>#+!|~])', r'\\\1', value)

    lines = [f"# FRIDAY Wrapped · {view['month']}", '', f"> {escaped(view['take'])}", '', '## Records', '']
    lines.extend(f'- {label} · {formatted(view["metrics"][key])}' for key, label in LABELS.items())
    busiest = view['busiest_day']
    lines += ['', f"Busiest recorded day · {busiest or 'Unavailable'}" + (f" ({view['busiest_seconds'] / 3600:.2f} h)" if busiest else ''),
              f"Favourite app · {escaped(view['favourite_app']) if view['favourite_app'] else 'Unavailable'}",
              f"Favourite song · {escaped(view['favourite_song']) if view['favourite_song'] else 'Unavailable'}", '', '## Top apps', '']
    lines.extend(f"- {escaped(row['name'])} · {row['seconds'] / 3600:.2f} h" for row in view['apps'])
    if not view['apps']:
        lines.append('No foreground app time in the retained Activity timeline for this month.')
    return '\n'.join(lines) + '\n'
