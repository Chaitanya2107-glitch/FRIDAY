"""Local configuration for reply-style learning and permissions."""
import os
from pathlib import Path
from typing import Annotated, Literal

import yaml
from pydantic import Field, model_validator

from core.alive_config import Settings
from core.alive_events import BondBehaviour, Identifier, UnitScore

DEFAULT_PATH = Path(__file__).resolve().parents[2] / 'config' / 'bond.yaml'
Score = Literal['trust', 'familiarity', 'banter_license', 'care_license']
SCORES: tuple[Score, ...] = ('trust', 'familiarity', 'banter_license', 'care_license')
Positive = Annotated[float, Field(gt=0)]
Count = Annotated[int, Field(ge=0)]
PositiveCount = Annotated[int, Field(gt=0)]
Points = Annotated[float, Field(ge=0, le=100)]
Line = Annotated[str, Field(min_length=1, max_length=200, pattern=r'\S')]


class CueWeight(Settings):
    daily_cap: PositiveCount
    points: dict[Score, Points]


class Tier(Settings):
    name: Identifier
    active_days: Count
    minimum: dict[Score, Points]
    roast_level: Annotated[int, Field(ge=0, le=3)]
    behaviours: list[BondBehaviour]


class Label(Settings):
    name: Line
    kind: Literal['person', 'project', 'topic']
    aliases: list[Line] = Field(default_factory=list)


class TierNotice(Settings):
    enabled: bool
    delay_seconds: Annotated[float, Field(ge=0)]
    window_minutes: Positive
    urgency: UnitScore
    line: Line


class Fallback(Settings):
    probability: UnitScore
    cooldown_hours: Positive
    delay_seconds: Annotated[float, Field(ge=0)]
    window_minutes: Positive
    urgency: UnitScore
    line: Line


class BondSettings(Settings):
    weights: dict[Identifier, CueWeight]
    repeat_scale: Annotated[float, Field(ge=0, lt=1)]
    daily_gain: dict[Score, Points]
    freshness_grace_days: Count
    freshness_half_life_days: dict[Literal['familiarity', 'banter_license'], Positive]
    tiers: Annotated[list[Tier], Field(min_length=1)]
    opt_in: dict[BondBehaviour, bool]
    care_minimum: Points
    thanks: list[Line]
    helpful: list[Line]
    laughter: list[Line]
    quick_positive: list[Line]
    quick_positive_seconds: Positive
    boundary: list[Line]
    playback_boundary: list[Line]
    vent_prefixes: list[Line]
    boundary_pause_minutes: Positive
    stress_pause_minutes: Positive
    max_turn_characters: PositiveCount
    labels: dict[Identifier, Label]
    mention_daily_cap: PositiveCount
    mention_minimum: PositiveCount
    tick_seconds: Positive
    event_batch: PositiveCount
    receipt_days: PositiveCount
    tier_notice: TierNotice
    fallback: Fallback

    @model_validator(mode='after')
    def check_tables(self):
        if self.weights.keys() != {'presence', 'consistency', 'help_accepted', 'laughter', 'thanks', 'milestone'}:
            raise ValueError('Configure a weight and cap for each Bond cue.')
        if self.daily_gain.keys() != set(SCORES):
            raise ValueError('Configure a daily cap for every Bond score.')
        base = self.tiers[0]
        if base.active_days or base.roast_level or base.behaviours or any(base.minimum.values()):
            raise ValueError('The standard tier starts with zero requirements and optional permissions.')
        for previous, current in zip(self.tiers, self.tiers[1:]):
            if (current.active_days <= previous.active_days or current.roast_level < previous.roast_level
                    or any(current.minimum.get(key, 0.) < requirement for key, requirement in previous.minimum.items())):
                raise ValueError('Style tiers must have increasing day requirements and nondecreasing score thresholds.')
        return self


def load_settings(path: Path | str | None = None) -> BondSettings:
    selected = path or os.getenv('FRIDAY_BOND_CONFIG') or DEFAULT_PATH
    with Path(selected).expanduser().resolve().open(encoding='utf-8-sig') as source:
        try:
            return BondSettings.model_validate(yaml.safe_load(source))
        except yaml.YAMLError as error:
            raise ValueError('Invalid Bond Ledger YAML.') from error
