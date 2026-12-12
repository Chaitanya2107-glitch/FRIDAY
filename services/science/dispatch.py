"""Worker-side command dispatch. No provider or network fallback."""

import re

from services.computation.commands import HELP, match_command
from services.computation.engine import EngineResult, Verification

from .parser import Clarify, normalize


def solve(text):
    query = match_command(text)
    head, _, payload = (query or text.strip()).partition(" ")
    attempted = head if query else "bare equation, inequality or expression"
    if head in {"math", "matrix", "vector", "physics", "chemistry", "stats"} and payload:
        attempted += " " + payload.split()[0][:60]
    try:
        if query and head in {"engine", "science"} and payload.casefold() in {"", "help", "status"}:
            return EngineResult(True, "engine", HELP)
        if query and head == "story":
            from services.computation.stories import generate
            return generate(payload)
        if query and head == "physics":
            from .physics import solve as physics
            return physics(payload.strip().rstrip("?!"))
        if query and head == "chemistry":
            from .chemistry import solve as chemistry
            return chemistry(payload.strip().rstrip("?!"))
        if query and head in {"convert", "units"}:
            from . import units
            return (units.convert if head == "convert" else units.arithmetic)(payload.strip().rstrip("?!"))
        if head == "math":
            head, _, payload = payload.partition(" ")
            head = head.casefold()
        if query and head == "stats":
            from .statistics import solve as statistics
            return statistics(payload.strip().rstrip("?!"))
        if query and head in {"matrix", "vector"}:
            from .linear import matrix_operation, vector_operation
            return (matrix_operation if head == "matrix" else vector_operation)(payload.strip().rstrip("?!"))
        return _symbolic(head, payload, query, text)
    except Clarify as error:
        return EngineResult(False, "science", str(error), details={"attempted": attempted}, clarification=True,
                            verification=Verification("unverified", "The interpretation needs confirmation."))
    except (ValueError, SyntaxError, TypeError, ArithmeticError, NotImplementedError, RecursionError) as error:
        return EngineResult(False, "science", str(error)[:500] or "No solver for this problem.",
                            details={"attempted": attempted})


def _symbolic(head, payload, query, text):
    from . import algebra, calculus

    source = normalize(re.sub(r"(?<=[\w)\]°])\.(?=\s*[?!]*\s*$)", "", payload))
    if query and (head == "ode" or head == "solve" and source.casefold().startswith("ode ")):
        return calculus.ode(source[4:] if head == "solve" else source)
    methods = {"solve": algebra.equation, "differentiate": calculus.differentiate, "integrate": calculus.integrate,
               "limit": calculus.limit, "series": calculus.series}
    if query and head in methods:
        return methods[head](source)
    if query and head == "partial":
        source = re.sub(r"^fractions?\s+(?:of\s+)?", "", source, flags=re.I)
    if query and head in algebra._ALGEBRA:
        return algebra.transform(head, source)
    expression = normalize(query[5:] if query and query.startswith("math ") else text)
    if re.search(r"[=<>]", expression):
        return algebra.equation(expression)
    if not query or query.startswith("math "):
        return algebra.transform("calculate", expression)
    raise ValueError("No solver for this command. Use 'engine help' for examples.")
