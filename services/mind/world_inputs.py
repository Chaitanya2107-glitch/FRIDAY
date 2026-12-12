"""Validated local world settings and the optional coordinate-only forecast."""
import json
import os
from datetime import UTC, date, datetime, timedelta, timezone, tzinfo
from pathlib import Path
from string import Template
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, TypeAdapter, field_validator, model_validator

from core.alive_config import Settings, WallTime
from core.alive_events import Identifier, UnitScore
from plugins.briefings.weather import request_forecast

CONFIG = Path(__file__).resolve().parents[2] / 'config'
ACCESSORY = Literal['diya', 'party_hat', 'scarf', 'sunglasses']
KIND = Literal['festival', 'holiday', 'birthday', 'exam', 'event']
MOMENT = Literal['rain', 'festival', 'sunset', 'late']
TEXT = Annotated[str, Field(min_length=1, max_length=130, pattern=r'^[^\x00-\x1f\x7f]+$')]
NAME = Annotated[str, Field(min_length=1, max_length=64, pattern=r'^[^\x00-\x1f\x7f]+$')]
POSITIVE = Annotated[int, Field(ge=1, le=1440)]
TEMPERATURE = Annotated[float, Field(ge=-100, le=70)]
CODE = Annotated[int, Field(ge=0, le=99)]
PERCENT = Annotated[int, Field(ge=0, le=100)]
RAIN_CODES = frozenset((51, 53, 55, 56, 57, 61, 63, 65, 66, 67, 80, 81, 82, 95, 96, 99))
SNOW_CODES = frozenset((71, 73, 75, 77, 85, 86))


def timezone_for(name: str) -> tzinfo:
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        # IST has no current seasonal offset changes, including on Windows without tzdata.
        if name in ('Asia/Kolkata', 'Asia/Calcutta'):
            return timezone(timedelta(hours=5, minutes=30), 'IST')
        if name == 'UTC':
            return UTC
        raise ValueError('Unknown city timezone.') from None


class City(Settings):
    name: NAME
    latitude: Annotated[float, Field(ge=-90, le=90)]
    longitude: Annotated[float, Field(ge=-180, le=180)]
    timezone: Annotated[str, Field(min_length=1, max_length=80)]

    @field_validator('timezone')
    @classmethod
    def valid_timezone(cls, value: str) -> str:
        timezone_for(value)
        return value


class MomentRules(Settings):
    check_minutes: POSITIVE
    urgency: UnitScore
    bond_level: Annotated[int, Field(ge=1, le=4)]
    screen_hours: Annotated[float, Field(gt=0, le=24)]
    screen_lookback_hours: Annotated[int, Field(ge=1, le=24)]
    screen_recency_seconds: POSITIVE
    sunset_lead_minutes: POSITIVE
    travel_minutes: POSITIVE
    rain_lead_minutes: POSITIVE
    rain_probability: PERCENT
    late_after: WallTime
    templates: dict[MOMENT, TEXT]

    @model_validator(mode='after')
    def consistent(self):
        allowed = {'rain': set(), 'festival': {'event'}, 'sunset': {'hours'}, 'late': set()}
        if self.templates.keys() != allowed.keys() or self.screen_hours > self.screen_lookback_hours:
            raise ValueError('Check the world templates and screen-time window.')
        for kind, text in self.templates.items():
            template = Template(text)
            if not template.is_valid() or set(template.get_identifiers()) - allowed[kind]:
                raise ValueError('Unknown placeholder in a world template.')
        return self


class WorldRules(Settings):
    default_city: Identifier
    cities: Annotated[dict[Identifier, City], Field(min_length=1, max_length=256)]
    tick_seconds: POSITIVE
    twilight_minutes: POSITIVE
    weather_cache_minutes: POSITIVE
    weather_retry_minutes: POSITIVE
    weather_stale_hours: POSITIVE
    weather_timeout_seconds: Annotated[int, Field(ge=1, le=30)]
    forecast_hours: Annotated[int, Field(ge=2, le=48)]
    winter_months: list[Annotated[int, Field(ge=1, le=12)]]
    scarf_max_celsius: TEMPERATURE
    dark_mood_delta: Annotated[float, Field(ge=-.25, le=0)]
    decision_retention_days: POSITIVE
    moments: MomentRules

    @model_validator(mode='after')
    def consistent(self):
        if self.default_city not in self.cities or self.weather_stale_hours * 60 < self.weather_cache_minutes:
            raise ValueError('Check the default city and weather cache windows.')
        return self


class CalendarEvent(Settings):
    date: str
    through: str | None = None
    name: NAME
    kind: KIND
    accessory: ACCESSORY | None = None

    @model_validator(mode='after')
    def valid_range(self):
        end = self.through or self.date
        if len(end) != len(self.date) or len(end) not in (5, 10):
            raise ValueError('Use YYYY-MM-DD or MM-DD for both calendar dates.')
        for value in (self.date, end):
            parsed = date.fromisoformat(value if len(value) == 10 else f'2000-{value}')
            if not parsed.isoformat().endswith(value):
                raise ValueError('Use ISO calendar dates.')
        if len(end) == 10 and end < self.date:
            raise ValueError('The calendar range ends before it starts.')
        return self

    def matches(self, day: date) -> bool:
        value = day.isoformat() if len(self.date) == 10 else day.strftime('%m-%d')
        end = self.through or self.date
        if end < self.date:
            return value >= self.date or value <= end
        return self.date <= value <= end


def _document(path: Path | str) -> dict:
    data = json.loads(Path(path).expanduser().read_text(encoding='utf-8-sig'))
    if not isinstance(data, dict):
        raise TypeError('World configuration must be a JSON object.')
    data.pop('_comments', None)
    return data


def load_rules(path: Path | str | None = None) -> WorldRules:
    data = _document(path or os.getenv('FRIDAY_WORLD_CONFIG') or CONFIG / 'world_state.json')
    if isinstance(data.get('moments'), dict):
        data['moments'].pop('_comments', None)
    return WorldRules.model_validate(data)


def load_calendar(path: Path | str | None = None) -> list[CalendarEvent]:
    data = _document(path or os.getenv('FRIDAY_WORLD_CALENDAR') or CONFIG / 'world_calendar.json')
    return TypeAdapter(list[CalendarEvent]).validate_python(data.get('events'))


def todays_event(events: list[CalendarEvent], today: date) -> CalendarEvent | None:
    priority = {'birthday': 0, 'festival': 1, 'holiday': 2, 'exam': 3, 'event': 4}
    return min((event for event in events if event.matches(today)), key=lambda event: priority[event.kind], default=None)


class ForecastHour(Settings):
    at: Annotated[int, Field(ge=0)]
    probability: PERCENT
    code: CODE


class Forecast(Settings):
    celsius: TEMPERATURE
    code: CODE
    hours: Annotated[list[ForecastHour], Field(max_length=48)]

    @property
    def precipitation(self) -> str:
        return 'rain' if self.code in RAIN_CODES else 'snow' if self.code in SNOW_CODES else 'none'

    def rain_chance(self, departure: float, arrival: float) -> int:
        # Open-Meteo accumulations are for the preceding hour ending at the given time.
        return max((row.probability for row in self.hours if row.code in RAIN_CODES
                    and row.at > departure and row.at - 3600 < arrival), default=0)


class CachedForecast(Settings):
    city: Identifier
    latitude: float
    longitude: float
    fetched_at: float
    forecast: Forecast


def fetch_forecast(city: City, rules: WorldRules) -> Forecast:
    data = request_forecast(round(city.latitude, 2), round(city.longitude, 2), timeout=rules.weather_timeout_seconds,
                            current='temperature_2m,weather_code', hourly='precipitation_probability,weather_code',
                            timeformat='unixtime', timezone='GMT', forecast_hours=rules.forecast_hours)
    current, hourly = (data.get('current'), data.get('hourly', {})) if isinstance(data, dict) else (None, None)
    if not isinstance(current, dict) or not isinstance(hourly, dict):
        raise TypeError('Invalid weather response.')
    times, probabilities, codes = (hourly.get(key, []) for key in ('time', 'precipitation_probability', 'weather_code'))
    if not all(isinstance(rows, list) for rows in (times, probabilities, codes)) or len(times) > rules.forecast_hours:
        raise ValueError('Invalid hourly weather series.')
    hours = [ForecastHour(at=stamp, probability=probability, code=code)
             for stamp, probability, code in zip(times, probabilities, codes, strict=True)
             if None not in (stamp, probability, code)]
    return Forecast(celsius=current['temperature_2m'], code=current['weather_code'], hours=hours)


def screen_time(now: datetime, rules: MomentRules) -> float | None:
    from services.activity.routine_inputs import active_desktop, activity

    if not active_desktop():
        return None
    stamp = now.timestamp()
    start = stamp - rules.screen_lookback_hours * 3600
    cursor, seconds = start, 0.
    for row in activity(start, stamp, zone=now.tzinfo):
        if row.state not in ('idle', 'away', 'class'):
            seconds += max(0., row.end - max(cursor, row.start))
            cursor = max(cursor, row.end)
    return seconds if seconds and stamp - cursor <= rules.screen_recency_seconds else None


def next_class(now: datetime) -> float | None:
    from services.schedule_adapter import ScheduleAdapter

    classes = ScheduleAdapter(now=lambda: now).classes_between(now.date(), 2)
    stamp = now.timestamp()
    starts = (row.start.replace(tzinfo=now.tzinfo).timestamp() for row in classes if row.start is not None)
    return min((start for start in starts if start > stamp), default=None)
