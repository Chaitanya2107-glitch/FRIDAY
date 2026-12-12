"""Offline lint for every expression intent and the shared status report."""

import asyncio
from datetime import datetime, timedelta

import pytest

from core.config import config
from services.automation import personality
from services.health import report
from services.mind import expression, signature, wording, writers_room

NOW = datetime(2026, 11, 24, 19, 0)
INTENTS = {
    'greeting': {}, 'thanks': {}, 'goodbye': {}, 'start': {}, 'back': {'before_leaving': 'editing the report'},
    'checkin': {'the_boss_is': 'coding', 'for_minutes': 40}, 'stress_ack': {},
    'task_done': {'name': 'DBMS revision', 'owner_report': True},
    'exam_soon': {'subject': 'Applied Physics exam', 'when': 'in 20 minutes'},
    'new': {'program': 'KiCad', 'its_window': 'PCB editor'}, 'unknown': {'name': 'KiCad'},
    'feeling': {'mood': 'steady', 'because': 'The desk is quiet', 'my_day_so_far': 'I answered two requests.'},
    'joke': {}, 'command': {'fact': 'Opened Notepad.'}, 'graph_answer': {'fact': 'The class begins at 09:00.'},
    'heads_up': {'fact': 'The assignment is due tomorrow.'},
    'mistake_owned': {'fact': 'I stopped Night Owl at step 3.'},
}


def state(band='neutral', **changes):
    return {'emotion': {'band': band}, 'character': {'traits': {'verbosity': .72}}, **changes}


@pytest.fixture(autouse=True)
def no_model(monkeypatch):
    monkeypatch.setattr(config, 'FRIDAY_LLM', 'off')
    monkeypatch.setattr('providers.failover.complete_with_failover', lambda *a, **k: pytest.fail('Style must be local'))
    personality.path.write_text('{"off": false}', encoding='utf-8')


@pytest.mark.parametrize('mood', ('calm', 'neutral', 'bright'))
def test_style_lint_every_expression_intent_and_report(mood, monkeypatch):
    assert set(INTENTS) == expression.SUPPORTED
    recent = []
    for minute, (kind, fields) in enumerate(INTENTS.items()):
        line = wording.render({'kind': kind, **fields}, 'chill', state(mood), now=NOW + timedelta(minutes=minute))
        assert signature.fits(kind, line), (kind, mood, line)
        if kind in expression.HEADS:
            head = expression.opener(line)
            assert head not in recent[-signature.VOICE['opener_window_lines']:], (kind, line)
            recent.append(head)
        if kind == 'start':
            assert line == signature.BOOT

    monkeypatch.setattr('services.mind.state.snapshot', lambda now, **kwargs: state(mood, focus=True, scene='study',
                        attention={'attention': 'both'}, due_next={'title': 'Lab report', 'due': '2026-11-24T21:00'}))
    monkeypatch.setattr('services.briefing_runtime.next_due', lambda now: None)
    monkeypatch.setattr(report, 'datetime', type('FixedClock', (datetime,), {'now': staticmethod(lambda: NOW)}))
    reports = [asyncio.run(report.handle(command)) for command in sorted(report.REPORT_COMMANDS)]
    assert len({value.message for value in reports}) == 1 and all(value.memory_message for value in reports)
    headline, due, systems, next_step = reports[0].message.splitlines()
    assert headline.endswith(', Boss.') and signature.fits('report_headline', headline)
    assert 'Lab report today at 21:00' in due and 'laptop and phone' in due
    assert 'Scene: study' in systems and 'Focus is active' in systems and 'Model: off.' in systems
    assert all(signature.fits('report_detail', line) for line in (due, systems))
    assert signature.fits('report_next_step', next_step) and next_step == 'Start with the next due item.'


def test_approved_seasoning_rate_cooldown_quiet_and_removal():
    review = lambda command: asyncio.run(writers_room.handle(command))
    pending = review('review catchphrases')
    assert pending.success and not writers_room.approved_phrases()
    assert 'No catchphrases approved' in review('show your catchphrases').message
    for row in writers_room._pending(0, catchphrases=True):
        assert review(f'approve line {row["id"]}').success
    phrases = writers_room.approved_phrases()
    assert len(phrases) == 5
    assert review('draft catchphrase done: All set!!').success is False
    assert review('draft catchphrase done: Off the workboard.').success
    assert 'Off the workboard.' not in writers_room.approved_phrases()

    def heads(index, now, **changes):
        return wording.render({'kind': 'heads_up', 'fact': f'Lab report {index} is due.'}, 'chill', state(**changes), now=now)

    raw_lines = [heads(i, NOW + timedelta(minutes=i)) for i in range(40)]
    assert raw_lines[0].endswith('Worth a pin on the board.')
    assert sum('Worth a pin on the board.' in line for line in raw_lines) == 1
    next_day = NOW + expression.COOLDOWN
    for index, blocked in enumerate(({'scene': 'sleep'}, {'scene': 'exam'}, {'focus': True}, {'quiet': True},
                                    {'rhythm': {'phase': 'asleep'}}, {'live': {'mode_name': 'focus'}},
                                    {'presence': {'state': 'asleep'}}, {'emotion': {'band': 'focused'}}), 40):
        assert not any(phrase in heads(index, next_day, **blocked) for phrase in phrases)
    assert heads(55, next_day).endswith('Worth a pin on the board.')
    assert review('remove Worth a pin on the board').success
    assert 'Worth a pin on the board.' not in review('show your catchphrases').message
    assert not any(phrase in heads(56, next_day + expression.COOLDOWN) for phrase in phrases)


def test_all_approved_phrases_share_one_rolling_interval():
    review = lambda command: asyncio.run(writers_room.handle(command))
    for phrase in ('The slate can clear.', 'Desk light holds.', 'Mark that for later.', 'Leave this on the desk.'):
        assert review(f'draft catchphrase heads-up: {phrase}').success
    for row in writers_room._pending(0, catchphrases=True):
        assert review(f'approve line {row["id"]}').success
    phrases = writers_room.approved_phrases('heads-up')
    used = []
    for count in range(35):
        line = wording.render({'kind': 'heads_up', 'fact': f'Item {count} is due tomorrow.'}, 'chill', state(),
                              now=NOW + timedelta(minutes=count))
        hits = [phrase for phrase in phrases if phrase in line]
        assert len(hits) <= 1
        if hits:
            used.append(count)
    assert len(used) == len(phrases)
    assert all(b - a >= signature.VOICE['phrase_interval_lines'] for a, b in zip(used, used[1:]))
