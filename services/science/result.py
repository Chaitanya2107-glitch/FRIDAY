"""Keep the result, working, and outcome of an independent check together."""

import math
import random
import re

import sympy as sp

from services.computation.engine import EngineResult, Verification

_DIGITS = dict(zip("0123456789", "zero one two three four five six seven eight nine".split()))


def speak(text):
    text = re.sub(r"\*\*([23])\b", lambda m: " squared" if m[1] == "2" else " cubed", text)
    text = re.sub(r"(?<!\w)-(?=[\w(])", " minus ", text.replace(" - ", " minus "))
    text = re.sub(r"\boo\b", "infinity", text)
    for symbol, word in (("<=", "at most"), (">=", "at least"), ("!=", "does not equal"), ("**", "to the power of"),
                         ("->", "yields"), ("<", "less than"), (">", "greater than"), ("=", "equals"), ("+", "plus"),
                         ("*", "times"), ("/", "over"), ("−", "minus")):
        text = text.replace(symbol, f" {word} ")
    text = re.sub(r"(?<![\w.])[0-9](?![\w.])", lambda m: _DIGITS[m[0]], text)
    return " ".join(text.translate(str.maketrans({"{": "", "}": "", "[": "", "]": "", ";": "."})).split())


def text_latex(text):
    escapes = {"\\": r"\textbackslash{}", "{": r"\{", "}": r"\}", "$": r"\$", "#": r"\#", "%": r"\%",
               "&": r"\&", "_": r"\_", "^": r"\textasciicircum{}", "~": r"\textasciitilde{}"}
    return r"\text{" + "".join(escapes.get(char, char) for char in text) + "}"


def close(left, right, *, rel=1e-9, absolute=1e-12):
    try:
        x, y = complex(left), complex(right)
        return (all(math.isfinite(v) for v in (x.real, x.imag, y.real, y.imag))
                and abs(x - y) <= max(absolute, rel * max(abs(x), abs(y))))
    except (ValueError, TypeError, OverflowError):
        return False


def _samples(symbols, count=24):
    rng = random.Random(3803)
    for index in range(count):
        yield {symbol: sp.Rational(rng.randint(-28, 28), rng.randint(1, 8))
               for symbol in symbols} if index else dict.fromkeys(symbols, sp.S.Zero)


def number(expr, substitutions):
    value = expr.xreplace(substitutions).evalf(55)
    if value.is_number and value.is_finite is True:
        return value
    return None


def domain_terms(expressions):
    return [expr for side in expressions for expr in sp.preorder_traversal(side)
            if (expr.is_Pow and (expr.exp.is_Integer is not True or expr.exp.is_negative))
            or expr.func in {sp.log, sp.asin, sp.acos, sp.tan}]


def close_symbolic(left, right, rel, absolute=0):
    return bool(sp.Abs(left - right).evalf(35) <= max(absolute, rel * max(sp.Abs(left), sp.Abs(right))))


def sampled(expr, candidate, reference=None, *, tolerance=1e-8):
    """Check the candidate at several distinct admissible, reproducible points."""
    symbols = sorted(expr.free_symbols | candidate.free_symbols, key=str)
    points = _samples(symbols) if symbols else ({},)
    accepted = set()
    for point in points:
        expected = reference(point) if reference else number(expr, point)
        if expected is None or symbols and expected.is_real is False:
            continue
        actual = number(candidate, point)
        if actual is None:
            return False
        if not close_symbolic(actual, expected, tolerance, tolerance * .01 if reference else 0):
            # Exact cancellation can yield a low-significance near-zero from evalf.
            if reference or sp.simplify(expr.xreplace(point) - candidate.xreplace(point)) != 0:
                return False
        accepted.add(tuple(point.values()))
        if len(accepted) >= (5 if symbols else 1):
            return True
    return None


def answer(domain, value, *steps, check, display=None, latex=None, assumptions=(), details=None, speech=None):
    run_check, reason = check
    try:
        outcome = run_check()
    except (ArithmeticError, ValueError, TypeError, NotImplementedError):
        outcome = None
    status = "unverified" if outcome is None else "verified" if outcome else "failed"
    if outcome is None:
        reason = "The independent check was inconclusive. " + reason
    elif not outcome:
        reason = "The independent check disagreed with the result. " + reason
    verification = Verification(status, reason)
    display = str(value) if display is None else display
    if latex is None:
        latex = sp.latex(value) if isinstance(value, (sp.Basic, sp.MatrixBase)) else text_latex(display)
    spoken = (speech or speak(display)).rstrip(".")
    return EngineResult(status != "failed", domain, display, tuple(steps), tuple(assumptions), details or {},
                        verification, latex, f"{spoken}. {verification.message}")
