import asyncio
from types import SimpleNamespace

import pytest

from core.alive_events import EventName, Sensor
from services.mind import jokes
from services.mind.moments import MomentPolicy
from services.remote.context import origin_scope
from test_moments import allow, foundation


@pytest.fixture
def engine(foundation, monkeypatch):
    clock, store, bus, settings = foundation
    monkeypatch.setattr(jokes.personality, 'is_on', lambda: True)
    lines = []
    policy = MomentPolicy(store, bus, settings(
        sensors={'jokes': True}, jokes={'mutate_after': 1, 'resurrection_chance': 1},
    ), deliver=lambda text, _: not lines.append(text), guard=allow)
    policy.bond = SimpleNamespace(
        settings=SimpleNamespace(fallback=None), tier=lambda: 3,
        profile=lambda **_: SimpleNamespace(tier=3, scores={}), allows=lambda *_, **__: True,
    )
    active = policy.jokes
    context = SimpleNamespace(value=jokes.Context(project='build', app='editor', hour=10))
    active.context = lambda _: context.value
    return clock, store, bus, active, context, lines


def test_learns_from_laugh_and_matches_days_later(engine):
    clock, store, bus, active, context, lines = engine
    active.observe('the cursed one')
    active.observe('😂')
    [callback] = jokes.list_jokes(store)
    assert callback.trigger_phrase_or_entity == 'the cursed one'
    events = bus.replay()
    assert events[0]['id'] == callback.origin_event_id
    assert all('the cursed one' not in str(event) for event in events)
    assert active.tick() is None
    clock.advance(days=3)
    context.value = jokes.Context(app='browser', hour=15)
    assert active.tick() is None
    context.value = jokes.Context(project='build', app='browser', hour=20)
    clock.advance(minutes=1)
    candidate = active.tick()
    assert candidate.intimacy_level == 3
    assert 'the cursed one' in lines[0]
    assert any(row['topic'] == EventName.MOMENT_SPOKEN for row in bus.replay())


def test_freshness_and_mutation_chain(engine):
    clock, store, _, active, _, lines = engine
    active.observe('the cursed one lol')
    initial = jokes.list_jokes(store)[0]
    assert initial.freshness == 1
    for count in range(1, 5):
        clock.advance(days=2)
        assert jokes.list_jokes(store)[-1].freshness < 1
        assert active.tick()
        active.observe('haha')
        rows = jokes.list_jokes(store)
        assert rows[-2].uses == rows[-2].successes == 1
        assert rows[-2].freshness == 1
        assert rows[-1].parent_id == rows[-2].id
        assert len(lines) == count
    assert [row.trigger_phrase_or_entity for row in rows] == [
        'the cursed one', 'the cursed one 2', 'the cursed one: the sequel', 'The Cursed One, undefeated', 'TCO',
    ]


def test_ignore_retires_and_cli_deletes(engine, monkeypatch, capsys):
    from interfaces.cli.friday import main

    clock, store, _, active, _, _ = engine
    active.observe('the cursed one lol')
    monkeypatch.setattr(jokes.cognition, 'path', store.path)
    for _ in range(2):
        clock.advance(days=1, seconds=1)
        assert active.tick()
        clock.advance(minutes=4)
        active.tick()
    [row] = jokes.list_jokes(store)
    assert row.failures == row.uses == 2
    assert row.freshness < active.settings.retire_below
    assert row.retired_at is not None
    assert main(['jokes', 'list'], None) == 0
    assert 'retired\tthe cursed one' in capsys.readouterr().out
    assert main(['jokes', 'retire', str(row.id)], None) == 0
    clock.advance(days=60)
    active.observe('the cursed one lol')
    assert active.tick() is None
    assert jokes.list_jokes(store) == []


def test_repeat_mishap_private_remote_and_kill(engine):
    clock, store, bus, active, context, _ = engine
    for _ in range(active.settings.repeat_count):
        active.observe('wizard compiler')
    active.observe('internal details', failed=True)
    active.observe('haha')
    assert {row.trigger_phrase_or_entity for row in jokes.list_jokes(store)} == {'wizard compiler', 'the little mishap'}
    count = len(bus.replay())
    with origin_scope(True):
        active.observe('remote phrase lol')
    previous_context = context.value
    context.value = None
    active.observe('private phrase lol')
    context.value = previous_context
    bus.kill_sensor(Sensor.JOKES)
    active.observe('disabled phrase lol')
    clock.advance(days=2)
    assert active.tick() is None
    assert len(bus.replay()) == count


def test_policy_daily_cap_survives_restart(engine):
    clock, _, _, active, _, lines = engine
    active.settings = active.settings.model_copy(update={'min_gap_hours': 0})
    active.observe('cursed compiler haha')
    assert active.tick()
    active.observe('nice')
    active.observe('wizard printer lol')
    clock.advance(minutes=20)
    restarted = jokes.JokeEngine(active.policy, context=active.context)
    restarted.settings = active.settings
    active.policy.jokes = restarted
    assert restarted.tick() is None
    assert 'callback daily limit' in active.policy.why_last()
    assert len(lines) == 1


def test_old_favourite_can_return(engine):
    clock, store, _, active, _, _ = engine
    active.settings = active.settings.model_copy(update={'mutate_after': 20})
    active.observe('the cursed one lol')
    clock.advance(days=2)
    assert active.tick()
    active.observe('nice')
    closed = jokes.list_jokes(store)[0]
    assert closed.successes == 1
    clock.advance(days=45)
    assert active.tick() is None
    assert jokes.list_jokes(store)[0].retired_at is not None
    clock.advance(days=31)
    assert active.tick()
    assert [row.id for row in jokes.list_jokes(store)] == [closed.id]


def test_quick_positive_setup_and_word_match(engine):
    clock, store, _, active, context, lines = engine
    active.observe('the marshmallow compiler')
    clock.advance(seconds=5)
    active.observe('nice')
    assert len(jokes.list_jokes(store)) == 1
    clock.advance(days=2)
    context.value = jokes.Context(project='elsewhere', app='other', hour=4)
    assert active.tick() is None
    active.observe('marshmallow')
    clock.advance(minutes=1)
    assert active.tick()
    assert 'marshmallow compiler' in lines[0]


@pytest.mark.parametrize('window', [None, {'app': 'browser', 'title': 'Private Browsing'}])
def test_private_or_unavailable_window_blocks_learning(engine, monkeypatch, window):
    _, store, bus, active, _, _ = engine
    active.context = lambda now: jokes._desktop(active.policy, now)
    monkeypatch.setattr('services.activity_plugin.current', lambda: None)
    monkeypatch.setattr('services.screen_watch.capture.foreground', lambda: window)
    active.observe('secret window lol')
    assert jokes.list_jokes(store) == []
    assert bus.replay() == []


def test_existing_humour_switch_blocks_delivery(engine, monkeypatch):
    clock, _, _, active, _, lines = engine
    monkeypatch.setattr(jokes.personality, 'is_on', lambda: False)
    active.observe('the cursed one lol')
    clock.advance(days=2)
    assert active.tick() is None
    assert 'humour is turned off' in active.policy.why_last()
    assert lines == []


def test_trusted_offline_turn_excludes_private_results(engine, monkeypatch):
    from services.mind.cognition import turn
    from services.screen_watch.commands import local_request

    _, store, _, active, _, _ = engine
    monkeypatch.setattr(jokes, '_engine', active)

    @turn('voice')
    async def reply(text):
        return SimpleNamespace(response='Local response', model='offline', private=text.startswith('private'))

    nonlocal_token = local_request.set(False)
    try:
        asyncio.run(reply('remote compiler lol'))
    finally:
        local_request.reset(nonlocal_token)
    token = local_request.set(True)
    try:
        asyncio.run(reply('private compiler lol'))
        asyncio.run(reply('local compiler lol'))
    finally:
        local_request.reset(token)
    assert [row.trigger_phrase_or_entity for row in jokes.list_jokes(store)] == ['local compiler']
