"""Random, locally verified exercises and topic selection for science study."""

from dataclasses import dataclass
import math
import random
import re

from services.science import EngineResult, compute
from .grading import check, measurement, number


@dataclass(frozen=True)
class Topic:
    name: str
    subject: str
    aliases: tuple[str, ...] = ()
    formulas: tuple[str, ...] = ()


TOPICS = {
    'linear': Topic('Linear equations', 'math', ('linear', 'linear equation')),
    'quadratics': Topic('Quadratics', 'math', ('quadratic', 'quadratic equations', 'quadratic equation')),
    'systems': Topic('Systems of equations', 'math', ('systems', 'simultaneous equations', 'linear systems')),
    'derivatives': Topic('Derivatives', 'math', ('differentiation', 'derivative')),
    'integrals': Topic('Integrals', 'math', ('integration', 'integral', 'antiderivatives')),
    'kinematics': Topic('Kinematics', 'physics', ('motion',), ('velocity', 'position')),
    'newton': Topic("Newton's laws", 'physics', ('newton', 'newtons laws', 'newton laws', 'newton s laws', 'laws of motion'), ('force', 'third_law')),
    'energy': Topic('Energy', 'physics', ('kinetic energy', 'work and energy'), ('kinetic',)),
    'circuits': Topic('Circuits', 'physics', ('ohms law', 'ohm s law', 'electricity', 'electric circuits'), ('ohm',)),
    'molar_mass': Topic('Molar mass', 'chemistry', ('molecular weight',)),
    'balancing': Topic('Balancing reactions', 'chemistry', ('balancing', 'balance equations', 'balancing equations', 'chemical equations')),
    'stoichiometry': Topic('Stoichiometry', 'chemistry', ('mole ratios',)),
    'molarity': Topic('Molarity', 'chemistry', ('concentration',)),
    'statistics': Topic('Statistics', 'math', ('stats', 'mean', 'averages', 'data analysis')),
}

_COMPOUNDS = ('H2O', 'CO2', 'NH3', 'NaCl', 'CaCO3', 'KNO3', 'MgCl2', 'Ca(OH)2', 'Na2CO3', 'C6H12O6')
_REACTIONS = (
    (('H2', 'O2'), ('H2O',)), (('N2', 'H2'), ('NH3',)), (('Al', 'O2'), ('Al2O3',)),
    (('Fe', 'O2'), ('Fe2O3',)), (('Mg', 'O2'), ('MgO',)), (('C2H6', 'O2'), ('CO2', 'H2O')),
    (('Na2CO3', 'HCl'), ('NaCl', 'H2O', 'CO2')), (('CaCO3',), ('CaO', 'CO2')),
)
_SUBJECTS = {'math': ('math', 'maths', 'mathematics', 'algebra', 'calculus'),
             'physics': ('physics', 'phys', 'mechanics'), 'chemistry': ('chem', 'chemistry')}
_SYMBOLS = {'velocity': 'v', 'initial_velocity': 'u', 'acceleration': 'a', 'time': 't', 'displacement': 's',
            'force': 'f', 'mass': 'm', 'reaction_force': 'r', 'action_force': 'f', 'energy': 'e',
            'speed': 'v', 'voltage': 'v', 'current': 'i', 'resistance': 'r'}


def words(text):
    return ' '.join(re.findall(r'[a-z0-9]+', text.casefold().replace('’', "'").replace("'", '')))


def topics_for(text, *, named_only=False):
    text = f' {words(text)} '
    named = tuple(key for key, item in TOPICS.items()
                  if any(f' {words(name)} ' in text for name in (item.name, *item.aliases)))
    if named or named_only:
        return named
    subjects = [domain for domain, aliases in _SUBJECTS.items() if any(f' {alias} ' in text for alias in aliases)]
    return tuple(key for key, item in TOPICS.items() if item.subject in subjects)


def exam_topics(exam, aliases=()):
    named = topics_for(exam.title, named_only=True)
    return named or topics_for(' '.join((exam.subject, exam.title, *aliases)))


def weakness(row, now):
    if not row:
        return .5
    age_days = max(0, now - row['at']) / 86400
    weight = 2 ** (-age_days / 30)
    return (1 + row['wrong'] * weight) / (2 + (row['right'] + row['wrong']) * weight)


def updated(row, correct, now):
    row = row or {'right': 0., 'wrong': 0., 'at': now}
    weight = 2 ** (-max(0, now - row['at']) / (30 * 86400))
    return {'right': row['right'] * weight + int(correct), 'wrong': row['wrong'] * weight + int(not correct), 'at': now}


@dataclass(frozen=True)
class Problem:
    topic: str
    prompt: str
    kind: str
    expected: object
    result: EngineResult

    def accepts(self, text):
        return check(text, self.kind, self.expected)


def _reaction(rng):
    lhs, rhs = rng.choice(_REACTIONS)
    lhs, rhs = rng.sample(lhs, len(lhs)), rng.sample(rhs, len(rhs))
    return lhs, rhs, ' + '.join(lhs) + ' -> ' + ' + '.join(rhs)


def _algebra(topic, rng):
    a, b, c = (rng.randint(2, 9) for _ in range(3))
    x, y = rng.sample([n for n in range(-9, 10) if n], 2)
    if topic == 'linear':
        source = f'{a}x + {b} = {a*x+b}'
        return f'Solve for x: {source}.', 'solve ' + source, 'roots', (x,)
    if topic == 'quadratics':
        linear = f' {-a*(x+y):+d}x' if x + y else ''
        source = f'{a}x²{linear} {a*x*y:+d} = 0'
        return f'Find both real roots: {source}.', 'solve ' + source, 'roots', (x, y)
    if topic == 'systems':
        source = f'{a}x + {b}y = {a*x+b*y}; {c}x - {b}y = {c*x-b*y}'
        return f'Solve this system for x and y:\n{source.replace("; ", chr(10))}', 'solve ' + source, 'system', (x, y)
    degree = rng.randint(2, 3)
    if topic == 'derivatives':
        source = f'{a}x^{degree} + {b}x {y:+d}'
        return f'Differentiate {source} with respect to x.', 'differentiate ' + source, 'derivative', None
    source = f'{degree*a}x^{degree-1} + {b}'
    return f'Find an antiderivative of {source} with respect to x.', 'integrate ' + source, 'primitive', None


def _physics(topic, rng):
    a, b, c = (rng.randint(2, 10) for _ in range(3))
    if topic == 'kinematics':
        return (f'An object starts at {a} m/s and accelerates at {b} m/s² for {c} s. Find its final velocity.',
                f'physics velocity initial_velocity={a} m/s; acceleration={b} m/s^2; time={c} s')
    if topic == 'newton':
        if rng.choice((False, True)):
            return (f'A pushes B with {a*b} N in the positive direction. Find the signed force B exerts on A.',
                    f'physics third_law action_force={a*b} N')
        return (f'A {a} kg object accelerates at {b} m/s². Find the net force.',
                f'physics force mass={a} kg; acceleration={b} m/s^2')
    if topic == 'energy':
        return (f'Find the kinetic energy of a {a} kg object traveling at {2*b} m/s.',
                f'physics kinetic mass={a} kg; speed={2*b} m/s')
    return (f'Find the voltage across a {a} ohm resistor carrying {b} A.',
            f'physics ohm resistance={a} ohm; current={b} A')


def _chemistry(topic, rng):
    if topic == 'molar_mass':
        species = rng.choice(_COMPOUNDS)
        return f'Find the molar mass of {species} in g/mol. Round to 3 significant figures.', 'chemistry molar mass ' + species, 'quantity', None
    if topic == 'molarity':
        volume, concentration = rng.randint(2, 20), rng.randint(1, 26)
        amount = volume * concentration / 100
        return (f'Find the molarity of a {volume/10:g} L solution containing {amount:g} mol of solute.',
                f'chemistry molarity amount={amount:g} mol; volume={volume/10:g} L', 'quantity', None)
    lhs, rhs, source = _reaction(rng)
    if topic == 'balancing':
        return f'Balance {source} using the smallest whole-number coefficients.', 'chemistry balance ' + source, 'balance', len(lhs)
    given, wanted, amount = rng.choice(lhs), rng.choice(rhs), 12 * rng.randint(1, 8)
    return (f'For {source}, how many moles of {wanted} form from {amount} mol of {given}? Assume other reactants are in excess.',
            f'chemistry stoichiometry {source}; {amount} mol {given} to {wanted}', 'quantity', wanted)


def _template(topic, rng):
    if topic == 'statistics':
        mean = rng.randint(-20, 30)
        a, b = rng.sample(range(1, 12), 2)
        data = rng.sample([mean-a, mean-b, mean, mean+b, mean+a], 5)
        return f'Find the arithmetic mean of {data}.', f'stats mean {data}', 'number', None
    subject = TOPICS[topic].subject
    if subject == 'math':
        return _algebra(topic, rng)
    if subject == 'physics':
        return (*_physics(topic, rng), 'quantity', None)
    return _chemistry(topic, rng)


def generate(topic, rng=None, *, solver=compute):
    prompt, command, kind, hint = _template(topic, rng or random.Random())
    result = solver(command)
    if not result.success or not result.verification or result.verification.status != 'verified':
        raise ValueError('The local solver could not verify this question. Try again.')
    if kind in {'roots', 'system'}:
        values = tuple(number(item) for item in result.value.split(' in ', 1)[1].strip('{}()').split(','))
        if (values != hint if kind == 'system' else sorted(values) != sorted(hint)):
            raise ValueError('The generated coefficients did not produce the intended roots.')
        expected = values
    elif kind in {'derivative', 'primitive'}:
        expected = result.value.removesuffix(' + C')
    elif kind == 'balance':
        expected = tuple(result.details['species']), tuple(result.details['coefficients']), hint
    elif kind == 'number':
        expected = result.details['mean']
    elif result.domain == 'physics':
        expected = result.details['magnitude'], result.details['unit'], None
    elif topic == 'molar_mass':
        expected = result.details['molar_mass_g_per_mol'], 'g/mol', None
    else:
        text, target = (result.value.rsplit(' ', 1)[0], 'mol') if hint else (result.value, 'mol/L')
        expected = measurement(text, target), target, hint
    return Problem(topic, prompt, kind, expected, result)


def viva(topic, rng, index, *, formula_id=None):
    from services.science.physics import catalog

    formulas = catalog()
    record = formulas[formula_id or rng.choice(TOPICS[topic].formulas)]
    aliases = {name: _SYMBOLS[name] for name in record['variables']}
    key, spec = next(iter(record['variables'].items()))
    if index == 0:
        labels = ', '.join(f"{alias.upper()} = {record['variables'][name]['meaning']}" for name, alias in aliases.items())
        prompt, kind, expected = f"State the formula for {record['name']} using {labels}.", 'formula', (record['expression'], aliases)
    elif index == 1:
        prompt, kind, expected = f"What is the SI unit of {spec['meaning']} in {record['name']}?", 'unit', spec['unit']
    else:
        condition = record['conditions']
        choices = rng.sample(list(dict.fromkeys(f['conditions'] for f in formulas.values() if f['conditions'] != condition)), 2)
        choices.insert(rng.randrange(3), condition)
        options = '\n'.join(f'{letter}. {text}' for letter, text in zip('ABC', choices))
        prompt, kind, expected = f"When does {record['name']} apply?\n{options}", 'choice', ('abc'[choices.index(condition)], condition)
    result = EngineResult(True, 'physics', record['expression'], (
        'SI units: ' + ', '.join(f"{name} in {spec['unit']}" for name, spec in record['variables'].items()) + '.',
        record['conditions']))
    return Problem(topic, prompt, kind, expected, result)
