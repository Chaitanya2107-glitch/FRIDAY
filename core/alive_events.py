"""Typed, metadata-only payloads for the local replay log."""
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import ConfigDict, Field
from pydantic.dataclasses import dataclass

PAYLOAD = ConfigDict(extra='forbid', strict=True, allow_inf_nan=False)
Identifier = Annotated[str, Field(pattern=r'^[a-z][a-z0-9_.-]{0,63}$')]
UnitScore = Annotated[float, Field(ge=0, le=1)]
Count = Annotated[int, Field(ge=0)]
PositiveId = Annotated[int, Field(gt=0)]
Activity = Literal['study', 'coding', 'entertainment', 'social', 'games', 'communication', 'system', 'other']
OwnerMood = Literal['neutral', 'positive', 'low', 'tense', 'tired']
Metric = Literal['stress', 'load', 'flow', 'stuck', 'bored', 'receptive']


class EventName(StrEnum):
    OWNER_MESSAGE = 'owner.message'
    OWNER_TYPING_BURST = 'owner.typing_burst'
    OWNER_SIGNAL = 'owner.signal'
    APP_SWITCHED = 'app.switched'
    TASK_COMPLETED = 'task.completed'
    OWNER_MOOD_CHANGED = 'owner.mood_changed'
    MOMENT_PROPOSED = 'moment.proposed'
    MOMENT_SPOKEN = 'moment.spoken'


class Sensor(StrEnum):
    OWNER_MESSAGE = 'owner_message'
    TYPING = 'typing'
    ACTIVITY = 'activity'
    TASK = 'task'
    AFFECT = 'affect'


@dataclass(frozen=True, config=PAYLOAD)
class OwnerMessage:
    characters: Count


@dataclass(frozen=True, config=PAYLOAD)
class TypingBurst:
    key_count: Count
    duration_seconds: Annotated[float, Field(ge=0)]


@dataclass(frozen=True, config=PAYLOAD)
class OwnerSignal:
    metric: Metric
    value: UnitScore | None


@dataclass(frozen=True, config=PAYLOAD)
class AppSwitched:
    category: Activity | None


@dataclass(frozen=True, config=PAYLOAD)
class TaskCompleted:
    count: PositiveId = 1


@dataclass(frozen=True, config=PAYLOAD)
class MoodChanged:
    mood: OwnerMood | None


@dataclass(frozen=True, config=PAYLOAD)
class MomentProposed:
    feature: Identifier
    urgency: UnitScore
    intimacy_level: Count
    mood_tags: tuple[OwnerMood, ...]
    cooldown_key: Identifier
    output_kind: Literal['text', 'notice']
    output_digest: Annotated[str, Field(pattern=r'^[0-9a-f]{64}$')]


@dataclass(frozen=True, config=PAYLOAD)
class MomentSpoken:
    proposal_id: PositiveId
    speech_id: PositiveId
    feature: Identifier


SCHEMAS = {
    EventName.OWNER_MESSAGE: (OwnerMessage, Sensor.OWNER_MESSAGE),
    EventName.OWNER_TYPING_BURST: (TypingBurst, Sensor.TYPING),
    EventName.OWNER_SIGNAL: (OwnerSignal, Sensor.AFFECT),
    EventName.APP_SWITCHED: (AppSwitched, Sensor.ACTIVITY),
    EventName.TASK_COMPLETED: (TaskCompleted, Sensor.TASK),
    EventName.OWNER_MOOD_CHANGED: (MoodChanged, Sensor.AFFECT),
    EventName.MOMENT_PROPOSED: (MomentProposed, None),
    EventName.MOMENT_SPOKEN: (MomentSpoken, None),
}
