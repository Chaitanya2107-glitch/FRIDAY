"""Replay two weeks through FRIDAY's offline policy using only synthetic inputs."""

from __future__ import annotations

import argparse
import logging
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from unittest.mock import patch

from core.alive_config import DEFAULT_PATH, load_settings
from core.alive_events import (
    AppSwitched, EventName, MoodChanged, OwnerMessage, OwnerSignal, SuggestionFeedback, TaskCompleted, TypingBurst,
)
from core.logger import logger
from core.state_store import StateStore
from services.event_bus import EventBus
from services.friday_island_server.runtime import local_turn
from services.mind import bond_settings, character, etiquette_settings, inner_weather
from services.mind.bond import TIER_FEATURE
from services.mind.dream import DreamJob
from services.mind.dream_maintenance import OvernightReport
from services.mind.etiquette import DesktopInputs
from services.mind.inner_weather_inputs import DaySignals
from services.mind.jokes import FEATURE as JOKE, Context as JokeContext
from services.mind.moments import MomentPolicy
from services.mind.odds import Odds
from services.mind.odds_inputs import Work
from services.mind.push import NudgeRequest, NudgeTarget
from services.mind.push_bandit import ARMS, STARTED
from services.mind.wagers import Wagers


DAYS = 14
START = datetime(2026, 11, 2, tzinfo=UTC)
FEATURES = (TIER_FEATURE, 'dream', JOKE, 'nicknames', 'odds', 'push', 'wagers')


@dataclass
class FakeClock:
    value: datetime = START

    def now(self) -> datetime:
        return self.value


@dataclass
class Day:
    date: date
    budget: int
    proposed: int = 0
    spoken: int = 0
    visible: int = 0
    blocked: int = 0
    bond_tier: int = 0
    mood: list[tuple[int, str, float, float, float]] = field(default_factory=list)
    arms: Counter = field(default_factory=Counter)
    delivered: Counter = field(default_factory=Counter)
    bets: int = 0
    dreams: int = 0


class SyntheticMaintenance:
    def run(self, day, _now, _enabled):
        return OvernightReport(day.isoformat())


def _feature(name: str) -> str:
    return 'push' if name.startswith('push.') else name


def _stats(day: Day, store, events):
    proposed = {row['id']: row['payload']['feature'] for row in events if row['topic'] == EventName.MOMENT_PROPOSED}
    spoken = {row['payload']['proposal_id'] for row in events if row['topic'] == EventName.MOMENT_SPOKEN}
    visible = {row['payload']['proposal_id'] for row in events if row['topic'] == EventName.MOMENT_PRESENTED}
    delivered = spoken | visible
    day.proposed = len(proposed)
    day.spoken, day.visible = len(spoken), len(visible)
    day.blocked = len(proposed.keys() - delivered)
    day.delivered = Counter(_feature(proposed[ident]) for ident in proposed.keys() & delivered)
    with store.connection() as db:
        start = store.clock.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        arms = db.execute('SELECT arm,COUNT(*) FROM push_trials WHERE at>=? GROUP BY arm', (start,))
        day.arms = Counter({ARMS[arm]: count for arm, count in arms})
        day.bets = db.execute('SELECT COUNT(*) FROM wagers WHERE day=? AND accepted IS NOT NULL',
                              (day.date.isoformat(),)).fetchone()[0]
        day.dreams = db.execute('SELECT COUNT(*) FROM dreams WHERE started>=? AND text IS NOT NULL',
                                (start,)).fetchone()[0]


def replay(seed: int = 42, *, cold_start: bool = False, config: Path = DEFAULT_PATH) -> list[Day]:
    cfg = load_settings(config)
    sensors = {name: True for name in ('activity', 'affect', 'owner_message', 'task', 'typing', 'mood_feedback',
                                       'bond', 'jokes', 'etiquette', 'push', 'dream', 'odds', 'wagers')}
    cfg = cfg.model_copy(update={'sensors': cfg.sensors.model_copy(update=sensors)})
    rules = bond_settings.load_settings(bond_settings.DEFAULT_PATH)
    rules = rules.model_copy(update={'opt_in': rules.opt_in | {'inside_jokes': True, 'nicknames': True, 'wagers': True}})
    weather_rules = inner_weather.load_settings(inner_weather.DEFAULT_PATH)
    clock, scenario = FakeClock(), Random(seed)
    window = {'app': 'editor', 'title': 'Synthetic study session'}
    notices, tasks, output = [], [], []
    desktop = DesktopInputs(idle_seconds=25.)
    deadline_rows = lambda **_: [
        {'what': task.title, 'due': task.due.isoformat(), 'done': task.done} for task in tasks
    ]

    with (TemporaryDirectory(prefix='friday-alive-') as scratch,
          patch.object(logger, 'level', logging.WARNING),
          patch('services.mind.push._window', return_value=window),
          patch('services.automation.personality.is_on', return_value=True),
          patch('services.mind.character.snapshot', return_value={'traits': character.DEFAULTS}),
          patch('services.proactive.deadlines.load', side_effect=deadline_rows),
          patch('services.mind.odds_store.token_bytes', side_effect=lambda n: bytes(n)),
          local_turn()):
        store = StateStore(Path(scratch) / 'cognition.db', clock=clock, seed=seed)
        bus = EventBus(clock=clock)

        def present(proposal, level, *_):
            notices.append(proposal)
            return True

        def guard(now):
            if now.hour == 17 and now.day % 3 == 0:
                return 'study|focus|evening', 'focus'
            return 'study|normal|day', ''

        policy = MomentPolicy(
            store, bus, cfg, deliver=lambda *_: True, guard=guard,
            bond_settings=rules, etiquette_settings=etiquette_settings.load_settings(etiquette_settings.DEFAULT_PATH),
            etiquette_inputs=lambda _: desktop, present=present, present_push=present,
            present_local=lambda _, *args: present(*args),
        )
        assert policy.bond is not None and policy.jokes is not None and policy.push is not None
        assert policy.etiquette is not None
        policy.jokes.context = lambda now: JokeContext(project='synthetic-project', app='editor', hour=now.hour)
        weather = inner_weather.InnerWeather(
            store, bus, weather_rules, traits=lambda: character.DEFAULTS,
            inputs=DaySignals(bus, weather_rules).read, submit=policy.submit,
        )
        dream = DreamJob(policy, maintenance=SyntheticMaintenance(), idle=lambda: 900., approved=lambda: True)
        odds = Odds(store, bus, cfg.odds, policy=policy, tasks=lambda _: tasks,
                    classes=lambda *_: [], activity=lambda *_: [], foreground=lambda: window, idle=lambda: 25.)
        wager = Wagers(policy, odds, tasks=lambda _: tasks,
                       activity_on=lambda: False, current_mood=lambda: weather.published.label)
        try:
            if not cold_start:
                # Mature permissions allow the replay to exercise producers whose real minimum exceeds 14 days.
                for offset in range(rules.tiers[-1].active_days + 2, 0, -1):
                    clock.value = (START - timedelta(days=offset)).replace(hour=10)
                    policy.bond.record('presence', 'help_accepted', 'thanks', 'laughter', 'milestone')
                policy.jokes.observe('the wizard compiler lol')
            cursor = max((row['id'] for row in bus.replay()), default=0)

            def show(*, accept=True):
                for proposal in notices:
                    if not policy.etiquette.feedback(proposal, 'shown'):
                        continue
                    offer = wager.ledger.proposal_offer(proposal)
                    if offer is not None:
                        wager.decide(offer, accept, proposal=proposal)
                    elif accept:
                        policy.etiquette.feedback(proposal, 'accepted')
                notices.clear()

            with patch('services.mind.emotion.local_inner_weather', return_value=weather):
                for index in range(DAYS):
                    clock.value = midnight = START + timedelta(days=index)
                    day = Day(midnight.date(), policy.preferences().quota(cfg.policy.daily_limit))
                    dream.tick()
                    for hour in (8, 10, 12, 14, 16, 17, 20):
                        clock.value = now = midnight.replace(hour=hour)
                        desktop = DesktopInputs(idle_seconds=25., scene='focus' if guard(now)[1] else 'normal')
                        policy.tick_etiquette()
                        if hour == 8:
                            weather.record('long_absence')
                            bus.publish(EventName.APP_SWITCHED, AppSwitched('study'))
                            bus.publish(EventName.OWNER_MOOD_CHANGED, MoodChanged('positive'))
                            tasks.append(Work(f'study-{index}', 'Synthetic lab report', now + timedelta(hours=7),
                                              'lab report', 'pages', 3., 1., None, None, False, False))
                            dream.note_morning(day.date.isoformat())
                            dream.deliver()
                        elif hour == 10:
                            bus.publish(EventName.OWNER_MESSAGE, OwnerMessage(24))
                            policy.bond.record('presence', 'help_accepted', 'thanks', 'laughter')
                            policy.bond.tick(policy)
                            if cold_start and index == 0:
                                policy.jokes.observe('the wizard compiler lol')
                            elif index % 3:
                                joke = policy.jokes.tick()
                                show()
                                if joke is not None:
                                    policy.jokes.observe('haha')
                        elif hour == 12:
                            weather.record('praise')
                            weather.tick(force=True)
                            wager.tick()
                        elif hour == 16:
                            tasks.insert(-1, Work(f'extra-{index}', 'Synthetic revision', now + timedelta(minutes=25),
                                                  'revision', 'pages', 10., 10., None, None, False, False))
                            odds.tick()
                        elif hour in (14, 17):
                            bus.publish(EventName.APP_SWITCHED, AppSwitched('coding'))
                            if hour == 17:
                                bus.publish(EventName.OWNER_TYPING_BURST, TypingBurst(44, 7.))
                            bus.publish(EventName.OWNER_SIGNAL, OwnerSignal('stuck', .8))
                            request = NudgeRequest('Start studying', NudgeTarget('task', index + 1, 'Practice set'),
                                                   deadline_at=tasks[-1].due.timestamp())
                            push = policy.push.request(request)
                            show()
                            if push is not None and scenario.random() < .7:
                                policy.push.signal(STARTED, expected=push.id)
                        else:
                            finished = scenario.random() < .7
                            if finished:
                                tasks[-1] = replace(tasks[-1], actual=now.timestamp(), done=True)
                                bus.publish(EventName.TASK_COMPLETED, TaskCompleted())
                            bus.publish(EventName.SUGGESTION_FEEDBACK, SuggestionFeedback(finished))
                            weather.record('task_finished' if finished else 'correction')
                            wager.tick()
                        mood = weather.tick(force=True)
                        day.mood.append((hour, mood.label, *(round(axis, 3) for axis in mood.axes)))
                        show(accept=index % 4 != 1)
                    day.bond_tier = policy.bond.tier()
                    events = bus.replay(cursor)
                    _stats(day, store, events)
                    cursor = events[-1]['id'] if events else cursor
                    output.append(day)
        finally:
            bus.close()
    return output


def warnings(days: list[Day]) -> list[str]:
    findings = [f'{day.date} exceeded the daily budget ({day.spoken + day.visible}/{day.budget}).'
                for day in days if day.spoken + day.visible > day.budget]
    findings.extend(f'{feature} never surfaced during replay.' for feature in FEATURES
                    if not any(day.delivered[feature] for day in days))
    return findings


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--seed', type=int, default=42)
    parser.add_argument('--cold-start', action='store_true', help='Start without synthetic Bond history.')
    parser.add_argument('--config', type=Path, default=DEFAULT_PATH, help='Alive settings JSON or partial override.')
    args = parser.parse_args(argv)
    days = replay(args.seed, cold_start=args.cold_start, config=args.config)
    print(f'14 synthetic UTC days, seed {args.seed}, {"cold start" if args.cold_start else "synthetic Bond warm-up"}.')
    print('Spoken counts speech handoffs. Visible counts acknowledged Island presentations. Both use the daily budget.')
    print('Mood samples show valence, arousal, and social energy. Dreams show generated/surfaced.')
    print('Synthetic inputs exercise Bond, Inner Weather, callbacks, Push, Dreams, Deadline Odds, and Wagers.')
    print('Native sensors and overnight maintenance are outside this replay. There is no nickname producer.')
    for day in days:
        mood = ' -> '.join(f'{hour:02d}h {label}({v:+.2f},{a:+.2f},{s:+.2f})' for hour, label, v, a, s in day.mood)
        arms = ', '.join(f'{arm}={count}' for arm, count in sorted(day.arms.items())) or '-'
        print(f'{day.date}  proposed={day.proposed} spoken={day.spoken} visible={day.visible} blocked={day.blocked}'
              f' budget={day.budget} tier={day.bond_tier} jokes={day.delivered[JOKE]}'
              f' nicknames={day.delivered["nicknames"]} bets={day.bets}'
              f' dreams={day.dreams}/{day.delivered["dream"]} arms={arms}')
        print(f'  {mood}')
    for finding in warnings(days):
        print(f'FLAG {finding}')


if __name__ == '__main__':
    main()

