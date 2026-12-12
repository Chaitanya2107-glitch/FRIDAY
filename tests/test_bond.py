import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from random import Random

import pytest

from core.alive_config import load_settings as alive_settings
from core.alive_events import AppSwitched, EventName, Sensor, TaskCompleted
from core.state_store import StateStore
from services.automation import personality
from services.event_bus import EventBus
from services.mind import bond, emotion, humour
from services.mind.bond import FALLBACK_FEATURE, SOURCE, TIER_FEATURE
from services.mind.bond_settings import Label, load_settings
from services.mind.moments import MomentCandidate, MomentPolicy
from services.remote.context import origin_scope


class Clock:
    def __init__(self):
        self.value = datetime(2026, 11, 18, 12, tzinfo=UTC)

    def now(self):
        return self.value

    def advance(self, **duration):
        self.value += timedelta(**duration)


@pytest.fixture
def make(tmp_path, monkeypatch):
    monkeypatch.delenv('FRIDAY_ALIVE_CONFIG', raising=False)
    monkeypatch.delenv('FRIDAY_BOND_CONFIG', raising=False)
    monkeypatch.setattr(bond, '_active', None)
    clock = Clock()
    store = StateStore(tmp_path / 'cognition.db', clock=clock, seed=42)
    bus = EventBus(clock=clock)
    delivered = []

    def start(*, enabled=True, chance=0., ready=lambda: True, opt_in=None, **sensors):
        defaults = alive_settings()
        settings = defaults.model_copy(update={
            'sensors': defaults.sensors.model_copy(update={'bond': enabled, **sensors}),
        })
        rules = load_settings()
        rules = rules.model_copy(update={'fallback': rules.fallback.model_copy(update={'probability': chance}),
                                         'opt_in': rules.opt_in | (opt_in or {})})

        def deliver(line, stamp):
            delivered.append((line, stamp))
            return True

        policy = MomentPolicy(store, bus, settings, deliver=deliver, ready=ready,
                              guard=lambda now: ('coding|normal|day', ''), bond_settings=rules)
        bond.bind(policy.bond)
        return policy

    yield clock, store, bus, start, delivered
    bus.close()


def candidate(level, *, key='example'):
    return MomentCandidate('test', f'Example at level {level}.', .4, level, (), key, 'A local test proposal.')


def history(store, table='bond_decisions'):
    with store.connection() as db:
        return [json.loads(row['receipt']) for row in db.execute(f'SELECT receipt FROM {table} ORDER BY rowid')]


def test_default_off_and_standard_moment_still_delivers(make, monkeypatch):
    _, _, bus, start, delivered = make
    policy = start(enabled=False)
    assert not policy.settings.sensors.bond_mentions
    assert bond.tier() == 0 and bond.score('trust') == 0
    assert not bond.allows('roast', level=1)
    monkeypatch.setattr(personality, '_roast_facts', lambda *_: 'Activity facts.')
    assert personality.roast_reply() == 'Activity facts.'
    assert policy.submit(candidate(1)) is None
    assert 'Bond Ledger is off' in policy.why_last()
    assert policy.submit(candidate(0)) == candidate(0)
    assert delivered[0][0] == candidate(0).text
    assert all(not row['topic'].startswith('bond.') for row in bus.replay())


def test_daily_caps_and_diminishing_returns_persist(make):
    clock, store, _, start, _ = make
    ledger = start().bond
    for _ in range(20):
        ledger.record('help_accepted', 'thanks', 'laughter')
    profile = ledger.profile()
    settings = ledger.settings
    assert profile.active_days == 1 and profile.tier == 0
    assert profile.scores['care_license'] == pytest.approx(2.5 * (1 + settings.repeat_scale))
    assert all(profile.scores[name] <= limit for name, limit in settings.daily_gain.items())
    records = history(store)
    assert records[0]['awards'][1]['scale'] == 1
    assert records[1]['awards'][0]['scale'] == settings.repeat_scale
    assert all(row['daily_cap'] for row in records[-1]['awards'])
    current = start().bond
    current.record('help_accepted')
    assert current.profile() == profile
    clock.advance(days=1)
    current.record('help_accepted')
    assert current.profile().active_days == 2
    assert current.score('care_license') > profile.scores['care_license']
    assert 'consistency' in [row['cue'] for row in history(store)[-1]['awards']]


def test_simulated_weeks_unlock_live_roasts_and_tier_thresholds(make, monkeypatch):
    from services.mind import expression

    clock, _, _, start, _ = make
    policy = start()
    ledger = policy.bond
    monkeypatch.setattr(personality, '_roast_facts', lambda *_: 'Activity facts.')
    monkeypatch.setattr(humour, 'allowed', lambda *_: True)
    monkeypatch.setattr(humour, 'told', lambda *args, **kwargs: None)
    monkeypatch.setattr(expression, 'claim', lambda *args, **kwargs: True)
    monkeypatch.setattr(personality, 'random', Random(42))
    assert personality.roast_reply(clock.now()) == 'Activity facts.'

    async def week(days):
        for _ in range(days):
            await emotion.observe_owner_interaction('thank you')
            await emotion.observe_owner_interaction('haha')
            ledger.record('help_accepted')
            clock.advance(days=1)

    asyncio.run(week(13))
    assert ledger.tier() == 1 and not ledger.allows('roast')
    asyncio.run(week(1))
    assert ledger.tier() == 2 and ledger.allows('roast')
    assert not ledger.allows('roast', level=2)
    reply = personality.roast_reply(clock.now())
    assert any(reply.endswith(line) for line in personality.ROASTS)
    assert not ledger.allows('pet_names') and not ledger.allows('unprompted_checkins')
    asyncio.run(week(10))
    assert ledger.tier() == 3 and bond.allows('roast', level=2)
    asyncio.run(week(14))
    assert ledger.tier() == 4 and bond.allows('roast', level=3)
    assert all(0 <= bond.score(name) <= 100 for name in ('trust', 'familiarity', 'banter_license', 'care_license'))


def test_freshness_decay_and_boundaries_preserve_trust(make):
    clock, store, bus, start, _ = make
    policy = start()
    ledger = policy.bond
    ledger.record('help_accepted', 'laughter', 'thanks')
    initial = ledger.profile()
    for _ in range(3):
        ledger.note_turn('stop joking')
    assert ledger.profile().scores == initial.scores
    assert 'request for quiet' in ledger.profile().restraint
    before_vent = len(bus.replay())
    ledger.note_turn('I need to vent about a private detail')
    ledger.note_turn('This is also private', stressed=True)
    assert len(bus.replay()) == before_vent
    assert not any('private detail' in str(row) for row in history(store))

    clock.advance(days=ledger.settings.freshness_grace_days + 12)
    ledger.tick(policy, force=True)
    resumed = start().bond.profile()
    assert resumed.scores['banter_license'] == pytest.approx(initial.scores['banter_license'] / 2)
    assert resumed.scores['familiarity'] == pytest.approx(initial.scores['familiarity'] / 2 ** .5)
    for stable in ('trust', 'care_license'):
        assert initial.scores[stable] == resumed.scores[stable]
    assert resumed.active_days == initial.active_days and not resumed.restraint


def test_sensitive_turn_pauses_style_without_a_ledger_event(make):
    clock, _, bus, start, _ = make
    policy = start()
    ledger = policy.bond
    asyncio.run(emotion.observe_owner_interaction("I'm very stressed about my exams"))
    assert not bus.replay()
    assert ledger.profile().restraint == 'optional styles are temporarily paused'
    clock.advance(minutes=ledger.settings.stress_pause_minutes)
    assert ledger.profile().restraint == ''


def test_quick_laughter_is_scored_after_a_known_joke(make, monkeypatch):
    clock, store, bus, start, _ = make
    ledger = start().bond
    state = {'pending': {'kind': 'chat', 'at': clock.now().timestamp()}}
    monkeypatch.setattr(humour, 'load', lambda: state)
    ledger.note_turn('good one')
    assert not bus.replay()
    state['pending']['kind'] = 'requested'
    ledger.note_turn('good one')
    ledger.note_turn('😂')
    assert [row['cues'] for row in history(store)] == [['laughter'], ['laughter']]
    clock.advance(seconds=ledger.settings.quick_positive_seconds + 1)
    ledger.note_turn('nice joke')
    assert len(history(store)) == 2


def test_island_command_reports_the_active_profile(make, monkeypatch):
    from services.friday_island_server.desktop_link import desktop
    from services.friday_island_server.runtime import FridayRuntime

    _, _, bus, start, _ = make
    policy = start()
    monkeypatch.setattr(desktop, 'snapshot', dict)
    runtime = FridayRuntime(moments=policy)
    result = asyncio.run(runtime.command('bond status', object()))
    assert result['ok'] and result['private'] and 'Style tier 0' in result['text']
    assert result['allow_speech'] is False
    assert all(event['topic'] != EventName.BOND_INPUT for event in bus.replay())


def test_policy_fallback_is_seeded_rare_and_cooldown_survives_restart(make):
    clock, store, bus, start, delivered = make
    policy = start(chance=.06)
    higher = candidate(2)
    assert policy.submit(higher) is None  # First seeded draw is above the configured chance.
    assert policy.submit(higher).feature == FALLBACK_FEATURE
    receipts = history(store, 'moment_decisions')
    assert receipts[-1]['replaces_proposal_id'] > 0
    assert receipts[-2]['bond']['requested_level'] == 2
    assert 'neutral style cue replaced' in policy.why_last()
    clock.advance(hours=24)
    policy = start(chance=1.)
    assert policy.submit(higher) is None
    assert 'cooldown' in policy.why_last()
    clock.advance(days=3)
    policy.guard = lambda now: ('coding|normal|day', 'focus is active')
    assert policy.submit(higher) is None
    assert 'focus is active' in policy.why_last()
    assert [line for line, _ in delivered] == [policy.bond.settings.fallback.line]
    assert len([row for row in bus.replay() if row['topic'] == EventName.MOMENT_SPOKEN]) == 1


def test_regular_candidate_wins_over_fallback(make):
    _, _, _, start, delivered = make
    policy = start(chance=1.)
    plain = candidate(0, key='plain')
    assert policy.submit(candidate(2), plain) == plain
    assert [line for line, _ in delivered] == [plain.text]


def test_concurrent_batches_cannot_both_reserve_the_fallback(make):
    _, _, _, start, delivered = make
    policy = start(chance=1.)
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(policy.submit, [candidate(2), candidate(3)]))
    assert sum(result is not None for result in outcomes) == 1
    assert [line for line, _ in delivered] == [policy.bond.settings.fallback.line]


def test_optional_checkin_needs_permission_and_uses_the_feedback_budget(make):
    clock, store, _, start, delivered = make
    checkin = MomentCandidate('test', 'Ready to review that task?', .4, 2, (), 'checkin',
                               'An optional task check-in.', bond_behaviour='unprompted_checkins')
    policy = start(chance=1.)
    assert policy.submit(checkin) is None
    assert not delivered and 'separate opt-in' in policy.why_last()

    ledger = policy.bond
    for _ in range(14):
        ledger.record('laughter', 'thanks', 'help_accepted')
        clock.advance(days=1)
    assert policy.submit(checkin) is None
    policy = start(opt_in={'unprompted_checkins': True})
    assert policy.submit(checkin) == checkin
    before = policy.bond.profile().scores
    clock.advance(hours=1)
    policy.submit(candidate(0, key='later'))
    with store.connection() as db:
        assert db.execute("SELECT COUNT(*) FROM life_reactions WHERE reaction='ignored'").fetchone()[0] == 1
    assert policy.bond.profile().scores == before


def test_requested_roast_can_offer_one_delayed_neutral_cue(make, monkeypatch):
    clock, _, _, start, delivered = make
    policy = start(chance=1.)
    monkeypatch.setattr(personality, '_roast_facts', lambda *_: 'Activity facts.')
    monkeypatch.setattr(humour, 'allowed', lambda *_: True)
    assert personality.roast_reply(clock.now()) == 'Activity facts.'
    policy.bond.tick(policy, force=True)
    assert not delivered
    clock.advance(seconds=policy.bond.settings.fallback.delay_seconds)
    policy.bond.tick(policy, force=True)
    policy.bond.tick(policy, force=True)
    assert [line for line, _ in delivered] == [policy.bond.settings.fallback.line]


def test_tier_up_event_and_delayed_notice_with_existing_policy(make):
    clock, _, bus, start, delivered = make
    policy = start()
    ledger = policy.bond
    for i in range(5):
        ledger.record('presence', 'thanks')
        if i < 4:
            clock.advance(days=1)
    ups = [event['payload'] for event in bus.replay() if event['topic'] == EventName.BOND_TIER_UP]
    assert ups == [{'previous': 0, 'tier': 1}]
    assert ledger.tier() == 1
    ledger.tick(policy, force=True)
    assert not delivered
    clock.advance(seconds=ledger.settings.tier_notice.delay_seconds)
    policy = start()
    policy.bond.tick(policy, force=True)
    policy.bond.tick(policy, force=True)
    assert [line for line, _ in delivered] == [ledger.settings.tier_notice.line]
    assert TIER_FEATURE in policy.why_last()
    assert policy.bond.allows('moment', level=1)
    assert not policy.bond.allows('moment', level=2)


def test_activity_task_and_help_sources_are_local_and_opted_in(make, monkeypatch):
    from services.activity import habits

    _, _, bus, start, _ = make
    policy = start(activity=True, task=True)
    ledger = policy.bond
    bus.publish(EventName.APP_SWITCHED, AppSwitched('coding'), plugin_id='activity')
    bus.publish(EventName.TASK_COMPLETED, TaskCompleted(), plugin_id='friday')
    ledger.tick(policy, force=True)
    assert ledger.profile().active_days == 1 and ledger.score('trust') == 2.
    ledger.tick(policy, force=True)
    assert ledger.score('trust') == 2.
    monkeypatch.setattr(habits, '_do', lambda *_: ('Failed.', False))
    habits.answer({'habit': 'app:code', 'id': 'f' * 32}, 'do')
    assert ledger.score('care_license') == 0
    monkeypatch.setattr(habits, '_do', lambda *_: ('Opened.', True))
    habits.answer({'habit': 'app:code', 'id': 'e' * 32}, 'do', local=False)
    assert ledger.score('care_license') == 0
    habits.answer({'habit': 'app:code', 'id': 'd' * 32}, 'do')
    assert ledger.score('care_license') > 0
    with origin_scope(True):
        ledger.record('help_accepted')
        assert ledger.score('care_license') == 0
    assert ledger.score('care_license') == ledger.settings.weights['help_accepted'].points['care_license']


def test_opted_in_labels_keep_counts_and_no_raw_message(make):
    from services.mind.bond import BondLedger

    _, store, bus, start, _ = make
    policy = start(bond_mentions=True)
    settings = policy.bond.settings.model_copy(update={
        'labels': {'friday': Label(name='FRIDAY', kind='project', aliases=['Friday project'])},
    })
    ledger = BondLedger(store, bus, settings)
    for _ in range(4):
        ledger.note_turn('Friday and the Friday project, plus unique private text')
    assert ledger.mentions() == [{'name': 'FRIDAY', 'kind': 'project', 'mention_count': 3}]
    with store.connection() as db:
        assert 'unique private text' not in '\n'.join(db.iterdump())
    bus.kill_sensor(Sensor.BOND_MENTIONS)
    ledger.note_turn('Friday')
    assert ledger.mentions() == []
    bus.kill_sensor(Sensor.BOND)
    recent = len(bus.replay())
    ledger.record('thanks')
    assert len(bus.replay()) == recent and not ledger.profile().enabled
    assert start().bond is None


def test_p2_uses_the_banter_license(make, monkeypatch):
    clock, _, _, start, _ = make
    policy = start(residue=True)
    ledger = policy.bond
    monkeypatch.setattr(personality, 'is_on', lambda: True)
    model, _ = emotion.prepare_inner_weather(policy)
    classify = model.residue.classifier.classify
    assert classify('shut up lol', banter_allowed=model.residue.banter_allowed())[0][0].kind == 'dismissal'
    for _ in range(14):
        ledger.record('help_accepted', 'thanks', 'laughter')
        clock.advance(days=1)
    assert model.residue.banter_allowed()
    assert classify('shut up lol', banter_allowed=model.residue.banter_allowed())[0][0].kind == 'neutral'
    assert classify('stfu lol', banter_allowed=model.residue.banter_allowed())[0][0].trigger == 'banter_stfu'
    model.residue.note('ugh just shut up')
    assert not ledger.allows('roast') and 'residue calls for quiet' in ledger.profile().restraint
