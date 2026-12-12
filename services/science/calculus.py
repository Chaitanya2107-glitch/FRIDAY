"""Symbolic calculus with method-specific working and independent checks."""

import re

import sympy as sp

from services.computation.expressions import finite
from services.computation.mathematics import real_domain
from .parser import Clarify, normalize, parse, variable
from .result import answer, close, domain_terms, number, sampled


def _expression(source):
    match = re.fullmatch(r"(.+?)\s+(?:wrt|with respect to)\s+(\w+)", source, re.I)
    expr = finite(parse(match[1] if match else source, preserve=True))
    if match:
        return expr, variable(match[2])
    if len(expr.free_symbols) > 1:
        raise Clarify(f"I understood: {source}. Which variable should I use? Add 'wrt x'.")
    return expr, next(iter(expr.free_symbols), variable("x"))


def _solved(value):
    if value.has(sp.Integral, sp.Derivative, sp.Limit):
        raise ValueError("The symbolic operation did not produce an explicit result.")
    return finite(value)


def differentiate(source):
    order_match = re.search(r"\s+order\s+(\d+)$", source, re.I)
    order = int(order_match[1]) if order_match else 1
    if not 1 <= order <= 8:
        raise ValueError("Derivative order must be between 1 and 8.")
    expr, var = _expression(source[:order_match.start()] if order_match else source)
    derivative = _solved(sp.simplify(sp.diff(expr, var, order)))
    rules = []
    if expr.is_Add:
        rules.append("differentiate each term of the sum")
    if any(power.exp.has(var) for power in expr.atoms(sp.Pow)):
        rules.append("use logarithmic differentiation for a variable exponent")
    if any(power.base.has(var) and power.exp.is_number for power in expr.atoms(sp.Pow)):
        rules.append("use d(u^n)/dx = n*u^(n-1)*du/dx")
    if expr.has(sp.sin, sp.cos, sp.tan, sp.log, sp.exp) or len(expr.args) > 1 and expr.is_Mul:
        rules.append("apply the product or chain rule where terms depend on the variable")
    if not rules:
        rules.append("constants differentiate to zero and the variable differentiates to one")

    def difference(point):
        step = sp.Rational(1, 10**5)
        center = point.get(var, sp.S.One) - order * step / 2
        neighbors = [number(expr, {**point, var: center + k * step}) for k in range(order + 1)]
        if any(value is None or value.is_real is not True for value in neighbors):
            return None
        check = sum((-1)**(order - k) * sp.binomial(order, k) * value for k, value in enumerate(neighbors)) / step**order
        return check.evalf(30)

    return answer("calculus", derivative, f"Differentiate {expr} with respect to {var}; order {order}.",
                  "; ".join(rules).capitalize() + ".", f"Collect the result: {derivative}.",
                  assumptions=("Valid where the original function has the requested derivative.",),
                  check=(lambda: sampled(expr, derivative, difference, tolerance=2e-5),
                         "High-precision central differences at admissible points."))


def integrate(source):
    bounds = re.search(r"\s+from\s+(.+?)\s+to\s+(.+)$", source, re.I)
    expr, var = _expression(source[:bounds.start()] if bounds else source)
    if not bounds:
        primitive = _solved(sp.integrate(expr, var))
        if expr.is_rational_function(var):
            primitive = primitive.replace(lambda item: item.func == sp.log and item.args[0].is_real,
                                          lambda item: sp.log(sp.Abs(item.args[0])))
        shown = f"{primitive} + C"
        return answer("calculus", primitive, f"Integrate {expr} with respect to {var}.",
                      f"Find an antiderivative term by term where applicable: {primitive}.",
                      "Add the arbitrary constant C.", display=shown, latex=sp.latex(primitive) + " + C",
                      check=(lambda: _identity(sp.diff(primitive, var), expr),
                             "Differentiate the antiderivative and compare with the original integrand."),
                      assumptions=("The antiderivative is valid on intervals in its real domain.",))
    low, high = (finite(parse(bound), numeric=True) for bound in bounds.groups())
    if expr.free_symbols - {var}:
        raise ValueError("Definite integrals require numeric parameters and bounds.")
    interval = sp.Interval.open(min(low, high), max(low, high)) if low != high else sp.S.EmptySet
    if interval.is_subset(real_domain(expr, var)) is not True:
        raise ValueError("The integrand is not continuous and real throughout the open interval. Split it at any singularities.")
    value = _solved(sp.integrate(expr, (var, low, high)))
    return answer("calculus", value, f"Integrate {expr} over {var} from {low} to {high}.",
                  f"Evaluate the definite integral on that real interval: {value}.",
                  assumptions=("Interior singularities and principal values are excluded.",),
                  check=(lambda: _quadrature(expr, var, low, high, value),
                         "Independent numerical quadrature of the original definite integral."))


def _identity(derived, original):
    if sp.simplify(derived - original) == 0:
        return True
    return sampled(original, derived)


def _quadrature(expr, var, low, high, candidate):
    reference = sp.Integral(expr, (var, low, high)).evalf(25)
    if reference.is_number and reference.is_finite and reference.is_real:
        return close(candidate, reference, rel=1e-8, absolute=1e-10)
    return None


def limit(source):
    source = re.sub(r"^of\s+", "", source, flags=re.I)
    match = re.fullmatch(r"(.+?)\s+as\s+(\w+)\s*->\s*(.+?)(?:\s+(?:side\s+)?(left|right))?", source, re.I)
    if not match:
        raise ValueError("Use 'limit sin(x)/x as x -> 0', optionally followed by 'side left' or 'side right'.")
    expr, var = finite(parse(match[1], preserve=True)), variable(match[2])
    point = parse(match[3], infinity=True)
    if point not in {sp.oo, -sp.oo}:
        finite(point, numeric=True)
    side = (match[4] or "").lower()
    if point in {sp.oo, -sp.oo} and side:
        raise ValueError("A limit at infinity already has an approach direction.")
    directions = (("-",) if side == "left" else ("+",) if side or point in {sp.oo, -sp.oo} else ("-", "+"))
    if point not in {sp.oo, -sp.oo} and not (expr.free_symbols - {var}):
        domain = real_domain(expr, var)
        for direction in directions:
            subset = domain.intersect(sp.Interval.open(-sp.oo, point) if direction == "-" else sp.Interval.open(point, sp.oo))
            if subset is sp.S.EmptySet:
                raise ValueError(f"The real domain does not approach {point} from the {'left' if direction == '-' else 'right'}.")
            try:
                endpoint = subset.sup if direction == "-" else subset.inf
            except NotImplementedError:
                continue
            if endpoint != point:
                raise ValueError(f"The real domain does not approach {point} from the {'left' if direction == '-' else 'right'}.")
    values = [sp.limit(expr, var, point, dir=direction) for direction in directions]
    if len(values) == 2 and sp.simplify(values[0] - values[1]) != 0 and values[0] != values[1]:
        raise ValueError(f"The two-sided limit does not exist: left {values[0]}, right {values[1]}.")
    candidate = values[0]
    if not isinstance(candidate, sp.Expr) or candidate.has(sp.Limit, sp.nan, sp.zoo, sp.AccumBounds):
        raise ValueError("A definite limit value could not be found.")
    if candidate.is_real is False and candidate not in {sp.oo, -sp.oo}:
        raise ValueError("There is no real limit value in the requested direction.")
    approach = f"{var} approaches {point}" + (f" from the {side}" if side else "")

    def verify():
        if expr.free_symbols - {var}:
            return None
        for direction in directions:
            probes = [sp.Integer(10)**size * sp.sign(point) if point in {sp.oo, -sp.oo} else
                      point + (1 if direction == "+" else -1) / sp.Integer(10)**size for size in (4, 7, 10, 13)]
            evaluated = [number(expr, {var: probe}) for probe in probes]
            if any(v is None or v.is_real is not True for v in evaluated):
                return None
            if candidate in {sp.oo, -sp.oo}:
                magnitudes = [val * sp.sign(candidate) for val in evaluated]
                if not (magnitudes[-1] > 100 and all(a < b for a, b in zip(magnitudes, magnitudes[1:]))):
                    return None
            elif not all(close(sample, candidate, rel=1e-6, absolute=1e-8) for sample in evaluated[-2:]):
                return None
        return True

    return answer("calculus", candidate, f"Evaluate {expr} as {approach}.",
                  "Compare the left and right limits." if len(directions) == 2 else "Use the specified direction of approach.",
                  check=(verify, "High-precision samples approaching the limit in each requested direction."))


def series(source):
    match = re.fullmatch(r"(.+?)\s+order\s+(\d+)", source, re.I)
    if not match or not 1 <= int(match[2]) <= 12:
        raise ValueError("Use 'series exp(x) wrt x at 0 order 5' with order from 1 to 12.")
    source, order = match[1], int(match[2])
    approach = re.fullmatch(r"(.+?)\s+as\s+(\w+)\s*->\s*(.+)", source, re.I)
    if approach:
        expr, var = _expression(f"{approach[1]} wrt {approach[2]}")
        center = finite(parse(approach[3]), numeric=True)
    else:
        at = re.fullmatch(r"(.+?)\s+at\s+(.+)", source, re.I)
        expr, var = _expression(at[1] if at else source)
        center = finite(parse(at[2]), numeric=True) if at else sp.S.Zero
    candidate = _solved(sp.series(expr, var, center, order))

    def verify():
        u = sp.Dummy()
        try:
            polynomial = sp.Poly(candidate.removeO().subs(var, u + center), u)
        except sp.PolynomialError:
            return None
        for k in range(order):
            expected = sp.diff(expr, var, k).subs(var, center) / sp.factorial(k)
            if expected.is_finite is not True:
                return None
            if sp.simplify(polynomial.nth(k) - expected) != 0:
                return False
        return polynomial.degree() < order

    return answer("calculus", candidate, f"Expand {expr} about {var} = {center} through degree {order - 1}.",
                  "The degree-k Taylor coefficient is the kth derivative at the center divided by k!.",
                  check=(verify, "Each Taylor coefficient independently compared with the derivative definition."))


def ode(source):
    statement, *initials = source.split(";")
    match = re.fullmatch(r"(.+?)\s+(?:wrt|with respect to)\s+(\w+)", statement.strip(), re.I)
    var = variable(match[2] if match else "x")
    statement = match[1] if match else statement.strip()
    if statement.count("=") != 1 or not re.search(r"\by'{1,2}(?!')", statement):
        raise ValueError("Use 'ode y' = 2y', optionally followed by '; y(0)=1'.")
    if var.name == "y" or len(initials) > 2:
        raise ValueError("Use y as the dependent variable and at most two initial conditions.")
    y = sp.Function("y")(var)
    first, second = sp.Symbol("d_first"), sp.Symbol("d_second")
    names = {var.name: var, "y": sp.Symbol("y", real=True), first.name: first, second.name: second}
    statement = re.sub(r"\by''(?!')", second.name, statement)
    statement = re.sub(r"\by'(?!')", first.name, statement)
    lhs, rhs = (parse(side, names=names, preserve=True) for side in statement.split("="))
    fields = {names["y"]: y, first: y.diff(var), second: y.diff(var, 2)}
    model = sp.Eq(lhs.xreplace(fields), rhs.xreplace(fields), evaluate=False)
    initial_values, conditions = {}, []
    for item in initials:
        initial = re.fullmatch(r"\s*y('?)\((.+?)\)\s*=\s*(.+)", item)
        if not initial:
            raise ValueError("Write initial conditions as y(0)=1 or y'(0)=2.")
        at, magnitude = [finite(parse(v), numeric=True) for v in initial.group(2, 3)]
        field = y.diff(var) if initial[1] else y
        key = field.subs(var, at)
        if key in initial_values:
            raise ValueError("List each initial condition only once.")
        initial_values[key] = magnitude
        conditions.append((int(bool(initial[1])), at, magnitude))
    result = sp.dsolve(model, y, ics=initial_values or None)
    if not isinstance(result, sp.Equality) or result.lhs != y:
        raise ValueError("An explicit single solution family was not found for this ODE.")
    candidate = _solved(result.rhs)
    substitutions = {names["y"]: candidate, first: candidate.diff(var), second: candidate.diff(var, 2)}
    order = 2 if lhs.has(second) or rhs.has(second) else 1
    for _, at, _ in conditions:
        point = {key: expression.subs(var, at) for key, expression in substitutions.items()}
        point[var] = at
        for part in domain_terms((lhs, rhs)):
            value = part.xreplace(point)
            if value.is_finite is False or value.is_real is False:
                raise ValueError("An original ODE term is undefined at a supplied initial point.")

    def verify():
        if any(sp.simplify(candidate.diff(var, degree).subs(var, at) - value) != 0 for degree, at, value in conditions):
            return False
        return _identity(lhs.subs(substitutions, simultaneous=True), rhs.subs(substitutions, simultaneous=True))

    return answer("calculus", result, f"Write the order-{order} differential equation as {model.lhs} = {model.rhs}.",
                  "Solve for y as a function of the independent variable and apply any supplied initial values.",
                  display=f"{y} = {candidate}", assumptions=("Valid on intervals where all terms of the original ODE are defined.",),
                  check=(verify, "Substitute the solution and its derivatives into the ODE and check initial values."))
