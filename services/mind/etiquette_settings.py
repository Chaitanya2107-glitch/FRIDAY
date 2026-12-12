"""Validated settings for the local interruption policy."""
import os
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, model_validator

from core.alive_config import Settings, _merge, _read
from core.alive_events import UnitScore

DEFAULT_PATH = Path(__file__).resolve().parents[2] / 'config' / 'etiquette.json'
Positive = Annotated[float, Field(gt=0)]
State = Literal['available', 'focused', 'typing', 'protected', 'sleep']
Level = Literal[0, 1, 2, 3]
Triple = Annotated[list[Level], Field(min_length=3, max_length=3)]
Tiers = Annotated[list[Triple], Field(min_length=5, max_length=5)]
DisplayTime = Annotated[float, Field(gt=0, le=300)]


class Signals(Settings):
    pause_seconds: Positive
    idle_seconds: Positive
    switch_seconds: Positive
    steady_seconds: Positive


class Urgency(Settings):
    low_below: UnitScore
    critical_at: UnitScore


class Score(Settings):
    base: UnitScore
    typing: UnitScore
    focus: UnitScore
    protected: UnitScore
    mood: UnitScore
    hurt: UnitScore
    recent_speech: UnitScore
    hourly_speech: UnitScore
    learned: UnitScore
    recent_speech_seconds: Positive
    hourly_reference: Positive
    thresholds: Annotated[list[UnitScore], Field(min_length=3, max_length=3)]


class Queue(Settings):
    limit: Annotated[int, Field(gt=0)]
    ttl_seconds: Positive


class Learning(Settings):
    accept_prior: Positive
    reject_prior: Positive


class Cooldown(Settings):
    base_seconds: Positive
    min_seconds: Positive
    max_seconds: Positive
    snooze_seconds: Positive
    accepted: Annotated[float, Field(gt=0, lt=1)]
    ignored: Annotated[float, Field(gt=1)]
    dismissed: Annotated[float, Field(gt=1)]
    snoozed: Positive


class EtiquetteSettings(Settings):
    signals: Signals
    urgency: Urgency
    score: Score
    matrix: dict[State, Tiers]
    queue: Queue
    learning: Learning
    cooldown: Cooldown
    display_seconds: Annotated[list[DisplayTime], Field(min_length=3, max_length=3)]
    peek_characters: Annotated[int, Field(ge=2, le=4000)]
    feedback_grace_seconds: Positive
    status_interval_seconds: Positive

    @model_validator(mode='after')
    def coherent_ranges(self):
        if set(self.matrix) != {'available', 'focused', 'typing', 'protected', 'sleep'}:
            raise ValueError('Supply every owner state in the interruption matrix.')
        if not self.urgency.low_below < self.urgency.critical_at or self.score.thresholds != sorted(self.score.thresholds):
            raise ValueError('Order the urgency and escalation thresholds from lowest to highest.')
        if not self.cooldown.min_seconds <= self.cooldown.base_seconds <= self.cooldown.max_seconds:
            raise ValueError('The starting cooldown must be between the minimum and maximum.')
        if self.signals.pause_seconds > self.signals.idle_seconds:
            raise ValueError('Input pause must be shorter than or equal to an idle break.')
        return self


def load_settings(path: str | Path | None = None) -> EtiquetteSettings:
    defaults = _read(DEFAULT_PATH)
    override = path if path is not None else os.getenv('FRIDAY_ETIQUETTE_CONFIG')
    return EtiquetteSettings.model_validate(_merge(defaults, _read(Path(override).expanduser().resolve())) if override else defaults)
