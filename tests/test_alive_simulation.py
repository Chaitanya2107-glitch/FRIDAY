from dataclasses import replace

from scripts.simulate_alive import DAYS, JOKE, replay, warnings


def test_seeded_replay_uses_real_producers_within_shared_budget():
    days = replay(42)
    assert days == replay(42)
    assert len(days) == DAYS
    assert all((after.date - before.date).days == 1 for before, after in zip(days, days[1:]))
    assert all(day.proposed == day.spoken + day.visible + day.blocked for day in days)
    assert all(day.spoken + day.visible <= day.budget for day in days)
    assert all(day.mood and day.bond_tier == days[0].bond_tier for day in days)
    assert any(day.blocked for day in days)
    assert len({arm for day in days for arm in day.arms}) > 2
    assert any(day.bets for day in days)
    for feature in (JOKE, 'odds', 'push', 'dream', 'wagers'):
        assert any(day.delivered[feature] for day in days)
    assert any('nicknames never surfaced' in warning for warning in warnings(days))
    assert not any('exceeded' in warning for warning in warnings(days))
    assert any('exceeded' in warning for warning in warnings([replace(days[0], budget=0)]))


def test_quiet_day_replay_still_tracks_signals_and_withholds(tmp_path):
    config = tmp_path / 'alive.json'
    config.write_text('{"policy":{"quiet_day":true}}', encoding='utf-8')
    days = replay(42, cold_start=True, config=config)
    assert days[0].bond_tier == 0
    assert all(day.budget == 0 and day.visible == day.spoken == 0 for day in days)
    assert any(day.blocked for day in days)
    assert any(day.dreams for day in days)

