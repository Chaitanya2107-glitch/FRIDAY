"""Offline velocity fit and calendar-aware Monte Carlo finish estimates."""
from datetime import datetime, time, timedelta
from dataclasses import dataclass
from math import ceil, exp, expm1, log, sqrt

import numpy as np

from core.alive_config import OddsSettings, OddsType, OddsUnit
from services.mind.coaching_metrics import seconds, union

HOUR = 3600
MINUTE = 60


@dataclass(frozen=True)
class Velocity:
    log_mean: float
    log_std: float
    observations: int

    @property
    def mean(self) -> float:
        return exp(self.log_mean + self.log_std**2 / 2)

    @property
    def variance(self) -> float:
        return expm1(self.log_std**2) * self.mean**2


def velocity(kind: OddsType, unit: OddsUnit, rates: list[float], cfg: OddsSettings) -> Velocity:
    prior = log(cfg.prior_medians[kind][unit])
    values = np.log(rates)
    weight = cfg.prior_weight
    n = len(values)
    mean = float((weight * prior + values.sum()) / (weight + n))
    variance = (weight * (cfg.cold_log_sigma**2 + (prior - mean)**2) + ((values - mean)**2).sum()) / (weight + n)
    return Velocity(mean, max(cfg.learned_log_floor, sqrt(variance)), n)


@dataclass(frozen=True)
class FocusProfile:
    share: tuple[float, ...]
    hours_seen: tuple[int, ...]


def _local_hour(start: float, now: datetime) -> tuple[float, int]:
    at = datetime.fromtimestamp(start, now.tzinfo)
    offset = at.minute * MINUTE + at.second + at.microsecond / 1_000_000
    return start - offset, at.hour


def focus_profile(rows: list[dict], now: datetime, cfg: OddsSettings) -> FocusProfile:
    """Shrink active-hour work totals toward a prior. Unobserved hours carry no evidence."""
    known, private, work = {}, set(), {}
    for row in rows:
        start, end = row['start'], row['end']
        start_hour, _ = _local_hour(start, now)
        while start_hour < end and start_hour + HOUR <= now.timestamp():
            finish = start_hour + HOUR
            if row['category'] == 'private':
                private.add(start_hour)
            else:
                known[start_hour] = datetime.fromtimestamp(start_hour, now.tzinfo).hour
                if row['category'] in cfg.work_categories:
                    work.setdefault(start_hour, []).append((max(start, start_hour), min(end, finish)))
            start_hour = finish
    totals, counts = [0.] * 24, [0] * 24
    for stamp, hour in known.items():
        if stamp not in private:
            counts[hour] += 1
            totals[hour] += seconds(work.get(stamp, [])) / HOUR
    prior_hours = cfg.focus_prior_hours
    share = tuple((cfg.focus_prior * prior_hours + total) / (prior_hours + count)
                  for total, count in zip(totals, counts, strict=True))
    return FocusProfile(share, tuple(counts))


@dataclass(frozen=True)
class Finish:
    probability: float
    p10: float | None
    p50: float | None
    p90: float | None
    expected: float | None
    after: float
    beyond: float


@dataclass(frozen=True)
class Forecast:
    finish: Finish
    gaming: float
    delay: float
    less_sleep: float
    horizon: float
    free_work_hours: float
    effective_work_hours: float


def horizon(now: datetime, cfg: OddsSettings) -> datetime:
    return now + timedelta(days=cfg.horizon_days)


def sleep_windows(now: datetime, end: datetime, cfg: OddsSettings) -> list[tuple[float, float]]:
    day = now.date() - timedelta(days=1)
    windows = []
    while day <= end.date():
        start = datetime.combine(day, time.fromisoformat(cfg.sleep.start), tzinfo=now.tzinfo)
        wake = datetime.combine(day + timedelta(days=1), time.fromisoformat(cfg.sleep.end), tzinfo=now.tzinfo)
        if wake > now:
            windows.append((start.timestamp(), wake.timestamp()))
        day += timedelta(days=1)
    return windows


def free_windows(start: float, end: float, busy: list[tuple[float, float]]) -> list[tuple[float, float]]:
    free = []
    cursor = start
    for left, right in union(busy):
        if left >= end:
            break
        if cursor < left:
            free.append((cursor, left))
        cursor = max(cursor, right)
    if cursor < end:
        free.append((cursor, end))
    return free


def reserve_first(free: list[tuple[float, float]], duration: float) -> list[tuple[float, float]]:
    rest = []
    for start, end in free:
        blocked = min(duration, end - start)
        duration -= blocked
        if start + blocked < end:
            rest.append((start + blocked, end))
    return rest


def _slots(free, now: datetime, profile: FocusProfile):
    starts, ends, rates = [], [], []
    for start, end in free:
        while start < end:
            stamp, hour = _local_hour(start, now)
            edge = min(stamp + HOUR, end)
            starts.append(start)
            ends.append(edge)
            rates.append(profile.share[hour])
            start = edge
    return np.asarray(starts), np.asarray(ends), np.asarray(rates)


def _finish(required, slots, now: float):
    starts, ends, rates = slots
    durations = (ends - starts) * rates
    capacity = np.cumsum(durations)
    index = np.searchsorted(capacity, required, side='left')
    result = np.full(len(required), np.inf)
    valid = index < len(capacity)
    where = index[valid]
    result[valid] = starts[where] + (required[valid] - (capacity[where] - durations[where])) / rates[where]
    result[required == 0] = now
    return result


def _summarize(results, due: float) -> Finish:
    ordered = np.sort(results)
    finite = np.isfinite(ordered)
    done = float(np.mean(ordered <= due))
    quantiles = [ordered[ceil(q * len(ordered)) - 1] for q in (.1, .5, .9)]
    p10, p50, p90 = (float(stamp) if np.isfinite(stamp) else None for stamp in quantiles)
    return Finish(done, p10, p50, p90, float(ordered.mean()) if finite.all() else None,
                  float(np.mean(finite & (ordered > due))), float(np.mean(~finite)))


def simulate(now: datetime, due: datetime, size: float, remaining: float | None, already_focused: float,
             fit: Velocity, profile: FocusProfile, classes: list[tuple[float, float]], cfg: OddsSettings,
             *, seed: int) -> Forecast:
    end = horizon(now, cfg)
    if due > end:
        raise ValueError(f'Odds covers deadlines within {cfg.horizon_days} days.')
    start, finish, deadline = now.timestamp(), end.timestamp(), due.timestamp()
    rng = np.random.default_rng(seed)
    speeds = rng.lognormal(fit.log_mean, fit.log_std, cfg.samples)
    factor = rng.lognormal(-cfg.focus_log_sigma**2 / 2, cfg.focus_log_sigma, cfg.samples)
    factor = np.minimum(factor, 1 / max(profile.share))  # Productive time cannot exceed wall time.
    if remaining is None:
        total = size / speeds * HOUR
        work = np.maximum(total - already_focused, total * cfg.unconfirmed_remaining)
    else:
        work = remaining / speeds * HOUR
    required = work / factor
    sleep = sleep_windows(now, end, cfg)
    awake = free_windows(start, finish, classes + sleep)
    later = free_windows(start, finish, classes + sleep + [(start, start + cfg.delay_minutes * MINUTE)])
    clipped_sleep = [(sleep[0][0], sleep[0][1] - cfg.sleep_change_minutes * MINUTE), *sleep[1:]] if sleep else []
    gaming = reserve_first(awake, cfg.gaming_minutes * MINUTE)
    shortened = free_windows(start, finish, classes + clipped_sleep)
    base_slots = _slots(awake, now, profile)
    summary = _summarize(_finish(required, base_slots, start), deadline)
    game, wait, less_sleep = (float(np.mean(_finish(required, _slots(windows, now, profile), start) <= deadline))
                              for windows in (gaming, later, shortened))
    left, right, rate = base_slots
    available = np.maximum(0., np.minimum(right, deadline) - left)
    return Forecast(summary, game, wait, less_sleep, finish, float(available.sum() / HOUR),
                    float((available * rate).sum() / HOUR))
