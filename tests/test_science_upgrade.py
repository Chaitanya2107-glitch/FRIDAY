import asyncio
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from services import failure_log, source_guard, upgrade
from tools.upgrade import gate

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 11, 29, tzinfo=timezone.utc)
FIXTURE = ROOT / 'tests' / 'fixtures' / 'upgrade' / 'failures.jsonl'


def test_logged_fields_and_local_redaction(tmp_path, monkeypatch):
    from core.config import config

    monkeypatch.setattr(config, 'MEMORY_DIR', tmp_path)
    monkeypatch.setattr(config, 'FAILURE_LOG_REDACT', True)
    monkeypatch.setattr(config, 'FAILURE_LOG_NAMES', 'niko')
    failure_log.append('Ask Ada Lovelace or niko at 17:30, token=example_secret',
                       'intent', 'match 12', 'unknown', now=NOW)
    raw = failure_log.path().read_text(encoding='utf-8')
    row = json.loads(raw)
    assert set(row) == {'input', 'area', 'attempted', 'reason', 'timestamp'}
    assert row['timestamp'] == NOW.isoformat()
    assert row['area'] == 'intent' and row['reason'] == 'unknown'
    assert row['attempted'] == 'match [number]'
    assert '[name]' in row['input'] and '[number]' in row['input']
    assert all(word not in row['input'] for word in ('Ada', 'Lovelace', 'niko', '17', '30', 'example_secret'))


def test_week_groups_rank_and_include_source_examples(tmp_path, monkeypatch):
    (tmp_path / 'docs').mkdir()
    monkeypatch.setattr(source_guard, 'ROOT', tmp_path)
    groups = upgrade.cluster(upgrade.evidence(FIXTURE, NOW))
    assert [('science', 4), ('intent', 3)] == [(group['area'], len(group['rows'])) for group in groups]
    report = upgrade.make(FIXTURE, now=NOW)
    assert report == tmp_path / 'docs/work_orders/2026-11-29.md'
    raw = report.read_text(encoding='utf-8')
    assert 'Read the relevant modules before making edits' in raw
    assert 'Keep every existing passing test passing' in raw
    assert 'Work out inverse Laplace of 12/(s+4)' in raw
    assert 'Show deadlines between Monday and Friday' in raw
    assert 'old coins' not in raw and 'undated M1' not in raw
    rendered = [json.loads(block.split('```', 1)[0].split('\n\n', 1)[1])
                for block in raw.split('```text\n')[1:]]
    assert [len(group) for group in rendered] == [3, 3]
    with pytest.raises(FileExistsError):
        upgrade.make(FIXTURE, now=NOW)


def test_upgrade_commands_are_local(tmp_path, monkeypatch):
    (tmp_path / 'docs').mkdir()
    monkeypatch.setattr(source_guard, 'ROOT', tmp_path)
    monkeypatch.setattr(upgrade, 'failure_path', lambda: FIXTURE)
    report = asyncio.run(upgrade.try_command('Make a work order', remote=True))
    assert report.success is False and not (tmp_path / 'docs' / 'work_orders').exists()
    report = asyncio.run(upgrade.try_command('what could I not do this week?'))
    assert report.success
    report = asyncio.run(upgrade.try_command('make a work order'))
    assert report.success and len(list((tmp_path / 'docs' / 'work_orders').glob('*.md'))) == 1


def test_gate_catches_broken_solver_failing_golden_and_removed_test(tmp_path):
    suite = tmp_path / 'test_gate_fixture.py'
    suite.write_text('from dataclasses import replace\nfrom services.science.dispatch import solve\n'
                     'def test_linear_solver():\n'
                     '    assert replace(solve("2x=4"), value="x = 3").value == "x = 2"\n', encoding='utf-8')
    old = {key: {} for key in gate.SUITES}
    full = gate.run('fixture', ('--rootdir', str(tmp_path), '-o', f'pythonpath={ROOT}', str(suite)), tmp_path)
    solver, = full
    old['full'] = {solver: 'passed', 'another_test::test_retained': 'passed'}
    old['golden'] = {'test_golden::test_case': 'passed'}
    now = {**old, 'full': full, 'golden': {'test_golden::test_case': 'skipped'}}
    report = '\n'.join(gate.compare(now, old))
    assert solver in report and '1 missing tests' in report and 'golden: pass rate fell' in report
    with pytest.raises(ValueError, match='did not complete'):
        gate.results(tmp_path / 'fixture.xml', 2)


def test_gate_baseline_changes_only_on_accept(monkeypatch, tmp_path):
    baseline = tmp_path / 'baseline.json'
    env = {name: {'test_cases::test_solver': 'passed'} for name in gate.SUITES}
    monkeypatch.setattr(gate, 'run', lambda name, args, directory: env[name])
    args = ['--baseline', str(baseline)]
    assert gate.main(args) == 1 and not baseline.exists()
    assert gate.main([*args, '--accept']) == 0
    original = baseline.read_bytes()
    env['golden'] = {'test_cases::test_solver': 'skipped'}
    assert gate.main([*args, '--accept']) == 1 and baseline.read_bytes() == original
    env['golden']['test_cases::test_solver'] = 'passed'
    env['golden']['test_cases::test_added'] = 'passed'
    assert gate.main(args) == 0 and baseline.read_bytes() == original


def test_runtime_audit_blocks_source_writes(tmp_path):
    source = tmp_path / 'source.py'
    source.write_text('original', encoding='utf-8')
    (tmp_path / 'docs').mkdir()
    code = '''
from datetime import date
from pathlib import Path
import os, sqlite3, sys
from services import source_guard

guard = source_guard
guard.ROOT = Path(sys.argv[1]).resolve()
source = guard.ROOT / 'source.py'
guard.install()
for write in (lambda: source.write_text('modified'), lambda: source.unlink(),
              lambda: source.replace(guard.ROOT / 'other.py'),
              lambda: os.open(source, os.O_RDWR), lambda: sqlite3.connect(guard.ROOT / 'source.db'),
              lambda: (guard.ROOT / 'plugins' / 'generated').mkdir(parents=True),
              lambda: (guard.ROOT / 'memory' / 'mind' / 'signature.json').write_text('modified')):
    try:
        write()
    except PermissionError:
        continue
    raise AssertionError('A write into source was allowed.')
for command in (['codex.exe'], ['git.exe', '-C', str(guard.ROOT), 'commit'], ['git.exe', 'merge', 'main']):
    try:
        sys.audit('subprocess.Popen', command[0], command, None, None)
    except PermissionError:
        continue
    raise AssertionError('A prohibited developer command was allowed.')
sys.audit('subprocess.Popen', 'git.exe', ['git.exe', 'status'], None, None)
state = guard.ROOT / 'memory' / 'data.json'
state.parent.mkdir()
state.write_text('{}')
with guard.work_order_file(date(2026, 11, 29)) as work:
    work.parent.mkdir(parents=True)
    work.write_text('draft')
try:
    work.write_text('modified')
except PermissionError:
    pass
else:
    raise AssertionError('Unscoped write into docs succeeded.')
assert source.read_text() == 'original'
'''
    execution = subprocess.run([sys.executable, '-B', '-c', code, str(tmp_path)], cwd=ROOT,
                               capture_output=True, text=True, timeout=30, check=False)
    assert execution.returncode == 0, execution.stderr
