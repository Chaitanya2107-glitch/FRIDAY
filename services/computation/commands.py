"""Explicit engine commands own their payload before typing/search/action parsing."""

import re

from services.automation.results import ActionResult

HELP = '''FRIDAY local computation engine — no LLM or network required.

calculate (1/3 + 1/6)^2
math simplify sin(x)^2 + cos(x)^2
math expand (x + 1)^3
math factor x^2 - 9
solve x^2 - 5*x + 6 = 0 for x
differentiate x^3 + sin(x) wrt x [order 2]
integrate x^2 wrt x [from 0 to 1]
limit sin(x)/x as x -> 0 [side left|right]
vector dot|cross|angle|add|projection [1,2,3]; [4,5,6]
vector norm|normalize [3,4]
matrix determinant|inverse|transpose [[1,2],[3,4]]
matrix multiply [[1,2],[3,4]]; [[2,0],[0,2]]
matrix solve [[2,1],[1,-1]]; [5,1]
stats [2,4,4,4,5,5,7,9]
stats regression [1,2,3]; [1,3,2]
stats confidence [1,2,3,4]; level=95%
stats t-test [2,3,4]; mu=0
stats normal above=1.96
stats binomial n=10; p=0.5; exactly=5
solve system x+y=5; x-y=1 for x,y
solve x^2 <= 4 for x
math partial fractions 1/(x*(x+1))
series exp(x) wrt x at 0 order 5
ode y' = 2y; y(0)=1
matrix eigenvalues [[2,1],[0,2]]
matrix rank [[1,2],[2,4]]
convert 36 km/h to m/s
convert 25 C to F
units 5 m + 20 cm to m
physics find force given mass=2 kg; acceleration=3 m/s^2
physics find resistance given resistance1=6 ohm; resistance2=3 ohm using parallel_resistance
physics force mass=10 acceleration=3
physics kinetic mass=2 speed=3
physics potential mass=2 height=10 [gravity=9.80665]
physics momentum mass=2 velocity=-3
physics ohm current=2 resistance=5
physics power voltage=12 current=2
physics wave frequency=50 wavelength=2
physics gas moles=1 temperature=300 volume=0.025
physics projectile speed=20 angle=45 [gravity=9.80665]
chemistry balance Fe + O2 -> Fe2O3
chemistry molar mass Ca(OH)2
chemistry element iron
chemistry stoichiometry H2 + O2 -> H2O; 3 mol H2 to H2O in g
chemistry limiting H2 + O2 -> H2O; H2=3 mol; O2=1 mol
chemistry percent yield actual=8 g; theoretical=10 g
chemistry molarity amount=0.5 mol; volume=250 mL
chemistry dilution initial_concentration=2 mol/L; initial_volume=50 mL; final_volume=200 mL
chemistry ideal gas moles=1 mol; temperature=300 K; volume=25 L
chemistry ph acid=0.01 mol/L
chemistry equilibrium H2 + I2 -> HI; K=4; H2=1 mol/L; I2=1 mol/L; HI=0 mol/L
story fantasy seed=42 hero=Mira
story mystery seed=7 about a missing keeper

Use implicit multiplication or *. Math angles are radians unless marked with °.
Named physics formulas accept the units listed in their working; input units can
be specified explicitly. Formula and unit case matters. Square-bracketed
options in these examples are optional: omit the brackets when using them.
Calculations are bounded; unsupported/undefined results are reported explicitly.
Stories plan valid actions within an authored world, with reproducible seeds.'''

_FILLER = re.compile(
    r"^(?:(?:(?:hey|hi|hello|okay|ok|yo)\s+)?friday\b[\s,!:\u2014-]*"
    r"|(?:please|pls|plz|kindly|just|quickly|now)\s+"
    r"|(?:can|could|would|will)\s+(?:you|u)(?:\s+be\s+able\s+to)?\s+"
    r"|is\s+it\s+possible\s+for\s+you\s+to\s+"
    r"|i\s+was\s+wondering\s+if\s+you\s+(?:can|could|would)\s+"
    r"|(?:i\s+)?(?:want|need|wanna)\s+(?:you\s+)?to\s+"
    r"|i'?d\s+like\s+(?:you\s+)?to\s+|go\s+ahead\s+and\s+)", re.I,
)
_HEADS = {"engine", "science", "math", "calculate", "differentiate", "integrate", "solve", "vector", "matrix",
          "physics", "chemistry", "story", "units", "series", "ode", "simplify", "factor", "expand"}
_STATS = {"mean", "median", "std", "stdev", "stddev", "variance", "regression", "confidence", "ci", "t-test",
          "t_test", "normal", "binomial"}
_NUMBER_WORD = (r"(?:zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|"
                r"fifteen|sixteen|seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety)\b")
_FUNCTION_WORDS = "sin cos tan asin acos atan sinh cosh tanh exp log sqrt abs ln".split()
_MATH_WORDS = set(_FUNCTION_WORDS) | set(
    "pi oo infinity squared cubed second third power raised to the plus minus negative times multiplied divided by over "
    "equals equal is than less greater at least most and of for square root sine cosine tangent natural "
    "absolute value degrees degree hundred thousand point open close parenthesis parentheses bracket".split())


def _bare_math(text):
    text = text.strip().rstrip("?!").strip()
    if not re.fullmatch(r"[\sA-Za-z0-9αβγδεθλμρωφπ∞⁰¹²³⁴⁵⁶⁷⁸⁹⁻⁺°×⋅÷−≤≥≠!=+*/^<>.,()[\];-]{1,1600}", text):
        return None
    if re.fullmatch(r"\+?\d[\d() .-]*\d|\d{1,4}[-/]\d{1,2}[-/]\d{1,4}", text) and " - " not in text:
        return None
    words = re.findall(r"[A-Za-z]+", text.lower())
    if any(len(word) > 1 and word not in _MATH_WORDS and not re.fullmatch(_NUMBER_WORD, word) for word in words):
        return None
    equality = r"(?<!-)[=<>≤≥≠]|\b(?:equal|equals|less than|greater than|at least|at most)\b"
    if re.search(equality, text, re.I):
        return "solve " + text
    operators = (r"[+*/^×⋅÷−⁰¹²³⁴⁵⁶⁷⁸⁹°-]|\b(?:squared|cubed|plus|minus|times|divided|over|"
                 r"second power|third power|raised to|multiplied|square root|sine of|cosine of|tangent of|"
                 r"natural log of|absolute value of)\b")
    functions = r"\b(?:" + "|".join(_FUNCTION_WORDS) + r")\s*\("
    if re.search(operators + "|" + functions, text, re.I):
        return "calculate " + text
    return None


def canonical(message: str) -> str | None:
    """Only strip leading courtesy; never lowercase or split a formula/story payload."""
    if not isinstance(message, str):
        return None
    text = message.strip()
    for _ in range(8):
        stripped = _FILLER.sub("", text, count=1)
        if stripped == text:
            break
        text = stripped
    if match := re.match(r"^(?:generate|write|tell me)(?:\s+me)?\s+(?:a\s+)?story\b\s*", text, re.I):
        return "story " + text[match.end():]
    for pattern, head in ((r"(?:the )?derivative of\s+", "differentiate"), (r"(?:the )?integral of\s+", "integrate"),
                          (r"partial fractions?(?: of)?\s+", "partial")):
        if match := re.match(pattern, text, re.I):
            return head + " " + text[match.end():]
    if match := re.match(r"^(?:what is|what['’]s)\s+", text, re.I):
        expression = text[match.end():]
        if re.match(r"(?:the )?(?:derivative of|integral of|partial fractions?)\s+", expression, re.I):
            return canonical(expression)
        if choice := _bare_math(expression):
            return choice
    parts = text.split(maxsplit=1)
    if not parts:
        return None
    head, tail = parts[0], parts[1] if len(parts) > 1 else ""
    lower = head.casefold()
    if lower == "compute":
        return "calculate " + tail
    if lower in _HEADS:
        if lower == "math":
            op_parts = tail.split(maxsplit=1)
            operation = op_parts[0] if op_parts else ""
            sep, rest = (" ", op_parts[1]) if len(op_parts) == 2 else ("", "")
            if operation.casefold() in _HEADS | {"limit", "stats", "partial"}:
                tail = operation.casefold() + sep + rest
        elif lower in {"engine", "vector", "matrix", "physics"}:
            op_parts = tail.split(maxsplit=1)
            operation = op_parts[0] if op_parts else ""
            sep, rest = (" ", op_parts[1]) if len(op_parts) == 2 else ("", "")
            tail = operation.casefold() + sep + rest
        return lower + (" " + tail if tail else "")
    if lower == "limit" and re.search(r"\s+as\s+\w+\s*(?:->|→|\bapproaches\b|\btends to\b)", tail, re.I):
        return "limit " + tail
    if lower == "stats" and (tail.startswith(("[", "(")) or tail.split(" ", 1)[0].casefold() in _STATS):
        return "stats " + tail
    if lower == "convert" and re.match(rf"(?:[+\-−\d.(]|(?:(?:negative|minus)\s+)?{_NUMBER_WORD})", tail, re.I) and re.search(r"\s+to\s+", tail, re.I):
        return "convert " + tail
    return None


def match_command(message: str) -> str | None:
    return canonical(message) or (_bare_math(message) if isinstance(message, str) else None)


def run(command: str) -> ActionResult:
    from services.science import compute

    result = compute(command)
    # Preserve exact results and procedural prose: no model wording or speech cache.
    return ActionResult(result.success, result.render(), repeatable=False, speech=result.speech or None,
                        computation=result.card())
