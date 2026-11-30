"""Validated defaults and optional JSON overrides for the offline foundation."""
import json
import os
from datetime import datetime
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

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


class QuietHours(Settings):
    start: WallTime
    end: WallTime

    def contains(self, now: datetime) -> bool:
        local = now.strftime('%H:%M')
        if self.start <= self.end:
            return self.start <= local < self.end
        return local >= self.start or local < self.end


class PolicySettings(Settings):
    daily_limit: Annotated[int, Field(ge=0)]
    cooldown_seconds: Annotated[float, Field(ge=0)]
    quiet_hours: QuietHours | None


class OwnerSettings(Settings):
    signal_ttl_seconds: Annotated[float, Field(gt=0)]


class DemoSettings(Settings):
    enabled: bool
    interval_minutes: Annotated[float, Field(gt=0)]


class AliveSettings(Settings):
    sensors: Sensors
    policy: PolicySettings
    owner: OwnerSettings
    demo: DemoSettings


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
