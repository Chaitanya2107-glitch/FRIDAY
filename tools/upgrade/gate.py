"""Run and compare the owner's regression suites. FRIDAY never imports this tool."""

import argparse
import json
import os
import subprocess
import sys
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[2]
SUITES = {
    'full': ('tests',),
    'golden': ('--llm-off', 'tests/test_science_golden.py'),
    'llm-off': ('--llm-off', 'tests'),
    'style': ('--llm-off', 'tests/test_voice_style.py'),
}


def results(report, exit_code):
    cases = {}
    for case in ET.parse(report).iter('testcase'):
        key = f"{case.attrib['classname']}::{case.attrib['name']}"
        status = ('failed' if case.find('failure') is not None or case.find('error') is not None
                  else 'skipped' if case.find('skipped') is not None else 'passed')
        if key in cases and cases[key] != status:
            cases[key] = 'failed'
        else:
            cases[key] = status
    if exit_code not in (0, 1) or not cases or (exit_code == 1 and 'failed' not in cases.values()):
        raise ValueError(f'pytest did not complete (exit {exit_code})')
    return cases


def run(name, args, folder):
    report, log = folder / f'{name}.xml', folder / f'{name}.log'
    environment = os.environ.copy()
    environment.pop('PYTEST_ADDOPTS', None)
    with log.open('w', encoding='utf-8') as output:
        execution = subprocess.run([sys.executable, '-B', '-m', 'pytest', '-q', '-p', 'no:cacheprovider',
                                    '--basetemp', str(folder / name), '--junitxml', str(report), *args],
                                   cwd=ROOT, env=environment, stdout=output, stderr=subprocess.STDOUT, check=False)
    try:
        return results(report, execution.returncode)
    except (OSError, ET.ParseError, ValueError, KeyError) as error:
        tail = '\n'.join(log.read_text(encoding='utf-8', errors='replace').splitlines()[-15:])
        raise ValueError(f'{name}: {error}\n{tail}') from error


def compare(current, previous):
    problems = []
    for name in SUITES:
        now, before = current[name], previous[name] if previous else {}
        missing = before.keys() - now.keys()
        worse = sorted(key for key, status in now.items()
                       if (status == 'failed' and before.get(key) != 'failed')
                       or (status != 'passed' and before.get(key) == 'passed'))
        if missing:
            problems.append(f'{name}: {len(missing)} missing tests ({min(missing)})')
        if worse:
            problems.append(f'{name}: {len(worse)} new regressions ({worse[0]})')
        if before and name == 'golden' and (list(now.values()).count('passed') * len(before)
                                            < list(before.values()).count('passed') * len(now)):
            problems.append('golden: pass rate fell')
    return problems


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--accept', action='store_true', help='Save a passing run as the new baseline.')
    parser.add_argument('--baseline', type=Path, default=ROOT / 'memory' / 'computation' / 'upgrade_baseline.json')
    args = parser.parse_args(argv)
    try:
        previous = json.loads(args.baseline.read_text(encoding='utf-8')) if args.baseline.exists() else None
        if previous is not None and (not isinstance(previous, dict) or set(previous) != set(SUITES) or any(
                not isinstance(cases, dict) or not cases or any(status not in ('passed', 'skipped', 'failed')
                                                               for status in cases.values()) for cases in previous.values())):
            raise ValueError('Baseline data is incomplete or invalid.')
        with TemporaryDirectory(prefix='friday-upgrade-gate-') as directory:
            folder = Path(directory)
            # The two full runs are sequential because they share native desktop resources.
            with ThreadPoolExecutor(max_workers=2) as pool:
                smaller = {name: pool.submit(run, name, SUITES[name], folder) for name in ('golden', 'style')}
                current = {name: run(name, SUITES[name], folder) for name in ('full', 'llm-off')}
                current.update({name: job.result() for name, job in smaller.items()})
        for name, cases in current.items():
            counts = [list(cases.values()).count(status) for status in ('passed', 'failed', 'skipped')]
            print(f'{name}: {counts[0]} passed, {counts[1]} failed, {counts[2]} skipped')
        problems = compare(current, previous)
        if previous is None and not args.accept:
            problems.append('No accepted baseline. Use --accept after reviewing a clean run.')
        if problems:
            print('FAIL\n' + '\n'.join(problems))
            return 1
        if args.accept:
            args.baseline.parent.mkdir(parents=True, exist_ok=True)
            temporary = args.baseline.with_suffix('.tmp')
            temporary.write_text(json.dumps(current, sort_keys=True, indent=2) + '\n', encoding='utf-8')
            temporary.replace(args.baseline)
        print('PASS' + (' — baseline saved' if args.accept else ''))
        return 0
    except (OSError, ValueError) as error:
        print(f'FAIL — {error}')
        return 1


if __name__ == '__main__':
    sys.exit(main())
