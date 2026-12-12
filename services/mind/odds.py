"""Local deadline estimates and optional risk candidates for Moments."""
from __future__ import annotations

import asyncio
import re
import sqlite3
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from core.alive_config import OddsSettings, load_settings
from core.alive_events import Sensor
from core.logger import logger
from core.state_store import StateStore
from services.activity_plugin import approved_foreground
from services.automation.system_control import AutomationError
from services.briefing_context import input_idle_seconds
from services.event_bus import EventBus
from services.mind.cognition import cognition
from services.mind.odds_inputs import DAYS, Work, activity_rows, catalog, class_blocks, measured_target, resolve
from services.mind.odds_model import MINUTE, Forecast, focus_profile, horizon, simulate, velocity
from services.mind.odds_store import TYPES, UNITS, OddsLedger, brier

if TYPE_CHECKING:
    from services.mind.moments import MomentPolicy

FEATURE = 'odds'
LOCAL_ONLY = 'Deadline Odds are available on this computer.'
DISABLED = 'Deadline Odds are off. Enable sensors.odds in the local alive configuration.'
_active: Odds | None = None
_PREFIX = re.compile(r'odds(?:\s+(?:for\s+)?(.*))?', re.I)
_NATURAL = re.compile(r'(?:will|can) i (?:finish|complete|submit) (.+?)'
                      r'(?: on time| before (?:the )?deadline)?', re.I)


def match(text: str) -> str | None:
    raw = text.strip().rstrip('?.!').strip()
    if (m := _PREFIX.fullmatch(raw)) is not None:
        return (m[1] or '').strip()
    if (m := _NATURAL.fullmatch(raw)) is not None:
        return m[1].strip()
    return None


def _local() -> bool:
    from services.automation.intent import remote_request
    from services.remote.context import conversation_only, remote_origin

    return not (remote_request.get() or remote_origin.get() or conversation_only.get())


@dataclass(frozen=True)
class Answer:
    text: str
    card: dict | None = None
    ok: bool = True


def _when(stamp: float | None, now: datetime) -> str | None:
    return datetime.fromtimestamp(stamp, now.tzinfo).strftime('%a %d %b, %H:%M') if stamp is not None else None


def _minutes(value: float) -> str:
    return f'{value / MINUTE:g}h' if value % MINUTE == 0 else f'{value:g} min'


def _format(task: Work, result: Forecast, now: datetime, settings: OddsSettings, observations: int) -> Answer:
    finish = result.finish
    p = finish.probability
    times = {key: _when(getattr(finish, key), now) for key in ('p10', 'p50', 'p90', 'expected')}
    scenarios = [
        (f'+{_minutes(settings.gaming_minutes)} gaming', result.gaming),
        (f'Start in {_minutes(settings.delay_minutes)}', result.delay),
        (f'−{_minutes(settings.sleep_change_minutes)} sleep (time only)', result.less_sleep),
    ]
    estimates = ' / '.join(times[k] or 'past the forecast window' for k in ('p10', 'p50', 'p90'))
    card = {'probability': p, 'after': finish.after, 'beyond': finish.beyond, **times,
            'horizon': _when(result.horizon, now), 'samples': settings.samples,
            'scenarios': [dict(label=label, probability=value, delta=value - p) for label, value in scenarios],
            'basis': f'{result.effective_work_hours:.1f} effective work hours after classes, sleep, and breaks. '
                     + (f'Based on {observations} matched completions.' if observations else 'Uses a broad starting estimate.')
                     + (' Assumes one task of work.' if task.estimated else '')}
    text = (f'{task.title} has about a {p:.0%} chance by {_when(task.due.timestamp(), now)}.\n'
            f'Finish p10 / p50 / p90 — {estimates}. '
            + (f'Mean finish {times["expected"]}. ' if times['expected'] else '')
            + '. '.join(f'{label} {value:.0%} ({(value-p)*100:+.0f} pp)' for label, value in scenarios) + '.')
    return Answer(text, card)


class Odds:
    def __init__(self, store: StateStore, bus: EventBus, cfg: OddsSettings, *, policy: MomentPolicy | None = None,
                 tasks=catalog, classes=class_blocks, activity=activity_rows, foreground=approved_foreground,
                 idle=input_idle_seconds):
        self.store, self.policy, self.cfg = store, policy, cfg
        self.ledger = OddsLedger(store, bus, cfg)
        self.tasks, self.classes, self.activity = tasks, classes, activity
        self.foreground, self.idle = foreground, idle
        self.previous: tuple[int, int, float] | None = None
        self.next_scan = float('-inf')

    def _profile(self, now):
        rows = []
        if self.ledger.focus_on():
            try:
                rows = self.activity(now - timedelta(days=self.cfg.lookback_days), now)
            except (OSError, ValueError, sqlite3.Error) as error:
                logger.debug('Odds activity unavailable (%s)', type(error).__name__)
        return focus_profile(rows, now, self.cfg)

    def context(self, now):
        return self._profile(now), self.classes(now, horizon(now, self.cfg))

    def forecast(self, task: Work, now: datetime, context, *, automatic=False) -> tuple[Forecast, int] | None:
        if not self.ledger.enabled() or not _local():
            return None
        profile, classes = context
        focused, rates = self.ledger.training(task)
        fit = velocity(task.kind, task.unit, rates, self.cfg)
        seed = self.ledger.keys(task)[0]
        result = simulate(now, task.due, task.size, task.remaining, focused, fit, profile, classes, self.cfg, seed=seed)
        receipt = {
            'type': TYPES.index(task.kind), 'unit': UNITS.index(task.unit), 'size': task.size,
            'remaining': task.remaining, 'default_size': int(task.estimated), 'focus_seconds': focused,
            'speed_mean': fit.mean, 'speed_variance': fit.variance, 'observations': fit.observations,
            'log_speed': [fit.log_mean, fit.log_std], 'hourly_focus': profile.share, 'hours_observed': profile.hours_seen,
            'sleep': [int(v.split(':')[0]) * MINUTE + int(v.split(':')[1]) for v in (self.cfg.sleep.start, self.cfg.sleep.end)],
            'scheduled_blocks': len(classes), 'draws': self.cfg.samples, 'seed': seed,
            'scenario_minutes': [self.cfg.gaming_minutes, self.cfg.delay_minutes, self.cfg.sleep_change_minutes],
            'focus_log_sigma': self.cfg.focus_log_sigma, 'uncertain_remaining_floor': self.cfg.unconfirmed_remaining,
            'alert_threshold': self.cfg.alert_threshold, **asdict(result),
        }
        return (result, fit.observations) if self.ledger.log(task, now, result.finish.probability, receipt,
                                                             automatic=automatic) else None

    def _calibration(self, now: datetime) -> Answer:
        scored, pending = self.ledger.calibration()
        if not scored:
            return Answer(f'No verified Odds outcomes yet. {pending} deadlines await recorded completion.')
        results = [(r['probability'], r['outcome']) for r in scored]
        by_month = defaultdict(list)
        for row in scored:
            month = datetime.fromtimestamp(row['at'], now.tzinfo).strftime('%Y-%m')
            by_month[month].append((row['probability'], row['outcome']))
        on_time = sum(y for _, y in results)
        headings = [f'Brier score {brier(results):.3f} over {len(results)} completed deadlines (lower is better).',
                    f'{on_time / len(results):.0%} finished on time. {pending} deadlines await recorded completion.',
                    'Month    Deadlines   Predicted   Observed   Brier']
        for month, pairs in by_month.items():
            n = len(pairs)
            headings.append(f'{month} {n:>8}   {sum(p for p, _ in pairs)/n:>8.0%}   '
                            f'{sum(y for _, y in pairs)/n:>8.0%}   {brier(pairs):.3f}')
        return Answer('\n'.join(headings))

    def answer(self, reference: str) -> Answer:
        if not _local():
            return Answer(LOCAL_ONLY, ok=False)
        if not self.ledger.enabled():
            return Answer(DISABLED, ok=False)
        if not reference:
            return Answer('Ask for odds for a saved deadline, such as “odds for Friday”.', ok=False)
        now = self.store.clock.now()
        items = self.tasks(now)
        self.ledger.reconcile(items, now)
        if reference.casefold() == 'calibration':
            return self._calibration(now)
        matches = resolve(items, reference, now)
        if not matches:
            return Answer('I didn’t find that deadline in College Schedules.', ok=False)
        is_day = reference.casefold() in (*DAYS, 'today', 'tomorrow') or bool(re.fullmatch(r'\d{4}-\d{2}-\d{2}', reference))
        if len(matches) > 1 and not is_day:
            return Answer('Which deadline did you mean?\n' + '\n'.join(
                f'{i.title} · {_when(i.due.timestamp(), now)}' for i in matches[:self.cfg.watch_limit]), ok=False)
        if len(matches) == 1 and matches[0].done:
            task = matches[0]
            actual = _when(task.actual, now)
            return Answer(f'{task.title} is marked done' + (f' at {actual}.' if actual else '.'))
        context = self.context(now)
        output = []
        for task in matches[:self.cfg.watch_limit]:
            result = self.forecast(task, now, context)
            if result is None:
                return Answer(DISABLED, ok=False)
            output.append(_format(task, result[0], now, self.cfg, result[1]))
        if len(output) == 1:
            return output[0]
        header = f'Showing {len(output)} of {len(matches)} deadlines. Each estimate treats that task separately.'
        return Answer(header + '\n' + '\n'.join(a.text.splitlines()[0] for a in output))

    def _sample(self, now: datetime, items: list[Work]) -> None:
        previous, self.previous = self.previous, None
        if not self.ledger.focus_on() or not any(item.target and not item.done for item in items):
            return
        age = self.idle()
        if age is None or age >= self.cfg.idle_seconds:
            return
        window = self.foreground()
        item = measured_target(items, window) if window is not None else None
        if item is not None:
            keys = self.ledger.keys(item)
            stamp = now.timestamp()
            self.previous = *keys, stamp
            if previous is not None and previous[:2] == keys and 0 < stamp - previous[2] <= self.cfg.sample_gap_seconds:
                self.ledger.add_focus(item, previous[2], stamp)

    def _risk(self, item: Work, result: Forecast, now: datetime, cross_at: float, *, offer=True) -> bool:
        from services.mind.moments import IslandNotice, MomentCandidate

        p = result.finish.probability
        below = p < cross_at
        flags = int(below) | sum(1 << n for n, value in enumerate((result.gaming, result.delay, result.less_sleep), 1)
                                 if (value < cross_at) != below)
        policy = self.policy
        if not self.ledger.watch(item, now, flags) or not offer or policy is None or not policy.ready() or self.foreground() is None:
            return False
        if item not in self.tasks(self.store.clock.now()) or not self.ledger.claim(item):
            return False
        key = self.ledger.keys(item)[0]
        label = item.title
        from services.activity.log import PRIVATE_TITLE
        from services.screen_watch.capture import PRIVATE

        if PRIVATE_TITLE.search(label) or PRIVATE.search(label):
            label = 'a saved deadline'
        lead = (f'The on-time estimate for {label} is about {p:.0%}.' if below else
                f'Schedule changes could put {label} below the on-time threshold. The current estimate is {p:.0%}.')
        explanation = (f'Odds risk crossed {cross_at:.0%}. Baseline {p:.0%}, gaming {result.gaming:.0%}, '
                       f'later start {result.delay:.0%}, sleep time-only {result.less_sleep:.0%}.')
        admitted = False
        try:
            admitted = policy.submit(MomentCandidate(FEATURE, IslandNotice(lead), self.cfg.urgency,
                                                      0, (), f'{FEATURE}.{key}', explanation)) is not None
        finally:
            self.ledger.settle(item, admitted)
        return True

    def tick(self) -> None:
        if not _local() or not self.ledger.enabled():
            self.previous = None
            self.next_scan = float('-inf')
            return
        now = self.store.clock.now()
        stamp = now.timestamp()
        scan = stamp >= self.next_scan
        if not scan and not self.ledger.focus_on():
            self.previous = None
            return
        items = self.tasks(now)
        self._sample(now, items)
        if not scan:
            return
        self.next_scan = stamp + self.cfg.scan_seconds
        self.ledger.reconcile(items, now)
        if not self.cfg.proactive or self.policy is None:
            return
        end = min(horizon(now, self.cfg), now + timedelta(hours=self.cfg.alert_hours))
        nearby = sorted((i for i in items if not i.done and now < i.due <= end), key=lambda i: i.due)
        if nearby:
            context = self.context(now)
            offer = True
            for item in nearby[:self.cfg.watch_limit]:
                if forecast := self.forecast(item, now, context, automatic=True):
                    if self._risk(item, forecast[0], now, self.cfg.alert_threshold, offer=offer):
                        offer = False

    async def run(self) -> None:
        while True:
            try:
                await asyncio.to_thread(self.tick)
            except (AutomationError, OSError, RuntimeError, ValueError, sqlite3.Error) as error:
                self.previous = None
                logger.debug('Odds worker unavailable (%s)', type(error).__name__)
            await asyncio.sleep(self.cfg.sample_seconds)


def bind(job: Odds | None) -> None:
    global _active
    _active = job


def run(reference: str, *, remote=False) -> Answer:
    if remote or not _local():
        return Answer(LOCAL_ONLY, ok=False)
    try:
        job = _active
        if job is not None:
            return job.answer(reference)
        cfg = load_settings()
        if not cfg.sensors.odds:
            return Answer(DISABLED, ok=False)
        store, bus = StateStore(cognition.path), EventBus()
        bus.configure_foundation(store, cfg.foundation_sensors)
        if not bus.sensor_enabled(Sensor.ODDS):
            return Answer(DISABLED, ok=False)
        return Odds(store, bus, cfg.odds).answer(reference)
    except ValueError as error:
        if str(error).startswith('Odds covers deadlines within '):
            return Answer(str(error), ok=False)
        logger.debug('Odds input unavailable (%s)', type(error).__name__)
        return Answer('I couldn’t read a valid Odds estimate. Check the saved effort and schedule in College Schedules.', ok=False)
    except (AutomationError, OSError, sqlite3.Error) as error:
        logger.debug('Odds input unavailable (%s)', type(error).__name__)
        return Answer('Local schedule or forecast data are unavailable. Try again after checking College Schedules.', ok=False)


def cli(reference: str) -> int:
    if reference == 'off':
        EventBus().kill_sensor(Sensor.ODDS, store=StateStore(cognition.path))
        print('Deadline Odds are off.')
        return 0
    if reference == 'on':
        if not load_settings().sensors.odds:
            print(DISABLED)
            return 1
        StateStore(cognition.path).set('sensors', Sensor.ODDS.value, True)
        print('Deadline Odds are enabled.')
        return 0
    answer = run(reference)
    print(answer.text)
    return 0 if answer.ok else 1
