"""Real algebra, with checks on the original expressions and their domains."""

from operator import ge, gt, le, lt, ne
import re

import sympy as sp
from sympy.solvers.solveset import NonlinearError

from services.computation.expressions import finite
from services.computation.mathematics import real_domain
from .parser import Clarify, normalize, parse, variable
from .result import answer, close_symbolic, domain_terms, number, sampled, speak

_ALGEBRA = {
    "calculate": (lambda expr: expr, "Evaluate the operations in order"),
    "simplify": (sp.simplify, "Combine equivalent terms and apply identities"),
    "factor": (sp.factor, "Extract common factors and factor the remaining polynomial"),
    "expand": (sp.expand, "Distribute products and collect like terms"),
    "partial": (sp.apart, "Decompose the rational function into simpler fractions"),
}
_COMPARISON = {"<": (sp.Lt, lt), "<=": (sp.Le, le), ">": (sp.Gt, gt), ">=": (sp.Ge, ge), "!=": (sp.Ne, ne)}
_DOMAIN_NOTE = ("Expressions use the real-variable domain wherever the original expressions are defined.",)


def transform(operation, source):
    original = parse(source, preserve=True)
    value = finite(parse(source))
    method, rule = _ALGEBRA[operation]
    candidate = finite(method(value))
    display = str(candidate)
    if candidate.is_number and not candidate.is_Integer:
        display += f" (approximately {sp.N(candidate, 12)})"
    return answer("algebra", candidate, f"Start with {original}.", f"{rule} to get {candidate}.",
                  display=display, assumptions=_DOMAIN_NOTE,
                  check=(lambda: sampled(original, candidate), "Independent numeric evaluation of the original and result."))


def _split_variables(source):
    match = re.fullmatch(r"(.+?)\s+for\s+(.+)", source, re.I)
    if not match:
        return source, ()
    variables = tuple(variable(name.strip()) for name in re.split(r",|\band\b", match[2], flags=re.I))
    if len(set(variables)) != len(variables):
        raise ValueError("List each unknown only once.")
    return match[1], variables


def _unknowns(expressions, requested, source, *, system=False):
    symbols = set().union(*(expr.free_symbols for expr in expressions))
    if requested:
        if symbols - set(requested):
            if not system:
                raise ValueError("Substitute other symbols before solving this one-variable equation, or list them for a system.")
            raise ValueError("List all variables in the system or substitute values for the known variables.")
        return requested
    if len(symbols) == 1 or system and symbols:
        return tuple(sorted(symbols, key=str))
    raise Clarify(f"I understood: {source}. Which variable should I solve for? Add 'for x' or list the variables.")


def _polynomial(expr, symbol):
    try:
        return sp.Poly(expr, symbol)
    except sp.PolynomialError:
        return None


def equation(source):
    statement, requested = _split_variables(normalize(source))
    statement = re.sub(r"^system\s+", "", statement, flags=re.I)
    if re.search(r"[<>]|!=", statement):
        return inequality(statement, requested)
    equations = re.split(r"\s*(?:;|,|\band\b)\s*", statement, flags=re.I)
    pairs = []
    for item in equations:
        sides = item.split("=")
        if len(sides) > 2 or not sides[0].strip():
            raise ValueError("Write one equality per equation. Separate equations with semicolons.")
        lhs = parse(sides[0], preserve=True)
        rhs = parse(sides[1], preserve=True) if len(sides) == 2 else sp.S.Zero
        pairs.append((lhs, rhs))
    variables = _unknowns([expr for pair in pairs for expr in pair], requested, statement, system=len(pairs) > 1)
    if len(pairs) > 1:
        return _system(pairs, variables)
    if len(variables) != 1:
        raise Clarify(f"I understood: {statement}. Which single variable should I isolate?")

    lhs, rhs = pairs[0]
    var = variables[0]
    domain = real_domain(lhs, var).intersect(real_domain(rhs, var))
    delta = sp.cancel(lhs - rhs)
    roots = sp.solveset(delta, var, domain=domain)
    if roots.has(sp.ConditionSet):
        raise ValueError("A complete real solution set could not be determined.")
    polynomial = _polynomial(delta, var)
    steps = [f"Start with {lhs} = {rhs}."]
    if polynomial is not None and polynomial.degree() == 1 and roots != sp.S.EmptySet:
        coefficient, constant = polynomial.all_coeffs()
        steps.extend((f"Collect the terms in {var} and move constants to the right: {coefficient * var} = {-constant}.",
                      f"Divide by {coefficient}: {var} = {-constant / coefficient}."))
    elif polynomial is not None and polynomial.degree() > 1:
        steps.extend((f"Move the right side to the left: {delta} = 0.",
                      f"Factor over the rationals where possible: {sp.factor(delta)}. Find the real zeros."))
    else:
        steps.append(f"Solve {delta} = 0 on {domain} using the original sides' real domain.")
    shown = ("No real solutions." if roots is sp.S.EmptySet else f"{var}: all real numbers" if roots is sp.S.Reals
             else f"{var} in {roots}")
    speech = f"{var} equals {next(iter(roots))}" if isinstance(roots, sp.FiniteSet) and len(roots) == 1 else None
    return answer("algebra", roots, *steps, display=shown, latex=sp.latex(var) + r" \in " + sp.latex(roots),
                  speech=speak(speech) if speech else None, assumptions=_DOMAIN_NOTE,
                  check=(lambda: _check_roots(lhs, rhs, var, domain, delta, polynomial, roots),
                         "Root substitution into the original equation, or an exact identity or root-count check."))


def _equal(lhs, rhs, substitutions):
    left, right = number(lhs, substitutions), number(rhs, substitutions)
    if left is None or right is None:
        return False
    residual = sp.simplify(lhs.xreplace(substitutions) - rhs.xreplace(substitutions))
    return residual == 0 or close_symbolic(left, right, rel=1e-24, absolute=1e-45)


def _check_roots(lhs, rhs, var, domain, delta, polynomial, roots):
    if delta == 0:
        return roots == domain
    if roots is sp.S.EmptySet or isinstance(roots, sp.FiniteSet):
        if any(domain.contains(root) is not sp.S.true or not _equal(lhs, rhs, {var: root}) for root in roots):
            return False
        if polynomial is not None and domain is sp.S.Reals:
            return polynomial.count_roots(-sp.oo, sp.oo) == len(roots)
        if polynomial is not None:
            real_roots = set(polynomial.real_roots())
            return set(roots) == {root for root in real_roots if domain.contains(root) is sp.S.true}
        # shortcut: transcendental candidates are checked individually, revisit when completeness can be proved.
        if roots is not sp.S.EmptySet:
            return True
    return None


def _system(pairs, variables):
    if not 2 <= len(pairs) <= 6 or not 1 <= len(variables) <= 6:
        raise ValueError("Use at most six equations and six variables.")
    differences = [sp.cancel(lhs - rhs) for lhs, rhs in pairs]
    try:
        a, b = sp.linear_eq_to_matrix(differences, variables)
    except NonlinearError:
        a = b = None
    if a is not None:
        roots = sp.linsolve((a, b), variables)
        steps = (f"Collect coefficients into A and constants into b: A = {a.tolist()}, b = {list(b)}.",
                 "Eliminate variables in the augmented matrix to solve A x = b.")
    else:
        roots = sp.nonlinsolve(differences, variables)
        steps = ("Move all terms to the left in each equation: " + ", ".join(f"{d} = 0" for d in differences) + ".",
                 "Eliminate variables and solve the coupled system over the reals.")
        if isinstance(roots, sp.FiniteSet):
            roots = sp.FiniteSet(*(row for row in roots if not any(v.is_real is False for v in row)))
    if not isinstance(roots, sp.FiniteSet) and roots is not sp.S.EmptySet:
        raise ValueError("The complete system solution could not be expressed.")
    restrictions = domain_terms(side for pair in pairs for side in pair)

    def allowed(row):
        if any(not isinstance(value, sp.Expr) for value in row):
            raise ValueError("An explicit real solution family could not be found.")
        if any(value.is_real is False for value in row):
            return False
        substitutions = dict(zip(variables, row))
        for part in restrictions:
            value = part.xreplace(substitutions)
            if value.free_symbols:
                raise ValueError("This system has free variables with domain restrictions. Add equations or specify the free values.")
            if not (value.is_real is True and value.is_finite is True):
                return False
        return True

    had_candidates = roots is not sp.S.EmptySet
    roots = sp.FiniteSet(*(row for row in roots if allowed(row)))
    labels = ", ".join(map(str, variables))
    shown = f"({labels}) in {roots}" if roots is not sp.S.EmptySet else "No real solutions."

    def verify():
        rank = a.rank() if a is not None else None
        if roots is sp.S.EmptySet:
            if a is None:
                return None
            return a.row_join(b).rank() > rank or had_candidates and rank == len(variables)
        for row in roots:
            if any(not isinstance(value, sp.Expr) for value in row):
                return None
            substitutions = dict(zip(variables, row))
            free = set().union(*(v.free_symbols for v in row))
            if free:
                for lhs, rhs in pairs:
                    test = sampled(lhs.subs(substitutions, simultaneous=True), rhs.subs(substitutions, simultaneous=True))
                    if test is not True:
                        return test
                if rank is None or len(free) != len(variables) - rank:
                    return None
            else:
                if a is not None and rank != len(variables):
                    return False
                if not all(_equal(lhs, rhs, substitutions) for lhs, rhs in pairs):
                    return False
        return True

    return answer("algebra", roots, *steps, display=shown, latex=r"\left(" + labels + r"\right)\in " + sp.latex(roots),
                  assumptions=_DOMAIN_NOTE,
                  check=(verify, "Substitution into each original equation and a rank check for linear consistency."))


def inequality(statement, requested=()):
    parts = re.split(r"(<=|>=|!=|<|>)", statement)
    if len(parts) not in (3, 5):
        raise ValueError("Use a comparison such as x^2 < 4 or 1 <= 2x + 1 < 7.")
    expressions = [parse(item, preserve=True) for item in parts[::2]]
    variables = _unknowns(expressions, requested, statement)
    if len(variables) != 1:
        raise ValueError("A univariate inequality needs exactly one variable.")
    var = variables[0]
    domain = sp.Intersection(*(real_domain(expr, var) for expr in expressions))
    relations = [(left, operator, right) for left, operator, right in zip(expressions, parts[1::2], expressions[1:])]
    solution = domain
    for left, operator, right in relations:
        if left.has(sp.sin, sp.cos, sp.tan) or right.has(sp.sin, sp.cos, sp.tan):
            raise ValueError("Use a polynomial, rational, or nonperiodic inequality in one real variable.")
        relation = _COMPARISON[operator][0](left, right, evaluate=False)
        solution = solution.intersect(sp.solve_univariate_inequality(relation, var, relational=False, domain=domain))
    return answer("algebra", solution, f"Use the common real domain {domain}.",
                  "Find the zeros and excluded points, then retain intervals and endpoints satisfying every comparison.",
                  display=f"{var} in {solution}", latex=sp.latex(var) + r"\in " + sp.latex(solution),
                  check=(lambda: _check_inequality(solution, domain, relations, var),
                         "Independent signs on both sides of every real zero and pole, including endpoints."))


def _check_inequality(solution, domain, relations, var):
    points = domain.boundary
    if points is sp.S.EmptySet:
        points = set()
    elif isinstance(points, sp.FiniteSet):
        points = set(points)
    else:
        return None
    for left, _, right in relations:
        numerator, denominator = sp.fraction(sp.cancel(left - right))
        for part in (numerator, denominator):
            poly = _polynomial(part, var)
            if poly is None:
                return None
            if not poly.is_zero:
                points.update(poly.real_roots())
    edges = [-sp.oo, *sorted(points), sp.oo]

    def accepts(at):
        if domain.contains(at) is not sp.S.true:
            return False
        return all(bool(_COMPARISON[operator][1](left.subs(var, at), right.subs(var, at)))
                   for left, operator, right in relations)

    accepted = [sp.FiniteSet(point) for point in points if accepts(point)]
    for low, high in zip(edges, edges[1:]):
        test = (0 if not points else high - 1 if low is -sp.oo else low + 1 if high is sp.oo else (low + high) / 2)
        if accepts(test):
            accepted.append(sp.Interval.open(low, high))
    return sp.Union(*accepted) == solution
