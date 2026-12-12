"""Study entry points, owned work and clipboard actions with local fixtures."""

import asyncio
from dataclasses import asdict
from datetime import datetime, timedelta
import json
from pathlib import Path
import shutil
import threading
from types import SimpleNamespace

import pytest

from plugins.study import plans
from services.study import commands
from tests.smart_clipboard_support import FakeAPI, setup_clipboard

NOW = datetime(2030, 1, 7, 8, 1)


class StudyAPI(FakeAPI):
    def _active(self):
        assert not self.stop_event.is_set()


def _schedule():
    from services.proactive import deadlines, timetable

    timetable.path.write_text(json.dumps([dict(day='monday', start='09:00', end='10:00', subject='Physics', room=None)]), encoding='utf-8')
    deadlines.path.write_text(json.dumps([
        dict(id='k', what='Kinematics exam', due='2030-01-09T11:00', kind='exam', subject='Physics'),
        dict(id='q', what='Quadratics exam', due='2030-01-10T10:00', kind='exam', subject='Mathematics'),
        dict(id='m', what='Molarity assignment', due='2030-01-08T10:00', kind='assignment', subject='Chemistry'),
        dict(id='d', what='Chemistry exam', due='2030-01-08T12:00', kind='exam', subject='Chemistry', done=True),
    ]), encoding='utf-8')


@pytest.fixture
def study_host(tmp_path, monkeypatch):
    from services import plugin_runtime
    from services.plugin_manager import PluginManager

    source = Path(__file__).resolve().parents[1] / 'plugins' / 'study'
    shutil.copytree(source, tmp_path / 'plugins' / 'study', ignore=shutil.ignore_patterns('__pycache__'))
    manager = PluginManager(plugins_dir=tmp_path / 'plugins', data_root=tmp_path / 'local-study')
    manager.scan()
    study = manager.get_service('study')
    assert study is not None, manager.list_plugins()
    monkeypatch.setattr(plugin_runtime, '_manager', manager)
    try:
        yield study
    finally:
        manager.close()


def test_private_commands_work_through_chat_voice_and_plugin_with_model_off(study_host, monkeypatch, fake_gateway):
    from interfaces.api.routes import chat, voice
    from providers import failover, registry
    from services.automation import intent
    from services.voice import speaker

    fake_gateway.use('off')
    spoken = []
    real_windows = study_host.windows
    monkeypatch.setattr(real_windows, 'open', lambda mode, payload: spoken.append((mode, payload)))
    monkeypatch.setattr(voice, '_speak_in_background', lambda text, **opts: spoken.append((text, opts)))
    monkeypatch.setattr(speaker, 'needs_confirmation', lambda _: False)

    def forbidden(*args, **kwargs):
        pytest.fail('A study command tried model, retrieval or history access.')

    for module in (chat, voice):
        for name in ('build_file_context', 'build_search_context', 'ask_about_screen', 'complete_with_failover'):
            monkeypatch.setattr(module, name, forbidden)
    monkeypatch.setattr(chat._memory, 'save_message', forbidden)
    monkeypatch.setattr(failover, 'complete_with_failover', forbidden)
    monkeypatch.setattr(registry, 'get_provider', forbidden)
    send = lambda message: asyncio.run(chat.chat(chat.ChatRequest(message=message, speak=False)))
    result = send('quiz me on quadratics')
    assert result.private and result.provider == 'local' and result.action_success and 'real roots' in result.response
    roots = study_host.quiz.problem.expected
    answer = 'my answer is ' + ' or '.join(str(int(n)) for n in roots)
    voice_result = asyncio.run(voice._reply(answer, voice.VoiceRequest(speak=True)))
    assert voice_result.private and voice_result.action_success and voice_result.transcription == ''
    assert 'Correct.' in voice_result.response and 'Working:' in voice_result.response
    assert voice_result.computation['verification']['status'] == 'verified'
    assert spoken[-1][1] == {'cache': False, 'local_only': True}
    assert study_host.beliefs()['quadratics']['right'] == 1
    assert 'No study' not in send('study help').response
    direct = asyncio.run(intent.try_system_action('ten questions on kinematics', 'off'))
    assert direct.success and len(study_host.quiz.topics) == 10
    assert send('viva prep on Newton’s laws').action_success and study_host.quiz.formula in {'force', 'third_law'}
    readings = 'x,y\n0.1,2.0\n0.2,4.0'
    assert send('Lab mode:\n' + readings).action_success and spoken[-1] == ('lab', {'readings': readings})
    opened = asyncio.run(voice._reply('Lab mode.', voice.VoiceRequest(speak=False)))
    assert opened.private and opened.action_success and spoken[-1] == ('lab', {'readings': ''})
    token = intent.remote_request.set(True)
    try:
        assert not send('lab mode').action_success
        assert spoken[-1] == ('lab', {'readings': ''})
    finally:
        intent.remote_request.reset(token)


def test_quiz_count_routes_actual_numbers_only():
    assert commands.match('I have questions about my job') is None
    assert commands.match('Ten questions on kinematics.')[0] == 'count'


def test_exam_and_weak_quizzes_prioritize_schedule_and_beliefs(study_host, monkeypatch):
    _schedule()
    from services.study.practice import updated

    monkeypatch.setattr(study_host, 'clock', lambda: NOW)
    study_host.api.settings.set('quiz_beliefs', {'stoichiometry': updated(None, False, NOW.timestamp())})
    result = study_host.command(commands.match('quiz me on what I am weak at'))
    assert result['ok'] and study_host.quiz.topics[0] == 'stoichiometry'
    result = study_host.command(commands.match('quiz me for my exams'))
    assert result['ok'] and study_host.quiz.topics[:2] == ('kinematics', 'quadratics')
    assert set(study_host.quiz.topics) == {'kinematics', 'quadratics'}


def test_calendar_confirmation_is_explicit_and_rechecks_timetable():
    from services.college import catalogs
    from services.proactive import timetable

    _schedule()
    api = StudyAPI()
    plan = plans.Plans(api, lambda: {}, clock=lambda: NOW)
    plan.refresh((30, 10, 60))
    first = plan.block()
    with pytest.raises(ValueError, match='Review'):
        plan.confirm()
    plan.review(first)
    assert not catalogs.events()['items']
    with pytest.raises(ValueError, match='Review'):
        plan.confirm('wrong-token')
    rows = json.loads(timetable.path.read_text(encoding='utf-8'))
    rows.append(dict(day='monday', start=f'{first.start:%H:%M}', end=f'{first.end:%H:%M}', subject='New lecture', room=None))
    timetable.path.write_text(json.dumps(rows), encoding='utf-8')
    with pytest.raises(ValueError, match='changed'):
        plan.confirm()
    assert not catalogs.events()['items']
    plan.refresh()
    revised = plan.block()
    assert revised.start != first.start
    plan.review(revised)
    assert 'Add to calendar' in [a['label'] for a in api.cards[-1]['actions']]
    confirmation = plan.pending[0]
    assert 'Added to College Schedules' in plan.confirm(confirmation)
    saved = catalogs.events()['items']
    assert len(saved) == 1 and saved[0]['start'] == f'{revised.start:%H:%M}'
    plan.refresh()
    assert any(block.saved and block.id == revised.id for block in plan.blocks)
    with pytest.raises(ValueError):
        plan.confirm(confirmation)
    assert catalogs.events()['items'] == saved


def test_focus_completion_missed_block_and_p6_hint_replan():
    from services.college import catalogs

    _schedule()
    time = [NOW]
    api = StudyAPI()
    plan = plans.Plans(api, lambda: {}, clock=lambda: time[0])
    plan.refresh((30, 10, 60))
    first = plan.block()
    assert plan.coaching_hint({'title': 'Practice physics', 'source': {'kind': 'focus', 'category': 'study'}}, NOW)
    assert not plan.coaching_hint({'title': 'Walk', 'source': {'kind': 'steps'}}, NOW)
    time[0] = first.start
    started = []
    api.services['focus'] = SimpleNamespace(start=lambda minutes, label, owner: started.append((minutes, owner)) or {'ok': True, 'text': label})
    assert plan.start(first).startswith('Study') and started == [(first.minutes, 'study:' + first.id)]
    plan = plans.Plans(api, lambda: {}, clock=lambda: time[0])  # Study plugin reloads while Focus is running.
    time[0] = first.end
    plan.focus_done({'plugin_id': 'focus', 'payload': {'owner': 'study:' + first.id, 'phase': 'focus', 'completed': True,
                                                      'elapsed_s': first.minutes * 60}})
    assert plan._outcomes()[first.id]['status'] == 'finished'
    assert all(b.id != first.id for b in plan.blocks)
    missed = plan.block()
    plan.record(missed, 'missed')
    assert plan._outcomes()[missed.id]['status'] == 'missed'
    assert all(b.id != missed.id for b in plan.blocks)
    elapsed = plan.blocks[0]
    time[0] = elapsed.end + timedelta(seconds=1)
    plan.tick()
    assert all(b.id != elapsed.id for b in plan.blocks)
    assert not catalogs.events()['items']


def test_study_recovers_finished_focus_from_history_after_plugin_load():
    _schedule()
    api = StudyAPI()
    time = [NOW]
    plan = plans.Plans(api, lambda: {}, clock=lambda: time[0])
    plan.refresh((30, 10, 60))
    first = plan.block()
    time[0] = first.start
    timer = SimpleNamespace(start=lambda *args, **kwargs: {'ok': True, 'text': 'Started', 'data': {'session_id': 'timer-1'}},
        snapshot=lambda: {'owner': None}, lock=threading.RLock(), data={'history': []})
    api.services['focus'] = timer
    assert plan.start(first) == 'Started'
    timer.data['history'].append({'session_id': 'timer-1', 'completed': True, 'minutes': first.minutes})
    time[0] = first.end
    restored = plans.Plans(api, lambda: {}, clock=lambda: time[0])
    restored.tick()
    assert restored._outcomes()[first.id]['minutes'] == first.minutes
    assert api.settings['running_block'] is None
    assert all(block.id != first.id for block in restored.blocks)


def test_unreadable_timetable_does_not_become_free_time():
    from services.proactive import timetable

    _schedule()
    timetable.path.write_text('{"not": "a schedule"}', encoding='utf-8')
    with pytest.raises(ValueError, match='unreadable'):
        plans.Plans(StudyAPI(), lambda: {}, clock=lambda: NOW).refresh()


CLIPBOARD_SAMPLES = {
    'math': ['3x+5=20', 'x²−5x+6=0', 'x+y=3;x-y=1', '2x=2\n3y=6', 'x/2=7', 'x^2=4', '2*x+1=1',
             'calculate 1+2', 'solve 2*x=3', 'y+y=6'],
    'units': ['5 km to miles', '36 km/h to m/s', '1.2e3 Pa', '9.8 m/s²', '120 Ω', '72 F', '5 N', '1 ms', '1 MiB in B', '2 kg*m/s'],
    'chem_formula': ['H2O', 'NaCl', 'O2', 'Al2O3', 'CaCO3', 'H₂O', 'C6H12O6', 'Ca(OH)2', 'CuSO4·5H2O', 'KCl'],
    'chem_reaction': ['H2 + O2 -> H2O', 'N2+H2→NH3', 'Na + Cl2 -> NaCl', 'CaCO3 -> CaO + CO2', 'Al + O2 -> Al2O3',
                      'Fe + O2 -> Fe2O3', 'Mg + O2 = MgO', '2H2 + O2 -> 2H2O', 'CO + O2 -> CO2', 'CH4+O2->CO2+H2O'],
    'lab_table': ['1\n2\n3', 'x,y\n0,1\n1,2', '1\t2\n3\t4', 'y,uy\n1,.1\n2,.2', '1 2 .1 .2\n2 4 .1 .2',
                  '1e-3\n2e-3', '1, 3\r\n2, 6', '0.00 0.00\n0.20 1.20', 'x y uy\n1 3 .04\n2 5 .04', '−1\n2'],
    None: ['42', '3.14', 'x=unknown', '2026/11/27', '5 kg to m', '1 2\n3', '3 m nonsense', '4 kg of nonsense',
           'x,y\n1,2\nthree,four', 'Xx2ZZ9'],
}


def test_sixty_clipboard_samples_and_offline_actions():
    controller, api, source, _, now = setup_clipboard()
    for expected, samples in CLIPBOARD_SAMPLES.items():
        for sample in samples:
            detector, _ = controller.registry.classify(sample)
            assert (detector.name if detector else None) == expected, sample
    opened = []
    api.services['study'] = SimpleNamespace(open_lab=opened.append)
    for text, button in [('x+y=3\nx-y=1', 'Solve with steps'), ('36 km/h to m/s', 'Convert'),
                         ('CaCO3', 'Molar mass'), ('Mg + O2 -> MgO', 'Balance'), ('1\t2\n3\t4\n5\t6', 'Lab mode')]:
        source.copy(text)
        controller.poll()
        chip = next(item for item in api.cards[-1]['actions'] if item['label'] == button)
        assert controller.perform(chip['payload'])['ok']
        assert api.cards[-1]['computation']['verification']['status'] == 'verified'
        assert 'Working:' in api.cards[-1]['body']
        now[0] += 4
    assert opened == ['1\t2\n3\t4\n5\t6']
    source.copy('H2O')
    controller.poll()
    chip = next(a for a in api.cards[-1]['actions'] if a['label'] == 'Balance')
    controller.perform(chip['payload'])
    assert 'complete reaction' in api.cards[-1]['body']
    assert api.cards[-1]['computation']['verification']['status'] == 'unverified'


def test_simulation_window_cancels_its_only_pending_frame(monkeypatch):
    import tkinter as tk
    from tkinter import ttk
    from interfaces.study_window import _simulation
    from services.science.dispatch import solve
    from services.study.simulations import setup

    pending, protocols, destroyed = {}, {}, []
    def after(delay, callback):
        assert delay == 80
        pending['frame'] = callback
        return 'frame'
    root = SimpleNamespace(title=lambda _: None, resizable=lambda *_: None, bind=lambda *_: None,
        protocol=protocols.__setitem__, after=after, after_cancel=pending.pop, destroy=lambda: destroyed.append(True))
    widget = SimpleNamespace(pack=lambda **_: None, create_line=lambda *_, **kw: 1,
                             create_oval=lambda *_, **kw: 2, coords=lambda *_: None)
    for module, name in ((tk, 'Canvas'), (ttk, 'Frame'), (ttk, 'Label'), (ttk, 'Button')):
        monkeypatch.setattr(module, name, lambda *a, **kwargs: widget)
    _simulation(root, asdict(setup('pendulum', solver=solve)))
    assert set(pending) == {'frame'}
    pending.pop('frame')()
    assert set(pending) == {'frame'}
    protocols['WM_DELETE_WINDOW']()
    assert not pending and destroyed == [True]
