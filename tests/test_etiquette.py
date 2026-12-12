import json
from dataclasses import replace

import pytest

from core.alive_events import EventName, MoodChanged, OwnerSignal, Sensor, TypingBurst
from services.mind.etiquette import DesktopInputs, DesktopSampler, status
from services.mind.etiquette_settings import load_settings
from services.mind.moments import CALL_GUARD, TYPING_GUARD, MomentPolicy
from test_moments import allow, candidate, foundation


@pytest.fixture
def local(foundation):
    clock, store, bus, settings = foundation
    state = {'inputs': DesktopInputs(idle_seconds=20), 'guard': '', 'connected': True}
    delivered = []

    def build(*, enabled=True, **kwargs):
        return MomentPolicy(
            store, bus, settings(sensors={'etiquette': enabled, 'typing': True, 'affect': True},
                                 policy={'cooldown_seconds': 0, 'quiet_hours': None}),
            guard=lambda now: (allow(now)[0], state['guard']), ready=lambda: state['connected'],
            deliver=lambda *_: pytest.fail('Unexpected legacy delivery'),
            present=lambda *args: delivered.append(args) is None,
            etiquette_inputs=lambda now: state['inputs'], **kwargs)

    return clock, store, bus, state, delivered, build


def test_low_urgency_waits_through_typing_and_rechecks_at_pause(local):
    clock, store, bus, state, delivered, build = local
    policy = build()
    state.update(inputs=DesktopInputs(idle_seconds=1, window_seconds=180), guard=TYPING_GUARD)
    pending = candidate(urgency=.1, text='Private to this Island frame')
    assert policy.submit(pending) is None
    assert policy.submit(pending) is None  # Same key cannot pile up while typing.
    assert policy.tick_etiquette() is None and not delivered
    assert '1 queued' in status(store)
    assert 'waiting for a natural break' in policy.why_last()

    clock.advance(seconds=4)
    state['inputs'] = replace(state['inputs'], idle_seconds=4)
    assert policy.tick_etiquette() is None
    clock.advance(seconds=2)
    state.update(inputs=replace(state['inputs'], idle_seconds=6), guard='')
    assert policy.tick_etiquette() == pending
    proposal, mode, text, at, expires = delivered[0]
    assert (mode, text, at) == (2, pending.text, clock.now().timestamp()) and expires > at
    assert 'input pause' in policy.why_last()
    with store.connection() as db:
        row = db.execute('SELECT receipt FROM moment_decisions WHERE proposal_id=?', (proposal,)).fetchone()
        earlier = json.loads(row[0])['queued_proposal_id']
        assert db.execute('SELECT state FROM etiquette_queue WHERE proposal_id=?', (earlier,)).fetchone()[0] == 'rechecked'
    assert pending.text.encode() not in store.path.read_bytes()
    assert all(pending.text not in str(event['payload']) for event in bus.replay())


def test_recent_typed_burst_and_window_switch_are_real_break_signals(local):
    clock, store, bus, state, delivered, build = local
    policy = build()
    state.update(inputs=DesktopInputs(idle_seconds=2, window_seconds=25), guard=TYPING_GUARD)
    bus.publish(EventName.OWNER_TYPING_BURST, TypingBurst(23, 8.))
    assert policy.submit(candidate(urgency=.1)) is None
    clock.advance(seconds=2)
    state['inputs'] = DesktopInputs(idle_seconds=2, window_seconds=1, switch_age_seconds=1)
    assert policy.tick_etiquette() is not None
    assert delivered[0][1] == 2
    assert 'window switch after recent input' in policy.why_last()


def test_phone_return_waits_for_desktop_return_and_rechecks_kill_switch(local, monkeypatch):
    from services.mind.life_state import REASONS
    from services.phone_signals import context

    clock, store, _, state, delivered, build = local
    source = [True]
    monkeypatch.setattr(context, 'local_source', lambda: source[0] or None)
    policy = build()
    pending = replace(candidate(urgency=.25, key='phone_returning'), feature='phone_returning')
    state['guard'] = REASONS['owner_away']
    assert policy.submit(pending) is None and not delivered
    assert len(policy.etiquette.pending) == 1
    state['guard'] = ''
    assert policy.tick_etiquette() == pending
    assert len(delivered) == 1
    clock.advance(seconds=policy.etiquette.settings.cooldown.base_seconds + 1)
    state['guard'] = REASONS['owner_away']
    assert policy.submit(pending) is None
    source[0] = False
    state['guard'] = ''
    assert policy.tick_etiquette() is None
    assert len(delivered) == 1
    assert 'phone context is disabled' in policy.why_last()


@pytest.mark.parametrize('changes', [{'call': True}, {'presentation': True}, {'screen_share': True},
                                     {'fullscreen': True}, {'scene': 'exam'}, {'scene': 'game'},
                                     {'scene': 'sleep'}, {'private': True}])
def test_protected_contexts_suppress_noncritical_moments(local, changes):
    _, store, _, state, delivered, build = local
    state['inputs'] = replace(state['inputs'], **changes)
    policy = build()
    policy.submit(candidate(urgency=.89))
    policy.tick_etiquette()
    assert not delivered
    assert 'require silence' in policy.why_last()
    assert 'permits silent' in status(store)


def test_critical_call_exception_keeps_existing_hard_guards(local):
    _, _, _, state, delivered, build = local
    state.update(inputs=DesktopInputs(call=True, idle_seconds=20), guard=CALL_GUARD + ', finishing your current request first')
    policy = build()
    assert policy.submit(candidate(urgency=1)) is None
    state['guard'] = CALL_GUARD
    assert policy.submit(candidate(urgency=1)) is not None
    assert delivered[0][1] == 3


def test_queue_expires_at_ttl_and_after_restart(local):
    clock, store, _, state, delivered, build = local
    policy = build()
    state['inputs'] = DesktopInputs(idle_seconds=0)
    policy.submit(candidate(urgency=.1, key='expires'))
    clock.advance(seconds=policy.etiquette.settings.queue.ttl_seconds)
    state['inputs'] = DesktopInputs(idle_seconds=20)
    assert policy.tick_etiquette() is None
    assert 'Last proposal expired' in status(store)
    state['inputs'] = DesktopInputs(idle_seconds=0)
    policy.submit(candidate(urgency=.1, key='restart'))
    reopened = build()
    state['inputs'] = DesktopInputs(idle_seconds=20)
    assert reopened.tick_etiquette() is None and not delivered
    assert 'Last proposal restart' in status(store)


def test_three_dismissals_adapt_cooldown_and_survive_restart(local):
    clock, store, bus, _, delivered, build = local
    policy = build()
    settings = policy.etiquette.settings
    gap = settings.cooldown.base_seconds
    for i in range(3):
        assert policy.submit(candidate(key=f'notice-{i}')) is not None
        proposal = delivered[-1][0]
        assert not policy.etiquette.feedback(proposal, 'dismissed')  # Unrendered, so no feedback yet.
        assert policy.etiquette.feedback(proposal, 'shown')
        assert policy.etiquette.feedback(proposal, 'dismissed')
        assert not policy.etiquette.feedback(proposal, 'accepted')
        gap *= settings.cooldown.dismissed
        with store.connection() as db:
            cooldown, remaining = policy.etiquette.cooldown(db, clock.now().timestamp())
        assert cooldown['gap'] == pytest.approx(gap) and remaining == pytest.approx(gap)
        if i < 2:
            assert policy.submit(candidate(key='blocked')) is None
            assert 'adaptive cooldown' in policy.why_last()
            clock.advance(seconds=gap + 1)
    restarted = build()
    restarted.tick_etiquette()
    assert f'Current cooldown {gap:.1f}s' in status(store)
    assert 'peek 29% (Beta 2, 5)' in status(store)
    assert len([row for row in bus.replay() if row['topic'] == 'moment.feedback']) == 3


def test_learning_keeps_slots_and_levels_separate_and_skips_unseen(local):
    clock, store, bus, state, delivered, build = local
    policy = build()
    settings = policy.etiquette.settings
    state['inputs'] = DesktopInputs(idle_seconds=1)
    assert policy.submit(candidate()) is not None
    glow = delivered[-1]
    assert glow[1:3] == (1, '')
    assert policy.etiquette.feedback(glow[0], 'shown') and policy.etiquette.feedback(glow[0], 'accepted')
    clock.advance(seconds=settings.cooldown.base_seconds)
    state['inputs'] = DesktopInputs(idle_seconds=20)
    assert policy.submit(candidate(key='unseen')) is not None
    clock.advance(seconds=settings.cooldown.base_seconds)
    policy.tick_etiquette()
    assert 'glow 60% (Beta 3, 2)' in status(store)
    assert 'peek 50% (Beta 2, 2)' in status(store)
    assert 'Outcome unseen' in status(store)
    assert policy.submit(candidate(key='shown')) is not None
    assert policy.etiquette.feedback(delivered[-1][0], 'shown')
    clock.advance(seconds=settings.cooldown.base_seconds)
    policy.tick_etiquette()
    assert 'peek 40% (Beta 2, 3)' in status(store)
    assert any(row['payload'].get('outcome') == 'ignored' for row in bus.replay())
    clock.advance(hours=1)
    policy.tick_etiquette()
    assert 'glow 50% (Beta 2, 2)' in status(store)
    assert 'peek 50% (Beta 2, 2)' in status(store)


def test_snooze_and_kill_switch_control_collection(local):
    clock, store, bus, state, delivered, build = local
    policy = build()
    assert policy.submit(candidate()) is not None
    proposal = delivered[-1][0]
    assert policy.etiquette.feedback(proposal, 'shown') and policy.etiquette.feedback(proposal, 'snoozed')
    clock.advance(seconds=policy.etiquette.settings.status_interval_seconds)
    policy.tick_etiquette()
    assert 'peek 50%' in status(store)
    assert '298.0s remaining' in status(store)
    state['inputs'] = DesktopInputs(idle_seconds=0)
    policy.submit(candidate(urgency=.1))
    bus.kill_sensor(Sensor.ETIQUETTE)
    policy.etiquette.sampler = lambda now: pytest.fail('Sampling after the kill switch')
    clock.advance(seconds=5)
    policy.tick_etiquette()
    assert not policy.etiquette.pending and not policy.etiquette.feedback(proposal, 'shown')
    assert 'collection is disabled' in status(store)


def test_receptiveness_uses_mood_flow_and_recent_highest_delivery(local):
    clock, store, bus, _, delivered, build = local
    policy = build()
    policy.tick_etiquette()
    base = store.get('etiquette', 'status')['assessment']['receptiveness']
    assert policy.submit(candidate(urgency=1)) is not None and delivered[0][1] == 3
    from services.mind.cognition import Cognition

    with Cognition(store.path)._connect() as db:
        db.execute("INSERT INTO events(at,kind,channel,status,text,public,turn_id,runtime) "
                   "VALUES(?,'speech','voice','completed','Spoken output',0,'','fake')", (clock.now().timestamp(),))
    clock.advance(seconds=3)
    bus.publish(EventName.OWNER_MOOD_CHANGED, MoodChanged('tense'))
    bus.publish(EventName.OWNER_SIGNAL, OwnerSignal('flow', 1.))
    policy.tick_etiquette()
    reading = store.get('etiquette', 'status')['assessment']
    assert reading['receptiveness'] < base
    assert reading['evidence']['last_speech_seconds'] == 3
    assert reading['evidence']['speech_this_hour'] == 1
    assert all(reading['evidence']['effects'][name] < 0 for name in ('mood', 'steady_focus', 'recent_speech', 'hourly_speech'))


def test_current_inner_weather_is_used_without_owner_affect_data(local, monkeypatch):
    from types import SimpleNamespace

    from services.mind import emotion
    from services.mind.inner_weather import MoodState

    _, store, _, _, _, build = local
    policy = build()
    mood = MoodState(-.5, .2, -.4, 'tired', .4)
    monkeypatch.setattr(emotion, 'inner_weather', (SimpleNamespace(store=store, published=mood), None))
    policy.tick_etiquette()
    evidence = store.get('etiquette', 'status')['assessment']['evidence']
    assert evidence['mood'] is None and evidence['inner_weather'] == 'tired'
    assert evidence['effects']['mood'] == pytest.approx(-.5 * policy.etiquette.settings.score.mood)


def test_private_activity_skips_new_signal_sampling(local, monkeypatch):
    clock, _, bus, _, _, build = local
    build()
    from types import SimpleNamespace

    monkeypatch.setattr(bus, 'sensor_enabled', lambda sensor: sensor == Sensor.ACTIVITY)
    monkeypatch.setattr('services.activity_plugin.current', lambda: SimpleNamespace(current=lambda: {'state': 'private'}))
    monkeypatch.setattr('services.activity.log.foreground_ids', lambda: pytest.fail('Private window handle'))
    monkeypatch.setattr('services.briefing_context.desktop', lambda **kwargs: pytest.fail('Private idle data'))
    assert DesktopSampler(bus)(clock.now()) == DesktopInputs(private=True)


def test_invalid_configuration_is_rejected(tmp_path):
    override = tmp_path / 'etiquette.json'
    override.write_text(json.dumps({'matrix': {'typing': [[0, 1, 4]] * 5}}), encoding='utf-8')
    with pytest.raises(ValueError, match='matrix'):
        load_settings(override)
