"""Validated defaults and optional JSON overrides for the offline foundation."""
import json
import os
from datetime import datetime
from pathlib import Path
from string import Formatter
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from core.alive_events import TELL_DIMENSIONS, UnitScore

DEFAULT_PATH = Path(__file__).resolve().parents[1] / 'config' / 'alive.json'
WallTime = Annotated[str, Field(pattern=r'^(?:[01][0-9]|2[0-3]):[0-5][0-9]$')]


class Settings(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, frozen=True, allow_inf_nan=False)


class Sensors(Settings):
    activity: bool
    affect: bool
    owner_message: bool
    task: bool
    typing: bool
    mood_feedback: bool = False
    mood_weather: bool = False
    residue: bool = False
    bond: bool = False
    bond_mentions: bool = False
    etiquette: bool = False
    desk_pet: bool = False
    jokes: bool = False
    tells: bool = False
    push: bool = False
    dream: bool = False
    odds: bool = False
    landmarks: bool = False
    body_double: bool = False
    routine: bool = False
    wagers: bool = False
    world_state: bool = False
    milestones: bool = False


class QuietHours(Settings):
    start: WallTime
    end: WallTime

    def contains(self, now: datetime) -> bool:
        local = now.strftime('%H:%M')
        if self.start <= self.end:
            return self.start <= local < self.end
        return local >= self.start or local < self.end


class AlivePreferences(Settings):
    chattiness: UnitScore = 1.
    intimacy: UnitScore = 1.
    quiet_day: bool = False

    def quota(self, limit: int) -> int:
        return 0 if self.quiet_day else round(limit * self.chattiness)

    def chance(self, probability: float) -> float:
        return 0. if self.quiet_day else probability * self.chattiness


class PolicySettings(AlivePreferences):
    daily_limit: Annotated[int, Field(ge=0)]
    cooldown_seconds: Annotated[float, Field(ge=0)]
    quiet_hours: QuietHours | None
    game_notice_urgency: UnitScore = .2

    @property
    def preferences(self) -> AlivePreferences:
        return AlivePreferences(chattiness=self.chattiness, intimacy=self.intimacy, quiet_day=self.quiet_day)


class OwnerSettings(Settings):
    signal_ttl_seconds: Annotated[float, Field(gt=0)]
    tell_ttl_seconds: Annotated[float, Field(gt=0)] = 75.


class DemoSettings(Settings):
    enabled: bool
    interval_minutes: Annotated[float, Field(gt=0)]


Seconds = Annotated[float, Field(gt=0)]
Percent = Annotated[float, Field(ge=0, le=100)]


class DeskPetSettings(Settings):
    enabled: bool
    cursor_follow: bool
    cursor_hz: Annotated[float, Field(ge=1, le=20)]
    sample_seconds: Seconds
    hardware_seconds: Seconds
    report_seconds: Seconds
    idle_seconds: Seconds
    cpu_percent: Percent
    cpu_hold_seconds: Seconds
    temperature_c: Annotated[float, Field(ge=0, le=150)]
    ram_percent: Percent
    battery_low: Percent
    battery_recover: Percent
    cue_seconds: Seconds
    cue_cooldown_seconds: Seconds
    signal_ttl_seconds: Seconds
    demo_step_seconds: Seconds

    @model_validator(mode='after')
    def coherent_intervals(self):
        if self.battery_recover <= self.battery_low:
            raise ValueError('Set battery recovery above the low battery threshold.')
        if min(self.hardware_seconds, self.report_seconds, self.cpu_hold_seconds) < self.sample_seconds:
            raise ValueError('Hardware, report and CPU hold intervals must cover at least one sample.')
        return self


class JokeSettings(Settings):
    daily_limit: Annotated[int, Field(ge=0)]
    repeat_count: Annotated[int, Field(ge=2)]
    repeat_window_days: Seconds
    max_label_characters: Annotated[int, Field(ge=8, le=120)]
    signal_seconds: Seconds
    quick_positive_seconds: Seconds
    tick_seconds: Seconds
    min_gap_hours: Annotated[float, Field(ge=0)]
    half_life_days: Seconds
    retire_below: Annotated[float, Field(gt=0, lt=1)]
    success_boost: Annotated[float, Field(gt=0, le=1)]
    ignore_penalty: Annotated[float, Field(gt=0, le=1)]
    resurrection_days: Seconds
    resurrection_chance: Annotated[float, Field(ge=0, le=1)]
    mutate_after: Annotated[int, Field(gt=0)]
    match_score: Annotated[float, Field(gt=0)]
    weights: dict[Literal['project', 'app', 'hour', 'emotion', 'word'], Annotated[float, Field(ge=0)]]
    urgency: Annotated[float, Field(ge=0, le=1)]
    formal_voice_at: Annotated[float, Field(ge=0, le=1)]


class TellSettings(Settings):
    window_seconds: Seconds
    min_inputs: Annotated[int, Field(gt=0)]
    burst_gap_seconds: Seconds
    mouse_sample_seconds: Seconds
    mouse_gap_seconds: Seconds
    foreground_poll_seconds: Seconds
    foreground_lease_seconds: Seconds
    badge_lease_seconds: Seconds
    hook_stop_seconds: Seconds
    retention_days: Annotated[int, Field(gt=0)]
    baseline_min_windows: Annotated[int, Field(ge=2)]
    baseline_alpha: Annotated[float, Field(gt=0, lt=1)]
    baseline_floors: Annotated[list[Seconds], Field(min_length=TELL_DIMENSIONS, max_length=TELL_DIMENSIONS)]
    z_clip: Seconds
    clusters: Annotated[int, Field(ge=2, le=12)]
    fit_min_windows: Annotated[int, Field(ge=2)]
    fit_max_windows: Annotated[int, Field(ge=2)]
    cluster_min_windows: Annotated[int, Field(ge=2)]
    fit_iterations: Annotated[int, Field(gt=0)]
    fit_restarts: Annotated[int, Field(gt=0)]
    seed: Annotated[int, Field(ge=0, le=2**32 - 1)]
    nightly_hour: Annotated[int, Field(ge=0, le=23)]
    identity_radius: Seconds
    radius_floor: Seconds
    radius_quantile: Annotated[float, Field(gt=0, le=1)]
    min_confidence: Annotated[float, Field(gt=0, le=1)]
    ambiguity_scale: Seconds
    description_terms: Annotated[int, Field(ge=1, le=TELL_DIMENSIONS)]
    description_z: Seconds

    @model_validator(mode='after')
    def consistent_windows(self):
        if not self.foreground_poll_seconds < self.foreground_lease_seconds <= self.window_seconds:
            raise ValueError('Foreground permissions must last between a poll and a feature window.')
        if self.mouse_sample_seconds >= self.mouse_gap_seconds:
            raise ValueError('Set mouse sampling faster than the movement gap.')
        if self.fit_max_windows < max(self.fit_min_windows, self.cluster_min_windows * self.clusters):
            raise ValueError('Allow enough training windows for the configured clusters.')
        return self


PushArm = Literal['humour', 'countdown', 'dare', 'soft_question', 'evidence', 'encouragement', 'bet_hook', 'silence']
PushLine = Annotated[str, Field(min_length=1, max_length=300, pattern=r'\S')]


class PushSettings(Settings):
    reward_minutes: Seconds
    presentation_seconds: Seconds
    tick_seconds: Seconds
    decay_half_life_days: Seconds
    prior_alpha: Seconds
    prior_beta: Seconds
    context_min_samples: Seconds
    acknowledgement_reward: Annotated[float, Field(gt=0, lt=1)]
    dismiss_weight: Annotated[float, Field(ge=1)]
    deadline_close_minutes: Seconds
    deadline_soon_minutes: Seconds
    owner_state_min: UnitScore
    urgency: UnitScore
    countdown_minutes: Annotated[int, Field(gt=0)]
    templates: dict[PushArm, list[PushLine]]

    @model_validator(mode='after')
    def useful_templates(self):
        from typing import get_args

        if self.deadline_close_minutes >= self.deadline_soon_minutes:
            raise ValueError('Set the close deadline bucket below the soon bucket.')
        if self.templates.keys() != set(get_args(PushArm)) or self.templates['silence']:
            raise ValueError('Configure all push arms and leave the silence template list empty.')
        for arm, lines in self.templates.items():
            if arm != 'silence' and not lines:
                raise ValueError('Supply templates for every spoken push arm.')
            for line in lines:
                fields = set()
                for _, name, format_spec, conversion in Formatter().parse(line):
                    if name is not None:
                        if name not in {'target', 'goal', 'minutes', 'fact'} or format_spec or conversion:
                            raise ValueError('Push templates support target, goal, minutes and fact slots.')
                        fields.add(name)
                if ('fact' in fields) != (arm == 'evidence'):
                    raise ValueError('Every evidence template must include the verified fact slot.')
        return self


DreamTone = Literal['anxious', 'cosy', 'silly', 'lonely']
DreamWords = Annotated[list[PushLine], Field(min_length=1)]


class DreamSettings(Settings):
    night_end_hour: Annotated[int, Field(ge=1, le=23)]
    morning_end_hour: Annotated[int, Field(ge=1, le=24)]
    idle_seconds: Seconds
    check_seconds: Seconds
    sqlite_timeout_seconds: Seconds
    backup_keep_days: Annotated[int, Field(gt=0)]
    history_limit: Annotated[int, Field(gt=0)]
    delivery_gap_days: Annotated[int, Field(gt=0)]
    delivery_probability: UnitScore
    urgency: UnitScore
    personal_bond_tier: Annotated[int, Field(gt=0)]
    ingredient_limit: Annotated[int, Field(ge=3, le=5)]
    candidate_count: Annotated[int, Field(ge=2, le=3)]
    recency_floor: UnitScore
    emotion_window_minutes: Seconds
    max_characters: Annotated[int, Field(ge=1, le=600)]
    weirdness_limit: UnitScore
    sensitive_terms: list[PushLine]
    roles: DreamWords
    subjects: DreamWords
    settings: dict[DreamTone, DreamWords]
    verbs: dict[PushLine, UnitScore]
    metaphors: dict[PushLine, UnitScore]
    endings: dict[DreamTone, DreamWords]

    @model_validator(mode='after')
    def complete_grammar(self):
        from typing import get_args

        if self.night_end_hour >= self.morning_end_hour:
            raise ValueError('End the night window before the morning cutoff.')
        tones = set(get_args(DreamTone))
        if not self.verbs or not self.metaphors or self.settings.keys() != tones or self.endings.keys() != tones:
            raise ValueError('Supply Dream verbs, metaphors, and settings and endings for all four tones.')
        return self


OddsType = Literal['assignment', 'lab report', 'coding', 'reading', 'revision']
OddsUnit = Literal['task', 'pages', 'problems', 'questions']
OddsWork = Literal['study', 'coding', 'other']
PriorRate = Annotated[float, Field(ge=0.000001, le=1_000_000)]


class OddsSettings(Settings):
    samples: Annotated[int, Field(ge=100, le=100_000)]
    horizon_days: Annotated[int, Field(ge=1, le=90)]
    scan_seconds: Seconds
    sample_seconds: Seconds
    sample_gap_seconds: Seconds
    idle_seconds: Seconds
    lookback_days: Annotated[int, Field(ge=1, le=90)]
    focus_prior: Annotated[float, Field(gt=0, le=1)]
    focus_prior_hours: Seconds
    focus_log_sigma: Annotated[float, Field(gt=0, le=3)]
    work_categories: Annotated[list[OddsWork], Field(min_length=1)]
    min_training_minutes: Seconds
    unconfirmed_remaining: Annotated[float, Field(gt=0, le=1)]
    prior_weight: Seconds
    cold_log_sigma: Annotated[float, Field(gt=0, le=3)]
    learned_log_floor: Annotated[float, Field(gt=0, le=3)]
    prior_medians: dict[OddsType, dict[OddsUnit, PriorRate]]
    sleep: QuietHours
    gaming_minutes: Seconds
    delay_minutes: Seconds
    sleep_change_minutes: Seconds
    proactive: bool
    alert_threshold: Annotated[float, Field(gt=0, lt=1)]
    alert_hours: Seconds
    watch_limit: Annotated[int, Field(ge=1, le=100)]
    urgency: UnitScore
    retention_days: Annotated[int, Field(ge=1)]

    @model_validator(mode='after')
    def consistent(self):
        from typing import get_args

        types, units = set(get_args(OddsType)), set(get_args(OddsUnit))
        if set(self.prior_medians) != types or any(set(row) != units for row in self.prior_medians.values()):
            raise ValueError('Set an Odds velocity prior for each type and unit.')
        if not self.learned_log_floor < self.cold_log_sigma or self.sample_gap_seconds < self.sample_seconds:
            raise ValueError('Check the Odds variance floor and focus sample gap.')
        if self.sleep.start <= self.sleep.end:
            raise ValueError('Set an Odds sleeping window that crosses midnight.')
        start = int(self.sleep.start[:2]) * 60 + int(self.sleep.start[3:])
        end = int(self.sleep.end[:2]) * 60 + int(self.sleep.end[3:])
        if self.sleep_change_minutes >= 1440 - start + end:
            raise ValueError('The Odds sleep comparison must leave a protected sleep interval.')
        return self


LandmarkTag = Literal['exam', 'deadline', 'fight', 'win', 'trip', 'breakdown', 'launch', 'late_night', 'apology',
                      'milestone', 'health', 'personal']


class LandmarkSettings(Settings):
    idle_gap_seconds: Seconds
    tick_seconds: Seconds
    source_days: Annotated[int, Field(ge=1, le=90)]
    attention_hours: Seconds
    emotion_window_seconds: Seconds
    deviation_scale: Seconds
    focus_minutes: Seconds
    repeat_mentions: Annotated[int, Field(ge=1)]
    entity_limit: Annotated[int, Field(ge=1, le=16)]
    excerpt_characters: Annotated[int, Field(ge=20, le=300)]
    title_characters: Annotated[int, Field(ge=20, le=150)]
    snapshot_limit: Annotated[int, Field(ge=1, le=8)]
    episode_threshold: UnitScore
    importance_floor: UnitScore
    outcome_floor: UnitScore
    exam_stakes: UnitScore
    deadline_stakes: UnitScore
    salience_weights: dict[Literal['emotion', 'time', 'stakes', 'repetition', 'entities', 'deviation', 'bond', 'important'], UnitScore]
    lookahead_days: Annotated[int, Field(ge=1, le=30)]
    recall_age_hours: Annotated[float, Field(ge=0)]
    recall_gap_hours: Seconds
    recall_retry_seconds: Seconds
    recency_half_life_days: Seconds
    recall_threshold: UnitScore
    emotion_recall_similarity: UnitScore
    emotion_recall_span: Annotated[float, Field(gt=0, le=2)]
    recall_weights: dict[Literal['tags', 'entities', 'recency', 'salience', 'emotion'], UnitScore]
    top_k: Annotated[int, Field(ge=1, le=12)]
    history_limit: Annotated[int, Field(ge=1, le=200)]
    personal_tier: Annotated[int, Field(ge=1)]
    urgency: UnitScore
    late_night: QuietHours
    tags: dict[LandmarkTag, list[PushLine]]
    importance_phrases: DreamWords
    sensitive_tags: list[LandmarkTag]
    allowed_sensitive_tags: list[LandmarkTag]
    excluded_terms: list[PushLine]
    neutral_template: PushLine
    personal_template: PushLine

    @model_validator(mode='after')
    def complete_rules(self):
        from typing import get_args

        if self.tags.keys() != set(get_args(LandmarkTag)) or self.title_characters > self.excerpt_characters:
            raise ValueError('Configure each landmark tag and a title shorter than the excerpt limit.')
        fields = type(self).model_fields
        for name in ('salience_weights', 'recall_weights'):
            keys = get_args(fields[name].annotation)[0]
            weights = getattr(self, name)
            if weights.keys() != set(get_args(keys)) or not sum(weights.values()):
                raise ValueError(f'Configure every Landmark {name} weight, including a positive weight.')
        if not set(self.allowed_sensitive_tags) <= set(self.sensitive_tags):
            raise ValueError('Allowed landmark sensitive tags must also be classified as sensitive.')
        for template in (self.neutral_template, self.personal_template):
            for _, name, spec, conversion in Formatter().parse(template):
                if name is not None and (name not in {'tag', 'date', 'title'} or spec or conversion):
                    raise ValueError('Landmark templates support tag, date and title slots.')
        if any(name == 'title' for _, name, _, _ in Formatter().parse(self.neutral_template)):
            raise ValueError('Only the personal Landmark template can quote a title.')
        return self


BodyDoubleCue = Literal['start', 'break', 'stall', 'finish', 'offer']
DeskTask = Annotated[str, Field(min_length=1, max_length=48, pattern=r'^\S[^\r\n\t]*$')]


class BodyDoubleSettings(Settings):
    focus_minutes: Seconds
    break_minutes: Seconds
    idle_seconds: Seconds
    stall_seconds: Seconds
    sleepy_idle_seconds: Seconds
    sample_seconds: Seconds
    max_sample_gap_seconds: Seconds
    checkpoint_seconds: Seconds
    minimum_completion_seconds: Seconds
    celebration_seconds: Seconds
    offer_late_night: bool
    night: QuietHours
    minimum_offer_minutes: Seconds
    offer_delay_seconds: Seconds
    offer_timeout_seconds: Seconds
    tasks: Annotated[list[DeskTask], Field(min_length=1, max_length=16)]
    lines: dict[BodyDoubleCue, PushLine]
    urgency: UnitScore

    @model_validator(mode='after')
    def check_timing(self):
        if self.max_sample_gap_seconds < self.sample_seconds or self.offer_timeout_seconds <= self.offer_delay_seconds:
            raise ValueError('Allow for scheduled samples and for the Body Double offer delay.')
        if set(self.lines) != {'start', 'break', 'stall', 'finish', 'offer'}:
            raise ValueError('Configure each Body Double line.')
        return self


class AliveSettings(Settings):
    sensors: Sensors
    policy: PolicySettings
    owner: OwnerSettings
    demo: DemoSettings
    desk_pet: DeskPetSettings
    jokes: JokeSettings
    tells: TellSettings
    push: PushSettings
    dream: DreamSettings
    odds: OddsSettings
    landmarks: LandmarkSettings
    body_double: BodyDoubleSettings

    @property
    def foundation_sensors(self) -> Sensors:
        return self.sensors.model_copy(update={'desk_pet': self.desk_pet.enabled})


def _read(path: Path) -> dict:
    data = json.loads(path.read_text(encoding='utf-8-sig'))
    if not isinstance(data, dict):
        raise ValueError('FRIDAY alive configuration must be a JSON object.')
    data.pop('_comments', None)
    return data


def _merge(defaults: dict, overrides: dict) -> dict:
    result = defaults.copy()
    for key, value in overrides.items():
        base = result.get(key)
        result[key] = _merge(base, value) if isinstance(base, dict) and isinstance(value, dict) else value
    return result


def load_settings(path: str | Path | None = None) -> AliveSettings:
    defaults = _read(DEFAULT_PATH)
    override = path if path is not None else os.getenv('FRIDAY_ALIVE_CONFIG')
    if override:
        defaults = _merge(defaults, _read(Path(override).expanduser().resolve()))
    return AliveSettings.model_validate(defaults)
