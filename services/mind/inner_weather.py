"""Local affect dynamics and SQLite receipts used by the existing emotion service."""
from __future__ import annotations

import json
import math
import os
import sqlite3
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path
from threading import RLock
from typing import TYPE_CHECKING, Annotated

import yaml
from pydantic import Field, model_validator

from core.alive_config import Settings
from core.alive_events import Identifier, Sensor, UnitScore
from core.logger import logger
from core.state_store import StateStore
from plugins.mood.rules import MOODS
from services.event_bus import EventBus

if TYPE_CHECKING:
    from services.mind.emotional_residue import EmotionalResidue
    from services.mind.moments import MomentCandidate

TOPIC = 'mood.changed'
SOURCE = 'inner-weather'
DEFAULT_PATH = Path(__file__).resolve().parents[2] / 'config' / 'inner_weather.yaml'
Vector = tuple[float, float, float]
Axis = Annotated[float, Field(ge=-1, le=1)]
Axes = Annotated[list[Axis], Field(min_length=3, max_length=3)]
Positive = Annotated[float, Field(gt=0)]
Days = Annotated[int, Field(ge=1)]
ZERO = (0., 0., 0.)


class Impulse(Settings):
    delta: Axes
    tau: Positive | None = None


class DayWeight(Settings):
    scale: Positive
    weights: Axes


class Behaviour(Settings):
    chattiness: Positive
    humour_probability: UnitScore
    voice_style: Identifier
    voice_pace: Annotated[float, Field(ge=0.5, le=2)]
    earcon: Identifier
    idle_set: str
    glow_color: Annotated[str, Field(pattern=r'^#[0-9a-fA-F]{6}$')]
    brightness: UnitScore
    pulse_seconds: Positive
    line: Annotated[str, Field(max_length=200)] = ''


@dataclass(frozen=True)
class DayInputs:
    interactions: int = 0
    accepted: int = 0
    ignored: int = 0
    completed: int = 0
    overdue: int = 0
    first_activity_delta_minutes: float = 0.
    quiet_seconds: float = 0.
    weather: float = 0.


class WeatherSettings(Settings):
    fast_tau: Positive
    slow_tau: Positive
    tick_seconds: Positive
    debounce_seconds: Annotated[float, Field(ge=0)]
    publish_interval: Annotated[float, Field(ge=0)]
    publish_distance: Positive
    mood_lines: bool
    line_distance: Positive
    line_urgency: UnitScore
    decision_history_days: Days
    baseline: Axes
    personality_traits: Annotated[list[Identifier], Field(min_length=3, max_length=3)]
    personality_weights: Axes
    fast_mix: UnitScore
    energy_peak_hour: Annotated[float, Field(ge=0, lt=24)]
    clock_weights: Axes
    activity_history_days: Days
    minimum_activity_days: Days
    quiet_after_seconds: Positive
    weather_ttl_seconds: Positive
    weather_scores: dict[int, Axis]
    day_inputs: dict[Identifier, DayWeight]
    events: dict[Identifier, Impulse]
    centroids: dict[Identifier, Axes]
    behaviour: dict[Identifier, Behaviour]
    voice_styles: dict[Identifier, Annotated[float, Field(ge=0.5, le=2)]]

    @model_validator(mode='after')
    def check_tables(self):
        if not self.centroids or self.centroids.keys() != self.behaviour.keys():
            raise ValueError('Every mood centroid must have one behaviour row.')
        if any(row.idle_set not in MOODS for row in self.behaviour.values()):
            raise ValueError('Every idle_set must name an existing Mochi pose.')
        if any(row.voice_style not in self.voice_styles for row in self.behaviour.values()):
            raise ValueError('Every voice_style must have a configured pitch multiplier.')
        if self.day_inputs.keys() != asdict(DayInputs()).keys():
            raise ValueError('Configure each supported day input.')
        return self


def load_settings(path: Path | str | None = None) -> WeatherSettings:
    selected = path or os.getenv('FRIDAY_INNER_WEATHER_CONFIG') or DEFAULT_PATH
    with Path(selected).expanduser().resolve().open(encoding='utf-8-sig') as source:
        return WeatherSettings.model_validate(yaml.safe_load(source))


@dataclass(frozen=True)
class MoodState:
    valence: float
    arousal: float
    social_energy: float
    label: str
    intensity: float

    @property
    def axes(self) -> Vector:
        return self.valence, self.arousal, self.social_energy


def bounded(value: float) -> float:
    return max(-1., min(1., value))


def classify(axes: Vector, centroids: dict[str, list[float]]) -> tuple[MoodState, dict[str, float]]:
    scores = {name: math.dist(axes, point) for name, point in centroids.items()}
    return MoodState(*axes, min(scores, key=scores.__getitem__), math.hypot(*axes) / math.sqrt(len(axes))), scores


def _carry(seconds: float, fast_tau: float, slow_tau: float, fast_keep: float, slow_keep: float) -> float:
    """Exact slow-layer response to a fast impulse that decays during this interval."""
    if math.isclose(fast_tau, slow_tau):
        return seconds / slow_tau * slow_keep
    return fast_tau / (fast_tau - slow_tau) * (fast_keep - slow_keep)


class InnerWeather:
    def __init__(self, store: StateStore, bus: EventBus, settings: WeatherSettings, *,
                 traits: Callable[[], dict[str, float]] = dict,
                 inputs: Callable[[sqlite3.Connection, datetime], DayInputs] = lambda db, now: DayInputs(),
                 submit: Callable[[MomentCandidate], MomentCandidate | None] | None = None,
                 residue: EmotionalResidue | None = None):
        self.store, self.bus, self.settings = store, bus, settings
        self.traits, self.inputs, self.submit = traits, inputs, submit
        self.residue = residue
        self.withdrawn = False
        self.residue_episode: int | None = None
        self.residue_enabled = False
        self.lock = RLock()
        self.next_tick = float('-inf')
        self.published: MoodState | None = None
        store.migrate("""
            CREATE TABLE IF NOT EXISTS inner_weather_daily (
                day TEXT PRIMARY KEY, at REAL NOT NULL, samples INTEGER NOT NULL,
                mood TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS inner_weather_decisions (
                id INTEGER PRIMARY KEY, at REAL NOT NULL, action TEXT NOT NULL, receipt TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS inner_weather_decision_time ON inner_weather_decisions(at);
        """)

    def payload(self) -> dict | None:
        mood = self.published
        if mood is None:
            return None
        payload = {**asdict(mood), 'behaviour': self.behaviour().model_dump(exclude={'line'})}
        if self.residue is not None:
            payload['withdrawn'] = self.withdrawn
            payload['residue_episode'] = self.residue_episode
        return payload

    def behaviour(self) -> Behaviour | None:
        if self.published is None:
            return None
        behaviour = self.settings.behaviour[self.published.label]
        if self.residue is not None and self.withdrawn:
            rules = self.residue.settings
            return behaviour.model_copy(update={
                'idle_set': rules.quiet_pose, 'glow_color': rules.quiet_glow,
                'brightness': behaviour.brightness * rules.glow_multiplier,
                'humour_probability': behaviour.humour_probability * rules.humour_multiplier,
            })
        return behaviour

    def tick(self, *, force=False) -> MoodState | None:
        with self.lock:
            now = self.store.clock.now()
            if not force and now.timestamp() < self.next_tick:
                return None
            self.next_tick = now.timestamp() + self.settings.tick_seconds
            if self.residue is not None:
                self.residue.tick()
            return self._update(now)

    def refresh_residue(self) -> None:
        with self.lock:
            self._update(self.store.clock.now())

    def record(self, event: str, *, sensor: Sensor | None = None) -> MoodState | None:
        if not isinstance(event, str) or event not in self.settings.events:
            return None
        with self.lock:
            return self._update(self.store.clock.now(), event, sensor)

    def _advance(self, state, stamp, startup):
        slow = state.get('slow', ZERO)
        fast = state.get('fast', {})
        seconds = max(0., stamp - state.get('at', stamp))
        target = ZERO if startup else state.get('target', ZERO)
        keep = math.exp(-seconds / self.settings.slow_tau)
        slow = [value + (aim - value) * -math.expm1(-seconds / self.settings.slow_tau)
                for value, aim in zip(slow, target, strict=True)]
        for key, impulse in fast.items():
            tau = float(key)
            fast_keep = math.exp(-seconds / tau)
            if not startup:
                carry = _carry(seconds, tau, self.settings.slow_tau, fast_keep, keep)
                slow = [value + effect * carry for value, effect in zip(slow, impulse, strict=True)]
            fast[key] = [value * fast_keep for value in impulse]
        return [bounded(value) for value in slow], fast, seconds

    def _update(self, now, event=None, sensor=None):
        settings = self.settings
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            if sensor is not None and not self.bus.sensor_enabled(sensor, db=db):
                return None
            saved = self.store.get(SOURCE, 'state', {}, db=db)
            stamp = max(now.timestamp(), saved.get('at', now.timestamp()))
            startup = self.published is None
            slow, fast, elapsed = self._advance(saved, stamp, startup)
            if event:
                row = settings.events[event]
                key = str(row.tau or settings.fast_tau)
                fast[key] = [bounded(value + delta) for value, delta in zip(fast.get(key, ZERO), row.delta, strict=True)]
            recent = [event, stamp] if event else saved.get('recent')
            if recent and (recent[0] not in settings.events or
                           stamp - recent[1] > (settings.events[recent[0]].tau or settings.fast_tau)):
                recent = None
            traits = self.traits()
            baseline = [bounded(base + weight * (traits.get(trait, .5) - .5))
                        for base, weight, trait in zip(settings.baseline, settings.personality_weights,
                                                       settings.personality_traits, strict=True)]
            inputs = asdict(self.inputs(db, now))
            clock = math.cos(math.tau * (now.hour + now.minute / 60 - settings.energy_peak_hour) / 24)
            target = [bounded(weight * clock + sum(
                rule.weights[i] * bounded(inputs[name] / rule.scale) for name, rule in settings.day_inputs.items()))
                      for i, weight in enumerate(settings.clock_weights)]
            emotion = [bounded(sum(impulse[i] for impulse in fast.values())) for i in range(len(ZERO))]
            residue = self.residue.reading(db, stamp, settings.slow_tau) if self.residue is not None else None
            residue_enabled = residue is not None and residue.enabled
            mood_slow = slow
            withdrawn = False
            episode = None
            if residue is not None:
                rules = self.residue.settings
                withdrawn = residue.hurt >= rules.withdrawal_threshold
                episode = residue.episode
                emotion = [bounded(value + weight * residue.fast)
                           for value, weight in zip(emotion, rules.fast_weights, strict=True)]
                mood_slow = [bounded(value + weight * residue.slow)
                             for value, weight in zip(slow, rules.slow_weights, strict=True)]
            axes = tuple(bounded(base + mood + settings.fast_mix * feeling)
                         for base, mood, feeling in zip(baseline, mood_slow, emotion, strict=True))
            mood, scores = classify(axes, settings.centroids)
            previous = self.published
            if previous is None or mood.label == previous.label:
                pending = None
            else:
                pending = saved.get('pending')
                if not pending or pending[0] != mood.label:
                    pending = [mood.label, stamp]
            distance = math.dist(axes, previous.axes) if previous else 0.
            due = stamp - saved.get('published_at', stamp) >= settings.publish_interval
            settled = pending is not None and stamp - pending[1] >= settings.debounce_seconds
            publish = (startup or withdrawn != self.withdrawn or episode != self.residue_episode
                       or residue_enabled != self.residue_enabled
                       or due and (settled or pending is None and distance >= settings.publish_distance))
            day = now.date().isoformat()
            behaviour = settings.behaviour[mood.label]
            propose = bool(not withdrawn and self.submit and settings.mood_lines and behaviour.line and publish and settled
                           and distance >= settings.line_distance and saved.get('line_day') != day)
            action = 'startup' if startup else 'published' if publish else 'debouncing' if pending else 'held'
            receipt = {
                'event': event, 'recent': recent, 'elapsed': elapsed, 'inputs': inputs, 'clock': clock,
                'baseline': baseline, 'fast': emotion, 'slow': mood_slow, 'target': target, 'mood': asdict(mood),
                'scores': scores, 'distance': distance, 'moment_proposed': propose,
            }
            if residue is not None:
                receipt['residue'] = asdict(residue) | {'withdrawn': withdrawn}
            self.store.set(SOURCE, 'state', {
                'at': stamp, 'day': day, 'fast': fast, 'slow': slow, 'target': target, 'recent': recent,
                'pending': None if publish else pending,
                'published_at': stamp if publish else saved.get('published_at', stamp),
                'line_day': day if propose else saved.get('line_day'),
            }, db=db)
            db.execute('INSERT INTO inner_weather_daily VALUES(?,?,1,?) '
                       'ON CONFLICT(day) DO UPDATE SET at=excluded.at, samples=samples+1, mood=excluded.mood',
                       (day, stamp, json.dumps(asdict(mood))))
            db.execute('INSERT INTO inner_weather_decisions(at,action,receipt) VALUES(?,?,?)',
                       (stamp, action, json.dumps(receipt, separators=(',', ':'), allow_nan=False)))
            if startup or saved.get('day') != day:
                db.execute('DELETE FROM inner_weather_decisions WHERE at<?',
                           ((now - timedelta(days=settings.decision_history_days)).timestamp(),))

        if publish:
            self.published = mood
            self.withdrawn = withdrawn
            self.residue_episode = episode
            self.residue_enabled = residue_enabled
            self.bus.publish(TOPIC, {'inner_weather': self.payload()}, plugin_id=SOURCE)
        if propose:
            from services.mind.moments import IslandNotice, MomentCandidate

            try:
                self.submit(MomentCandidate(
                    feature=SOURCE, text_or_action=IslandNotice(behaviour.line), urgency=settings.line_urgency,
                    intimacy_level=0, mood_tags=(), cooldown_key=SOURCE,
                    explanation=f'Mochi changed from {previous.label} to {mood.label} (axis distance {distance:.2f}).',
                ))
            except (OSError, sqlite3.Error, RuntimeError) as error:
                logger.warning('Inner Weather moment unavailable (%s)', type(error).__name__)
        return mood

    def explain(self) -> str:
        with self.store.connection() as db:
            row = db.execute("SELECT action, receipt FROM inner_weather_decisions "
                             "WHERE action IN ('startup','published') ORDER BY id DESC LIMIT 1").fetchone()
        if row is None:
            return 'Inner Weather has no decisions yet.'
        receipt = json.loads(row['receipt'])
        label = receipt['mood']['label']
        causes = ', '.join(f"{key.replace('_', ' ')} {value:g}" for key, value in receipt['inputs'].items() if value)
        recent = receipt.get('recent')
        residue = receipt.get('residue', {})
        return (f"Mochi is in {label.replace('_', ' ')}. Its centroid was closest (distance {receipt['scores'][label]:.2f}). "
                f"Recent emotion was {', '.join(f'{x:+.2f}' for x in receipt['fast'])}, and accumulated mood was "
                f"{', '.join(f'{x:+.2f}' for x in receipt['slow'])} across valence, arousal and social energy. "
                + (f"I recently registered {recent[0].replace('_', ' ')}. " if recent else '')
                + (f"Interaction residue contributed {residue['fast']:+.2f} to fast affect and "
                   f"{residue['slow']:+.2f} to slow mood. " if residue.get('fast') or residue.get('slow') else '')
                + (f"Day inputs were {causes}. " if causes else '')
                + ('I selected these Island settings when Inner Weather started.' if row['action'] == 'startup'
                   else 'I selected these Island settings after the mood change settled.'))
