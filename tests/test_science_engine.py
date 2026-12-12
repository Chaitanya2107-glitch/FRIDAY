"""Parser, verification, and process-boundary regressions for the science engine."""

import json
import random
import re
import subprocess
import threading

import psutil
import pytest
import sympy as sp

from core.config import config
from services.computation import engine
from services.science import compute
from services.science import algebra
from services.science.dispatch import solve
from services.science.parser import parse
from services.science.physics import catalog, dimensional_consistency
from services.science.result import answer


PHRASINGS = [
    ("calculate {term}", 25),
    ("Calculate {term}?", 25),
    ("math {term}", 25),
    ("math calculate {term}", 25),
    ("Hey Friday, please calculate {term}", 25),
    ("Could you calculate {term}?", 25),
    ("What is {term}?", 25),
    ("What's {term}?", 25),
    ("Go ahead and calculate {term}", 25),
    ("I'd like you to calculate {term}", 25),
]
TERMS = [
    "five squared", "five to the second power", "five raised to two", "5^2", "5²",
    "five times five", "five multiplied by five", "twenty plus five", "fifty divided by two", "thirty minus five",
]


@pytest.mark.parametrize("prefix,expected", PHRASINGS)
@pytest.mark.parametrize("term", TERMS)
def test_parser_has_one_hundred_command_phrasings(prefix, expected, term):
    result = solve(prefix.format(term=term))
    assert result.success and result.value == str(expected) and result.verification.status == "verified"


@pytest.mark.parametrize("query,expected", [
    ("What is x squared plus three x?", "x**2 + 3*x"),
    ("Solve two x plus five equals eleven.", "x in {3}"),
    ("solve x greater than or equal to three", "x in Interval(3, oo)"),
    ("solve θ squared equals four for θ", "theta in {-2, 2}"),
    ("2(x + 1)", "2*x + 2"),
    ("calculate 2π", "2*pi"),
    ("calculate 5 × 7 ÷ 5", "7"),
    ("calculate (−2)²", "4"),
    ("calculate cos(60°)", "1/2"),
    ("what is cos(90°)?", "0"),
    ("what is negative two plus five?", "3"),
    ("what is sine of thirty degrees?", "1/2"),
    ("calculate 30°^2", "pi**2/36"),
    ("calculate 1/30°", "6/pi"),
    ("calculate 2πx", "2*pi*x"),
    ("calculate sine of thirty degrees", "1/2"),
    ("calculate sin 90°", "1"),
    ("calculate four point two five plus zero point seven five", "5"),
    ("calculate one hundred and five plus twenty-one", "126"),
    ("calculate 1/2e3", "1/2000"),
    ("derivative of x cubed with respect to x", "3*x**2"),
    ("integral of three x squared from zero to two", "8"),
    ("limit sin(x)/x as x approaches zero", "1"),
    ("limit (x²−4)/(x−2) as x → 2", "4"),
    ("solve x+y=5 and x-y=1 for x and y", "(x, y) in {(3, 2)}"),
    ("ode y double prime equals negative y; y(0)=0; y'(0)=1", "y(x) = sin(x)"),
    ("math vector dot [1,2]; [3,4]", "11"),
    ("math matrix determinant [[1,2],[3,4]]", "-2"),
    ("math stats [1,2,3]", "count = 3; mean = 2"),
])
def test_unicode_spoken_and_compound_phrasing(query, expected):
    result = solve(query)
    assert result.success and result.value.startswith(expected), (query, result.value)


@pytest.mark.parametrize("query", [
    "calculate 2 3",
    "calculate 3/4x",
    "calculate square root of x plus three",
    "calculate sin x squared",
    "calculate sine of two x",
    "calculate two point one point five",
    "solve x+y=2",
    "differentiate x*y",
    "physics find resistance given resistance1=6 ohm; resistance2=3 ohm",
])
def test_ambiguity_returns_the_interpretation(query):
    result = solve(query)
    assert result.clarification and not result.success
    assert result.value.startswith("I understood:") and "?" in result.value
    assert result.verification.status == "unverified"


@pytest.mark.parametrize("source", [
    "sin(x, y)", "x.x", "1 # extra text", "(1, 2)[0]", "1_000", "2**100000",
    "frob(x)", "0xFF", "[1, 2]", "x=x", "x // y", "(x+2", "1e101",
])
def test_parser_refuses_nonmathematical_syntax(source):
    with pytest.raises((SyntaxError, ValueError)):
        parse(source)


@pytest.mark.parametrize("query,reason", [
    ("ode y'=y/y; y(0)=0", "undefined at a supplied initial point"),
    ("ode y'=(y^2-1)/(y-1); y(0)=1", "undefined at a supplied initial point"),
    ("limit sqrt(x) as x -> 0 side left", "does not approach"),
    ("solve x/x=1; y=2 for x,y", "domain restrictions"),
    ("stats std [1, 1.0000000000000000001]", "numeric precision"),
    ("stats binomial n=2.0000000000000000001; p=.5; exactly=1", "integer trials"),
    ("stats binomial n=1; p=1-1e-20; exactly=0", "numeric precision"),
])
def test_domain_and_precision_guards_refuse_misleading_answers(query, reason):
    result = solve(query)
    assert not result.success and reason in result.value


@pytest.mark.parametrize("query", [
    "solve x/x=1; x=0 for x",
    "solve (x^2-1)/(x-1)=2; x=1 for x",
    "solve x=sqrt(-1); y=0 for x,y",
])
def test_systems_exclude_undefined_or_nonreal_solutions(query):
    result = solve(query)
    assert result.success and result.verification.status == "verified" and result.value == "No real solutions."


def test_numeric_probability_rounds_without_claiming_certainty():
    result = solve("stats normal below=40")
    assert result.success and result.verification.status == "unverified" and "approximately" in result.value


def test_real_solution_property():
    rng = random.Random(62237)
    for _ in range(45):
        a, b = rng.sample(range(-25, 26), 2)
        scale = rng.choice([-5, -3, -1, 1, 2, 5])
        linear, constant = -scale * (a + b), scale * a * b
        result = solve(f"solve {scale}x^2 + ({linear})x + ({constant})=0 for x")
        assert result.success and result.verification.status == "verified", result.render()
        roots = {int(v) for v in re.findall(r"-?\d+", result.value)}
        assert roots == {a, b}
        assert all(scale * x*x + linear*x + constant == 0 for x in roots)


def test_all_yaml_formulas_pass_the_pint_dimension_check():
    formulas = catalog()
    assert len(formulas) >= 28
    for name, formula in formulas.items():
        assert formula["conditions"] and all(value["meaning"] for value in formula["variables"].values())
        assert dimensional_consistency(formula), name


def test_verification_catches_deliberately_wrong_solver(monkeypatch):
    monkeypatch.setitem(algebra._ALGEBRA, "factor", (lambda expr: expr + 1, "Factor"))
    result = solve("math factor x^2 - 9")
    assert not result.success and result.verification.status == "failed"
    assert "Verification failed" in result.render() and "Verification failed" in result.speech


def test_inconclusive_verification_cannot_claim_certainty():
    result = answer("test", sp.S.One, "Example", check=(lambda: None, "No admissible check points."))
    assert result.success and result.verification.status == "unverified"
    assert "I could not verify this" in result.render() and "I could not verify this" in result.speech


@pytest.mark.parametrize("query,expected", [
    ("Solve two x plus five equals eleven.", "x in {3}"),
    ("ode y' = 2y; y(0)=1", "exp(2*x)"),
    ("units 5 m + 20 cm to m", "5.2 m"),
    ("physics find force given mass=2 kg; acceleration=3 m/s^2", "6 N"),
    ("chemistry molar mass H₂O", "18.015 g/mol"),
    ("stats normal above=8", "6.22096057427e-16"),
])
def test_all_domains_reach_the_real_bounded_worker(query, expected):
    result = compute(query)
    assert result.success and expected in result.value
    assert result.verification.status == "verified" and result.card()["verification"]["reason"]


def test_compute_failure_log_appends_raw_input_and_reason():
    path = config.MEMORY_DIR / "computation" / "failures.jsonl"
    path.parent.mkdir(parents=True)
    first = {"input": "earlier entry", "attempted": "calculate", "reason": "previous failure"}
    path.write_text(json.dumps(first) + "\n", encoding="utf-8")
    inputs = ("Hey Friday, calculate unknown + 1", "chemistry unrelated", "units 1 kg + 1 s", "calculate 3/4x")
    for query in inputs:
        result = compute(query)
        assert not result.success and "I could not verify this" in result.render()
    entries = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert entries[0] == first and [row["input"] for row in entries[1:]] == list(inputs)
    assert all(row["attempted"] and row["reason"] for row in entries[1:])
    assert "Incompatible units" in entries[3]["reason"]


def test_timeout_kills_and_reaps_cpu_spin(monkeypatch):
    real_run = subprocess.run
    pids = []

    def spin(argv, **opts):
        del opts["input"]
        opts["timeout"] = 1
        try:
            return real_run([argv[0], "-I", "-B", "-c",
                             "import os; print(os.getpid(), flush=True)\nwhile True: pass"], **opts)
        except subprocess.TimeoutExpired as error:
            pids.append(int(error.stdout))
            raise

    monkeypatch.setattr(engine.subprocess, "run", spin)
    monkeypatch.setattr(engine, "_slots", threading.BoundedSemaphore(1))
    result = compute("calculate 2+2")
    assert not result.success and "was stopped" in result.value
    assert pids and not psutil.pid_exists(pids[0])
    assert engine._slots.acquire(blocking=False)
    engine._slots.release()


def test_real_process_memory_cap_rejects_allocation():
    import sys

    code = """from services.computation.limits import limit_memory
cap = 128 * 1024 * 1024
job = limit_memory(cap)
try:
    data = bytearray(cap + 1)
except MemoryError:
    print('allocation capped')
else:
    raise AssertionError('allocation exceeded cap')
"""
    child = subprocess.run([sys.executable, "-B", "-c", code], cwd=engine._ROOT, capture_output=True,
                           text=True, timeout=8, check=True)
    assert child.stdout.strip() == "allocation capped"
