"""Solve an unknown using data-defined equations and check in quantity space."""

from functools import lru_cache, reduce
import math
from operator import add, mul
from pathlib import Path
import re

import sympy as sp
import yaml

from services.computation.engine import EngineResult
from .parser import Clarify, parse
from .result import answer, close
from .units import _split_target, convert_to, quantity, registry, shown, unit

_ASSIGNMENT = re.compile(r"(?:^|[\s,;])([a-z][a-z0-9_]*)\s*=\s*")
_FORMULAS = Path(__file__).with_name("formulas")


def assignments(text):
    matches = list(_ASSIGNMENT.finditer(text))
    if not matches or text[:matches[0].start()].strip():
        raise ValueError("Supply known quantities as name=value unit, separated by semicolons or spaces.")
    result = {}
    for index, match in enumerate(matches):
        name = match[1]
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        value = text[match.end():end].strip(" ,;")
        if not value or name in result:
            raise ValueError(f"Provide exactly one value for {name}.")
        result[name] = value
    return result


@lru_cache(maxsize=1)
def catalog():
    formulas = {}
    for path in sorted(_FORMULAS.glob("*.yaml")):
        for name, record in yaml.safe_load(path.read_text(encoding="utf-8")).items():
            if name in formulas:
                raise ValueError(f"Duplicate physics formula {name}.")
            symbols = {key: sp.Symbol(key, real=True) for key in record["variables"]}
            lhs, rhs = (parse(side, names=symbols, preserve=True) for side in record["expression"].split("="))
            if lhs.free_symbols | rhs.free_symbols != set(symbols.values()):
                raise ValueError(f"Physics formula variables do not match the expression in {name}.")
            for spec in record["variables"].values():
                for bound in ("min", "max"):
                    if isinstance(spec.get(bound), str):
                        spec[bound] = parse(spec[bound], names={})
            formulas[name] = {**record, "symbols": symbols, "sides": (lhs, rhs)}
    return formulas


def _with_units(expr, values):
    if expr.is_Symbol:
        return values[expr]
    if expr.is_Number or expr == sp.pi:
        return registry().Quantity(float(expr))
    if expr.is_Add or expr.is_Mul:
        operator = add if expr.is_Add else mul
        return reduce(operator, (_with_units(arg, values) for arg in expr.args))
    if expr.is_Pow:
        return _with_units(expr.base, values) ** float(expr.exp)
    if expr.func in {sp.sin, sp.cos, sp.tan}:
        radians = _with_units(expr.args[0], values).to("rad").magnitude
        quadrant = _quadrant(radians)
        if quadrant is not None and expr.func in {sp.sin, sp.cos}:
            quarter_turn = 1 if expr.func == sp.cos else 0
            return registry().Quantity((0, 1, 0, -1)[(quadrant + quarter_turn) % 4])
        return registry().Quantity(getattr(math, expr.func.__name__)(radians))
    raise ValueError("Unsupported operation in a physics formula.")


def dimensional_consistency(record):
    values = {symbol: registry().Quantity(1.23, unit(record["variables"][name]["unit"]))
              for name, symbol in record["symbols"].items()}
    lhs, rhs = (_with_units(side, values) for side in record["sides"])
    return lhs.dimensionality == rhs.dimensionality


def _admissible(magnitude, spec):
    return (math.isfinite(magnitude) and (not spec.get("positive") or magnitude > 0)
            and (not spec.get("nonzero") or magnitude != 0)
            and float(spec.get("min", -math.inf)) <= magnitude <= float(spec.get("max", math.inf)))


def _quadrant(radians):
    step = math.pi / 2
    index = round(radians / step)
    return index if radians == index * step else None


def _exact_magnitude(value, original):
    if value.units == unit("rad"):
        if original.units == unit("deg"):
            return sp.Rational(str(original.magnitude)) * sp.pi / 180
        if (quadrant := _quadrant(value.magnitude)) is not None:
            return quadrant * sp.pi / 2
    return sp.Rational(str(value.magnitude))


def solve(source):
    formulas = catalog()
    if source.casefold() in {"", "help", "formulas"}:
        return EngineResult(True, "physics", "Use 'physics find force given mass=2 kg; acceleration=3 m/s^2'.\n\n" +
                            "\n".join(f"{key}: {record['name']}" for key, record in formulas.items()))
    text, target = _split_target(source)
    match = re.fullmatch(r"find\s+([a-z][a-z0-9_]*)\s+(?:given|with)\s+(.+?)(?:\s+using\s+([a-z_][a-z0-9_]*))?", text, re.I)
    if match:
        unknown, given, selected = match.groups()
        unknown = unknown.casefold()
        selected = selected.casefold() if selected else None
    else:
        selected, _, given = text.partition(" ")
        selected = selected.casefold()
        if selected not in formulas:
            raise ValueError(f"No physics solver for '{selected}'. Use 'physics find … given …' or 'physics formulas'.")
        unknown = next(iter(formulas[selected]["variables"]))
    known = assignments(given)
    if unknown in known:
        raise ValueError(f"{unknown} is the unknown. Omit it from the given quantities.")
    if selected and selected not in formulas:
        raise ValueError(f"No physics formula called {selected}.")
    if set(known) - {name for formula in formulas.values() for name in formula["variables"]}:
        raise ValueError("One or more given variable names do not occur in the formula catalog.")
    eligible = []
    missing = []
    for name, formula in formulas.items():
        specs = formula["variables"]
        if (selected and name != selected) or unknown not in specs:
            continue
        absent = set(specs) - {unknown} - set(known) - {key for key, spec in specs.items() if "default" in spec}
        if absent:
            missing.append(f"{name} needs {', '.join(sorted(absent))}")
        else:
            eligible.append(name)
    if not eligible:
        raise ValueError(f"No formula can determine {unknown} from these quantities." +
                         (f" {'; '.join(missing)}." if missing else ""))
    if len(eligible) > 1:
        raise Clarify(f"I understood: find {unknown} from {', '.join(known)}. These formulas apply: "
                      f"{', '.join(eligible)}. Which should I use? Add 'using <formula>'.")
    name = eligible[0]
    record = formulas[name]
    specs, symbols = record["variables"], record["symbols"]
    if selected and known.keys() - specs.keys():
        raise ValueError("An input does not belong to the selected formula.")
    values, substitutions = {}, {}
    for key, spec in specs.items():
        if key == unknown:
            continue
        entry = quantity(known[key], spec.get("input_unit", spec["unit"])) if key in known else registry().Quantity(
            spec["default"], unit(spec["unit"]))
        value = convert_to(entry, spec["unit"])
        if not _admissible(value.magnitude, spec):
            raise ValueError(f"{key} is outside the allowed range for {record['name']}.")
        values[symbols[key]] = value
        substitutions[symbols[key]] = _exact_magnitude(value, entry)
    lhs, rhs = record["sides"]
    symbol = symbols[unknown]
    spec = specs[unknown]
    domain = sp.Interval(spec.get("min", -sp.oo), spec.get("max", sp.oo))
    if spec.get("positive"):
        domain = domain.intersect(sp.Interval.open(0, sp.oo))
    candidates = sp.solveset((lhs - rhs).subs(substitutions), symbol, domain=domain)
    if candidates is sp.S.EmptySet:
        raise ValueError(f"No physically admissible value of {unknown} satisfies this formula.")
    if not isinstance(candidates, sp.FiniteSet):
        raise Clarify(f"I understood: {record['expression']}. These inputs do not determine one value of {unknown}. "
                      "Can you provide a different known quantity or another formula?")
    candidates = [root for root in candidates if root.is_real is True and _admissible(float(root), spec)]
    if not candidates:
        raise ValueError(f"No physically admissible value of {unknown} satisfies this formula.")
    if len(candidates) > 1:
        choices = ", ".join(f"{float(root):.10g}" for root in candidates)
        raise Clarify(f"I understood: {record['expression']}. {unknown} could be {choices} {spec['unit']}. "
                      "Which physical branch applies? Specify another known quantity or formula.")
    solved = registry().Quantity(float(candidates[0]), unit(spec["unit"]))
    converted = convert_to(solved, target) if target else solved
    displayed = shown(converted, target or spec["unit"])

    def verify():
        output = convert_to(converted, spec["unit"])
        left, right = (_with_units(side, {**values, symbol: output}).to_base_units() for side in (lhs, rhs))
        return left.dimensionality == right.dimensionality and close(left.magnitude, right.magnitude, rel=1e-9, absolute=0)

    return answer("physics", displayed, f"Use {record['name']}: {record['expression']}.",
                  "Convert the givens to the formula units: " +
                  ", ".join(f"{key} = {shown(value)}" for key, value in values.items()) + ".",
                  f"Isolate {unknown} ({spec['meaning']}) and convert the result: {displayed}.",
                  assumptions=(record["conditions"],), details={"formula": name, "unknown": unknown,
                  "magnitude": float(converted.magnitude), "unit": target or spec["unit"]},
                  check=(verify, "Put the unit-bearing result back into both sides and compare dimensions and magnitudes."))
