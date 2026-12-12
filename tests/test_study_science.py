"""Exercise the M1 worker's actual solvers and the numerical study services."""

from datetime import datetime, timedelta
from functools import cache
import math
from random import Random

import pytest

from services.science.dispatch import solve
from services.study import lab, planner, practice, simulations
from services.study.grading import check


def equivalent_answers(problem):
    value, kind = problem.expected, problem.kind
    if kind == 'roots':
        return ', '.join(map(str, value)), ' or '.join(f'x = {int(n)}' for n in reversed(value))
    if kind == 'system':
        x, y = value
        return f'({x}, {y})', f'y equals {int(y)}, x equals {int(x)}'
    if kind == 'derivative':
        return value, f"f'(x) = ({value}) + x - x"
    if kind == 'primitive':
        return value + ' + C', f'y = ({value}) + 19'
    if kind == 'balance':
        return ', '.join(map(str, value[1])), problem.result.value
    if kind == 'number':
        return str(value), f'mean equals {int(value)*2}/2'
    quantity, unit, species = value
    scale, alternate = {'m/s': (100, 'cm/s'), 'N': (1, 'kg*m/s²'), 'J': (1000, 'mJ'), 'V': (1000, 'mV'),
                        'g/mol': (.001, 'kg/mol'), 'mol/L': (1000, 'mM'), 'mol': (1000, 'mmol')}[unit]
    return f'{quantity:.3g} {unit}', f'{quantity*scale:.8g} {alternate}' + (f' of {species}' if species else '')


@pytest.mark.parametrize('topic', practice.TOPICS)
def test_each_template_has_verified_answers_over_one_thousand_seeds(topic):
    solver = cache(solve)
    for seed in range(1000):
        problem = practice.generate(topic, Random(seed), solver=solver)
        assert problem.result.verification.status == 'verified', (topic, seed)
        assert problem.result.steps and problem.prompt
        for answer in equivalent_answers(problem):
            assert problem.accepts(answer), (topic, seed, problem.prompt, problem.expected, answer)
        assert not problem.accepts('no answer')


def test_grading_checks_units_tolerance_and_symbolic_equivalence():
    assert check('1.2 km/h', 'quantity', (1/3, 'm/s', None))
    assert check('one over two meters per second', 'quantity', (.5, 'm/s', None))
    assert not check('5 kg', 'quantity', (5, 'N', None))
    assert not check('5', 'quantity', (5, 'N', None))
    assert not check('5.1 N', 'quantity', (5, 'N', None))
    assert not check('(3, 2)', 'system', (2, 3))
    assert not check('2, 2', 'roots', (2, 3))
    assert check('x = ±2', 'roots', (-2, 2))
    assert not check('(x**4)**4000', 'derivative', '8*x')
    assert not check('x**2 + x + C', 'primitive', 'x**2')


@pytest.mark.parametrize('topic', [key for key, item in practice.TOPICS.items() if item.formulas])
def test_viva_round_trips_formula_units_and_catalog_conditions(topic):
    for formula in practice.TOPICS[topic].formulas:
        for stage in range(3):
            problem = practice.viva(topic, Random(3), stage, formula_id=formula)
            sample = problem.expected if stage == 1 else problem.expected[0]
            assert problem.accepts(sample), (topic, formula, stage, sample)
            assert problem.result.steps
    force = practice.viva('newton', Random(1), 0, formula_id='force')
    assert force.accepts('F=ma') and force.accepts('F equals m a') and force.accepts('a=F/m')
    assert not force.accepts('F=m/a')


def test_beta_updates_and_decays_back_to_prior():
    wrong = practice.updated(None, False, 0)
    right = practice.updated(None, True, 0)
    assert practice.weakness(wrong, 0) == pytest.approx(2/3)
    assert practice.weakness(right, 0) == pytest.approx(1/3)
    assert practice.weakness(wrong, 30 * 86400) == .6
    assert practice.weakness(practice.updated(wrong, True, 30 * 86400), 30 * 86400) < .5


def fixture_week():
    now = datetime(2026, 11, 30, 7, 50)
    exams = [planner.Exam('physics', 'Physics', datetime(2026, 12, 3, 11), ('kinematics', 'newton'), .77),
             planner.Exam('chemistry', 'Chemistry', datetime(2026, 12, 4, 11), ('stoichiometry', 'molarity'), .52),
             planner.Exam('math', 'Mathematics', datetime(2026, 12, 7, 9), ('quadratics', 'derivatives'), .30)]
    classes = lambda day: [{'start': '08:00', 'end': '09:00'}, {'start': '10:00', 'end': '15:00'}] if day.weekday() < 5 else []
    busy = [(datetime(2026, 11, 30, 9), datetime(2026, 11, 30, 9, 30))]
    return now, exams, classes, busy


def test_fixture_week_respects_classes_sleep_breaks_daily_limit_and_exam():
    now, exams, classes, busy = fixture_week()
    options = dict(maximum=30, rest=10, daily=45, sleep=('22:00', '08:00'))
    blocks, unplaced = planner.allocate(exams, now, classes, busy=busy, **options)
    assert blocks and not unplaced and blocks[0].exam.id == 'physics'
    assert {block.exam.id for block in blocks} == {exam.id for exam in exams}
    totals, previous = {}, now - timedelta(minutes=10)
    for block in blocks:
        day = block.start.date()
        assert block.start >= previous + timedelta(minutes=10)
        assert planner.clock(day, '08:00') <= block.start < block.end <= min(planner.clock(day, '22:00'), block.exam.due)
        assert 0 < block.minutes <= 30
        assert all(block.end <= a or b <= block.start for a, b in busy)
        assert all(block.end <= planner.clock(day, row['start']) or planner.clock(day, row['end']) <= block.start for row in classes(day))
        totals[day] = totals.get(day, 0) + block.minutes
        previous = block.end
    assert max(totals.values()) <= 45
    redone, _ = planner.allocate(exams, now, classes, busy=busy, completed={'physics': 30}, **options)
    assert sum(b.minutes for b in redone if b.exam.id == 'physics') == sum(b.minutes for b in blocks if b.exam.id == 'physics') - 30


def test_planner_reports_unplaced_minutes_and_honours_daytime_sleep():
    now = datetime(2026, 11, 30, 8)
    exam = planner.Exam('math', 'Math', now + timedelta(minutes=20), ('systems',), .5)
    found, missing = planner.allocate([exam], now, lambda _: [], sleep=('07:00', '18:00'))
    assert not found and missing == {'math': 135}
    later = planner.Exam('math', 'Math', now + timedelta(hours=12), ('systems',), .5)
    found, _ = planner.allocate([later], now, lambda _: [], sleep=('07:00', '18:00'))
    assert found and all(block.start.hour >= 18 for block in found)


def test_lab_statistics_propagation_fit_and_significant_figures():
    report = lab.analyze('x,y,uy\n1.00,1.0,.20\n2.00,3.0,.20\n3.00,2.0,.20\n4.00,5.0,.20',
                         instrument_x='.10', formula='r = y/x')
    y, x = report.summary['y'], report.summary['x']
    assert y.mean == 2.75 and y.sd == pytest.approx(math.sqrt(8.75/3))
    assert y.se == pytest.approx(y.sd/2) and y.uncertainty == pytest.approx(math.hypot(y.se, .10))
    assert report.propagated == pytest.approx((1.1, math.hypot(y.uncertainty/2.5, 2.75*x.uncertainty/2.5**2)))
    assert report.fit.slope == pytest.approx(1.1) and report.fit.intercept == pytest.approx(0, abs=1e-12)
    assert report.fit.slope_se == pytest.approx(math.sqrt(.27))
    assert report.fit.intercept_se == pytest.approx(math.sqrt(2.025))
    assert lab.estimate(1.094, .213) == '1.09 ± 0.21'
    assert lab.estimate(3, 0, -2) == '3.00 ± 0'
    assert lab.analyze('1,2\n2,5').fit.slope_se is None
    assert lab.analyze('1,2\n1,5').fit is None
    assert lab.analyze('1,2\n2,2\n3,2').fit.slope == 0
    for text in ('1\nNaN', 'x,y\n1,2\n1', 'y,uy\n1,-.1\n2,.1', '1e300\n2e300'):
        with pytest.raises(ValueError):
            lab.analyze(text)


def test_lab_exports_png_and_markdown_to_chosen_folder(tmp_path, monkeypatch):
    monkeypatch.setenv('MPLCONFIGDIR', str(tmp_path / 'mpl'))
    report = lab.analyze('x,y\n1,1\n2,3\n3,8')
    first, second = (lab.save(report, tmp_path) for _ in range(2))
    assert first != second and first.parent == second.parent == tmp_path / 'Lab'
    assert {p.name for p in first.iterdir()} == {'report.md', 'graph.png'}
    assert (first / 'graph.png').read_bytes().startswith(b'\x89PNG\r\n\x1a\n')
    text = (first / 'report.md').read_text(encoding='utf-8')
    for section in ('Aim', 'Apparatus', 'Readings', 'Calculations', 'Graph', 'Result', 'Sources of error'):
        assert '## ' + section in text
    assert 'graph.png' in text and '| 1 | 1 |' in text


def test_all_simulation_metrics_against_closed_form_results():
    g = 9.80665
    projectile = simulations.setup('projectile at twenty metres per second and forty five degrees', solver=solve)
    duration = 2 * 20 / math.sqrt(2) / g
    assert projectile.metrics['Range'][0] == pytest.approx(20**2 / g)
    assert projectile.metrics['Peak'][0] == pytest.approx(20**2 / (4*g))
    assert projectile.duration == pytest.approx(duration)
    assert projectile.point(duration/2) == pytest.approx((projectile.metrics['Range'][0]/2, projectile.metrics['Peak'][0]))
    assert projectile.point(duration*2)[1] == 0
    pendulum = simulations.setup('pendulum at 2 m and 8 degrees', solver=solve)
    assert pendulum.duration == pytest.approx(math.tau * math.sqrt(2/g))
    assert pendulum.point(pendulum.duration/4) == pytest.approx((0, -2))
    rc = simulations.setup('rc circuit with 2 kohm, 50 uF, 6 V', solver=solve)
    assert rc.duration == pytest.approx(.5)
    assert rc.point(.1)[1] == pytest.approx(.0003*(1-math.exp(-1)))
    orbit = simulations.setup('simple orbit at 7000 km', solver=solve)
    assert orbit.duration == pytest.approx(math.tau*math.sqrt(7e6**3/3.986004418e14))
    assert orbit.point(orbit.duration/4) == pytest.approx((0, 7e6), abs=1e-7)
