"""Bounded answer equivalence for the study templates."""

import math
import re
from fractions import Fraction

from pint import PintError
from sympy import PolynomialError

from services.science.parser import normalize, parse
from services.science.units import convert_to, quantity, registry, unit

DECIMAL = r'[+-]?(?:\d{1,16}(?:\.\d{0,16})?|\.\d{1,16})(?:[eE][+-]?\d{1,2})?'
SCALAR = rf'{DECIMAL}(?:\s*/\s*{DECIMAL})?'
_POWER = re.compile(r'\*\*\s*(?:\(\s*[0-4]\s*\)|[0-4])(?![\d.])')


def number(text):
    text = normalize(text).strip().removesuffix('.').strip()
    if not re.fullmatch(SCALAR, text):
        raise ValueError('Give a number, decimal or fraction.')
    numerator, _, denominator = text.partition('/')
    return float(Fraction(numerator.strip()) / Fraction(denominator.strip() or '1'))


def same(value, expected):
    return math.isclose(value, expected, rel_tol=.005, abs_tol=1e-8)


def unit_text(text):
    text = re.sub(r'\bper\b', '/', text.strip(), flags=re.I)
    text = re.sub(r'\bsquared\b', '^2', text, flags=re.I)
    text = re.sub(r'\bcubed\b', '^3', text, flags=re.I)
    return re.sub(r'\bmetres?\b', 'meter', text, flags=re.I)


def measurement(text, target):
    from services.science.parser import spoken_numbers

    text = spoken_numbers(text.replace('−', '-').strip().rstrip('.!?'))
    text = re.sub(r'^(?:negative|minus)\s+', '-', text, flags=re.I)
    text = re.sub(r'\s+(?:over|divided by)\s+(?=[+-]?\d)', '/', text, flags=re.I)
    match = re.fullmatch(rf'(?:\(({SCALAR})\)|({SCALAR}))\s*([A-Za-zµμΩ°].{{0,79}})', text)
    if match is None:
        raise ValueError('Include the unit with your number.')
    magnitude = number(match[1] or match[2])
    return convert_to(quantity(f'{magnitude:.16g} {unit_text(match[3])}'), target).magnitude


def expression(text, names=None):
    """Use M1's parser with smaller input and power bounds for interactive grading."""
    text = normalize(text).replace('^', '**')
    remainder, powers = _POWER.subn('', text)
    if len(text) > 160 or powers > 3 or '**' in remainder:
        raise ValueError('Use a short expression with powers from zero to four.')
    return parse(text, names=names)


def _polynomial(text, expected, *, primitive=False):
    import sympy as sp
    from services.science.parser import variable

    text = re.sub(r'^(?:f\s*\(\s*x\s*\)|f\s*\x27\s*\(\s*x\s*\)|y|dy\s*/\s*dx)\s*=\s*', '', normalize(text), flags=re.I)
    x = variable('x')
    names = {'x': x}
    if primitive:
        names.update(c=sp.S.Zero, C=sp.S.Zero)
    submitted, solution = (sp.Poly(expression(item, names), x) for item in (text, expected))
    return all(same(float(submitted.nth(i)), float(solution.nth(i)))
               for i in range(int(max(submitted.degree(), solution.degree(), 0)) + 1) if i or not primitive)


def _parts(text):
    return [item.strip() for item in re.split(r'[,;]|\s+(?:and|or|comma)\s+', text.strip().strip('{}[]()'), flags=re.I)]


def _assigned(text):
    return re.split(r'\s*(?:=|\bequals?\b|\bis\b)\s*', text, maxsplit=1, flags=re.I)


def _roots(text, expected, *, system=False):
    text = re.sub(r'^[xy]\s+(?:in|are)\s+|^\(\s*x\s*,\s*y\s*\)\s+in\s+', '', text, flags=re.I)
    if not system and len(expected) == 2:
        if opposite := re.fullmatch(r'(?:x\s*(?:=|equals)\s*)?(?:±|\+\s*/\s*-|plus or minus)\s*(.+)', text, re.I):
            magnitude = abs(number(opposite[1]))
            return all(same(a, b) for a, b in zip((-magnitude, magnitude), sorted(expected)))
    text = re.sub(r'^x\s*=\s*(?=[{\[])', '', text, flags=re.I)
    parts = [_assigned(item) for item in _parts(text)]
    if system and any(len(part) == 2 for part in parts):
        if len(parts) != 2 or any(len(part) != 2 for part in parts):
            return False
        values = {key.casefold(): number(value) for key, value in parts}
        return set(values) == {'x', 'y'} and all(same(values[k], v) for k, v in zip('xy', expected))
    if any(len(part) == 2 and part[0].casefold() != 'x' for part in parts):
        return False
    values = [number(part[-1]) for part in parts]
    if not system:
        values, expected = sorted(set(values)), sorted(expected)
    return len(values) == len(expected) and all(same(a, b) for a, b in zip(values, expected))


def _balance(text, expected):
    species, coefficients, reactant_count = expected
    parts = _parts(text)
    if len(parts) == len(coefficients):
        try:
            return tuple(number(part) for part in parts) == coefficients
        except ValueError:
            pass
    sides = re.split(r'->|→|\byields\b', text, flags=re.I)
    if len(sides) != 2:
        return False
    for side, names, values in zip(sides, (species[:reactant_count], species[reactant_count:]),
                                   (coefficients[:reactant_count], coefficients[reactant_count:])):
        terms = [re.fullmatch(r'\s*([1-9]\d{0,5})?\s*([A-Z][A-Za-z0-9()]+|[A-Z])\s*', term) for term in side.split('+')]
        if len(terms) != len(names) or not all(terms):
            return False
        if {m[2]: int(m[1] or 1) for m in terms} != dict(zip(names, values)):
            return False
    return True


def _formula(text, expected):
    import sympy as sp

    formula, aliases = expected
    names = {alias: sp.Symbol(name, real=True) for name, alias in aliases.items()}

    def residual(source):
        source = re.sub(r'\b(?:' + '|'.join(aliases) + r')\b', lambda m: aliases[m[0]], normalize(source).casefold())
        source = re.sub(rf'(?<![a-z_])[{"".join(names)}]{{2,}}(?![a-z_])', lambda m: '*'.join(m[0]), source)
        left, right = (expression(side, names) for side in source.split('='))
        return sp.Poly(sp.cancel(left - right).as_numer_denom()[0], *names.values())

    actual, wanted = residual(text), residual(formula)
    return bool(not actual.is_zero and actual.monic() == wanted.monic())


def check(text, kind, expected):
    if not isinstance(text, str) or not text.strip() or len(text) > 512:
        return False
    text = text.strip().rstrip('!?')
    try:
        if kind in {'roots', 'system'}:
            return _roots(text, expected, system=kind == 'system')
        if kind in {'derivative', 'primitive'}:
            return _polynomial(text, expected, primitive=kind == 'primitive')
        if kind == 'balance':
            return _balance(text.translate(str.maketrans('₀₁₂₃₄₅₆₇₈₉', '0123456789')), expected)
        if kind == 'formula':
            return _formula(text, expected)
        if kind == 'unit':
            return registry().Quantity(1, unit(unit_text(text))) == registry().Quantity(1, unit(expected))
        if kind == 'choice':
            letter, condition = expected
            text = re.sub(r'^(?:option|choice)\s+', '', text.casefold().strip()).rstrip('.')
            return text in {letter, condition.casefold().rstrip('.'), str(ord(letter) - ord('a') + 1)}
        if kind == 'number':
            return same(number(_assigned(text)[-1]), expected)
        magnitude, target, species = expected
        if species:
            text = re.sub(rf'\s+(?:of\s+)?{re.escape(species)}$', '', text, flags=re.I)
        return same(measurement(_assigned(text)[-1], target), magnitude)
    except (ArithmeticError, SyntaxError, TypeError, ValueError, PintError, PolynomialError):
        return False
