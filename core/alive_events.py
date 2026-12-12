"""Typed, metadata-only payloads for the local replay log."""
from enum import StrEnum
from typing import Annotated, Literal, get_args

from pydantic import ConfigDict, Field
from pydantic.dataclasses import dataclass

PAYLOAD = ConfigDict(extra='forbid', strict=True, allow_inf_nan=False)
Identifier = Annotated[str, Field(pattern=r'^[a-z][a-z0-9_.-]{0,63}$')]
UnitScore = Annotated[float, Field(ge=0, le=1)]
Count = Annotated[int, Field(ge=0)]
PositiveId = Annotated[int, Field(gt=0)]
PresentationLevel = Literal[1, 2, 3]
InterruptionOutcome = Literal['accepted', 'ignored', 'dismissed', 'snoozed']
PetPose = Literal['idle', 'nap', 'perk', 'strain', 'droop', 'wake', 'tilt']
PetDisplay = Literal['unknown', 'on', 'dim', 'off', 'locked']
PetTrigger = Literal['ambient', 'display', 'idle', 'download', 'cpu', 'temperature', 'ram',
                     'battery', 'unlock', 'app', 'headphones', 'demo']
ReadPercent = Annotated[float, Field(ge=0, le=100)]
AgeSeconds = Annotated[float, Field(ge=0)]
Activity = Literal['study', 'coding', 'entertainment', 'social', 'games', 'communication', 'system', 'other']
OwnerMood = Literal['neutral', 'positive', 'low', 'tense', 'tired']
Metric = Literal['stress', 'load', 'flow', 'stuck', 'bored', 'receptive']
BondCue = Literal['presence', 'help_accepted', 'laughter', 'thanks', 'milestone', 'boundary']
BondBehaviour = Literal['pet_names', 'nicknames', 'teasing_procrastination', 'unprompted_checkins', 'late_night_concern',
                        'opinions', 'inside_jokes', 'wagers']
TellLabel = Literal['flow', 'stuck', 'tired', 'frustrated', 'bored', 'distracted']
TELL_LABELS: tuple[TellLabel, ...] = get_args(TellLabel)
TELL_FEATURES = (
    'key_mean', 'key_variance', 'burst_length', 'correction_ratio', 'typing_speed', 'pause_mean', 'pause_max',
    'mouse_speed', 'mouse_jitter', 'click_rate', 'app_switch_count', 'switch_entropy', 'window_dwell', 'scroll_rate',
)
TELL_DIMENSIONS = len(TELL_FEATURES)
TellVector = Annotated[tuple[float, ...], Field(min_length=TELL_DIMENSIONS, max_length=TELL_DIMENSIONS)]


class EventName(StrEnum):
    OWNER_MESSAGE = 'owner.message'
    OWNER_TYPING_BURST = 'owner.typing_burst'
    OWNER_SIGNAL = 'owner.signal'
    OWNER_TELL = 'owner.tell'
    APP_SWITCHED = 'app.switched'
    TASK_COMPLETED = 'task.completed'
    OWNER_MOOD_CHANGED = 'owner.mood_changed'
    SUGGESTION_FEEDBACK = 'suggestion.feedback'
    RESIDUE_CHANGED = 'residue.changed'
    BOND_INPUT = 'bond.input'
    BOND_TIER_UP = 'bond.tier_up'
    MOMENT_PROPOSED = 'moment.proposed'
    MOMENT_SPOKEN = 'moment.spoken'
    MOMENT_PRESENTED = 'moment.presented'
    MOMENT_FEEDBACK = 'moment.feedback'
    DESK_PET_DOWNLOAD = 'desk_pet.download_completed'
    DESK_PET_STATE = 'desk_pet.state'
    JOKE_OBSERVED = 'joke.observed'
    PUSH_FEEDBACK = 'push.feedback'
    PUSH_REWARDED = 'push.rewarded'
    DREAM_COMPLETED = 'dream.completed'
    ODDS_FORECAST = 'odds.forecast'
    ODDS_OUTCOMES = 'odds.outcomes'
    LANDMARK_SAVED = 'landmark.saved'
    BODY_DOUBLE_COMPLETED = 'body_double.completed'


class Sensor(StrEnum):
    OWNER_MESSAGE = 'owner_message'
    TYPING = 'typing'
    ACTIVITY = 'activity'
    TASK = 'task'
    AFFECT = 'affect'
    MOOD_FEEDBACK = 'mood_feedback'
    MOOD_WEATHER = 'mood_weather'
    RESIDUE = 'residue'
    BOND = 'bond'
    BOND_MENTIONS = 'bond_mentions'
    ETIQUETTE = 'etiquette'
    DESK_PET = 'desk_pet'
    JOKES = 'jokes'
    TELLS = 'tells'
    PUSH = 'push'
    DREAM = 'dream'
    ODDS = 'odds'
    LANDMARKS = 'landmarks'
    BODY_DOUBLE = 'body_double'
    ROUTINE = 'routine'
    WAGERS = 'wagers'
    WORLD_STATE = 'world_state'
    MILESTONES = 'milestones'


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
class OwnerTell:
    id: Count  # Zero clears the current classification.
    confidence: UnitScore
    features_summary: TellVector  # Standardized aggregates in TELL_FEATURES order.
    label_code: Annotated[int, Field(ge=0, le=len(TELL_LABELS))] = 0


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
class SuggestionFeedback:
    accepted: bool


@dataclass(frozen=True, config=PAYLOAD)
class ResidueChanged:
    decision_id: PositiveId
    valence: Annotated[float, Field(ge=-1, le=1)]
    hurt: UnitScore
    quiet: bool


@dataclass(frozen=True, config=PAYLOAD)
class BondInput:
    cues: tuple[BondCue, ...]


@dataclass(frozen=True, config=PAYLOAD)
class BondTierUp:
    previous: Count
    tier: PositiveId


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


@dataclass(frozen=True, config=PAYLOAD)
class MomentPresented:
    proposal_id: PositiveId
    level: PresentationLevel


@dataclass(frozen=True, config=PAYLOAD)
class MomentFeedback:
    proposal_id: PositiveId
    level: PresentationLevel
    outcome: InterruptionOutcome


@dataclass(frozen=True, config=PAYLOAD)
class DeskPetDownload:
    count: PositiveId


@dataclass(frozen=True, config=PAYLOAD)
class DeskPetState:
    pose: PetPose
    trigger: PetTrigger
    display: PetDisplay
    idle_seconds: AgeSeconds | None
    cpu_percent: ReadPercent | None
    cpu_high_seconds: AgeSeconds
    temperature_c: Annotated[float, Field(ge=0, le=150)] | None
    ram_percent: ReadPercent | None
    battery_percent: ReadPercent | None
    plugged: bool | None
    charging: bool | None
    headphones: bool | None
    downloads: Count
    app_switched: bool


@dataclass(frozen=True, config=PAYLOAD)
class JokeObserved:
    fingerprint: Annotated[str, Field(pattern=r'^(?:[0-9a-f]{64})?$')]
    reaction: Literal['liked', 'positive', 'ignored', 'disliked']
    mishap: bool


@dataclass(frozen=True, config=PAYLOAD)
class PushFeedback:
    trial_id: PositiveId
    code: Literal[0, 1, 2, 3]  # Shown, target progress, acknowledgement, dismissal.


@dataclass(frozen=True, config=PAYLOAD)
class PushRewarded:
    trial_id: PositiveId
    reward: Annotated[float, Field(ge=-1, le=1)]


@dataclass(frozen=True, config=PAYLOAD)
class DreamCompleted:
    day: PositiveId
    ingredients: Count
    backups: Count
    removed: Count


@dataclass(frozen=True, config=PAYLOAD)
class OddsForecasted:
    task: PositiveId
    probability: UnitScore
    automatic: bool


@dataclass(frozen=True, config=PAYLOAD)
class OddsOutcomes:
    resolved: PositiveId
    on_time: Count


@dataclass(frozen=True, config=PAYLOAD)
class LandmarkSaved:
    id: PositiveId
    salience: UnitScore


@dataclass(frozen=True, config=PAYLOAD)
class BodyDoubleCompleted:
    focus_seconds: Annotated[float, Field(gt=0)]


SCHEMAS = {
    EventName.BODY_DOUBLE_COMPLETED: (BodyDoubleCompleted, Sensor.BODY_DOUBLE),
    EventName.LANDMARK_SAVED: (LandmarkSaved, Sensor.LANDMARKS),
    EventName.ODDS_FORECAST: (OddsForecasted, Sensor.ODDS),
    EventName.ODDS_OUTCOMES: (OddsOutcomes, Sensor.ODDS),
    EventName.DREAM_COMPLETED: (DreamCompleted, Sensor.DREAM),
    EventName.PUSH_FEEDBACK: (PushFeedback, Sensor.PUSH),
    EventName.PUSH_REWARDED: (PushRewarded, Sensor.PUSH),
    EventName.JOKE_OBSERVED: (JokeObserved, Sensor.JOKES),
    EventName.OWNER_MESSAGE: (OwnerMessage, Sensor.OWNER_MESSAGE),
    EventName.OWNER_TYPING_BURST: (TypingBurst, Sensor.TYPING),
    EventName.OWNER_SIGNAL: (OwnerSignal, Sensor.AFFECT),
    EventName.OWNER_TELL: (OwnerTell, Sensor.TELLS),
    EventName.APP_SWITCHED: (AppSwitched, Sensor.ACTIVITY),
    EventName.TASK_COMPLETED: (TaskCompleted, Sensor.TASK),
    EventName.OWNER_MOOD_CHANGED: (MoodChanged, Sensor.AFFECT),
    EventName.SUGGESTION_FEEDBACK: (SuggestionFeedback, Sensor.MOOD_FEEDBACK),
    EventName.RESIDUE_CHANGED: (ResidueChanged, Sensor.RESIDUE),
    EventName.BOND_INPUT: (BondInput, Sensor.BOND),
    EventName.BOND_TIER_UP: (BondTierUp, Sensor.BOND),
    EventName.MOMENT_PROPOSED: (MomentProposed, None),
    EventName.MOMENT_SPOKEN: (MomentSpoken, None),
    EventName.MOMENT_PRESENTED: (MomentPresented, Sensor.ETIQUETTE),
    EventName.MOMENT_FEEDBACK: (MomentFeedback, Sensor.ETIQUETTE),
    EventName.DESK_PET_DOWNLOAD: (DeskPetDownload, Sensor.DESK_PET),
    EventName.DESK_PET_STATE: (DeskPetState, Sensor.DESK_PET),
}
