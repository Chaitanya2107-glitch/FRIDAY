"""NumPy/SciPy statistics with separate scalar formulas for verification."""

import math
import re

import numpy as np
from scipy import special, stats

from services.computation.expressions import finite
from .parser import parse
from .physics import assignments
from .result import answer, close


def _scalar(source):
    value = float(finite(parse(source), numeric=True))
    if not math.isfinite(value):
        raise ValueError("Use a finite number.")
    return value


def _data(source):
    entries = parse(source, lists=True)
    if not isinstance(entries, list) or any(isinstance(item, list) for item in entries):
        raise ValueError("Use a bracketed list of finite real observations.")
    entries = [finite(entry, numeric=True) for entry in entries]
    values = [float(entry) for entry in entries]
    if not all(math.isfinite(v) and abs(v) <= 1e100 for v in values):
        raise ValueError("Statistics accepts observations with magnitude at most 1e100.")
    if len(set(values)) < len(set(entries)) or any(value == 0 and entry.is_zero is False for value, entry in zip(values, entries)):
        raise ValueError("These observations cannot be distinguished at the calculator's numeric precision.")
    return values


def _summary(values, correction):
    mean = math.fsum(values) / len(values)
    variance = math.fsum((value - mean)**2 for value in values) / (len(values) - correction)
    return mean, variance


def _descriptive(operation, source):
    match = re.fullmatch(r"(.+?)(?:\s+(sample|population))?", source.strip(), re.I)
    values = _data(match[1])
    correction = int((match[2] or "").casefold() == "sample")
    if len(values) <= correction:
        raise ValueError("A sample standard deviation requires at least two values.")
    mean, median, var, sd = map(float, (np.mean(values), np.median(values), np.var(values, ddof=correction),
                                        np.std(values, ddof=correction)))
    method = "sample" if correction else "population"
    estimates = {"mean": mean, "median": median, "variance": var, "std": sd}
    result = estimates.get(operation)
    text = f"{operation} = {result:.12g}" if result is not None else (
        f"count = {len(values)}; mean = {mean:.12g}; median = {median:.12g}; {method} variance = {var:.12g}; {method} std = {sd:.12g}")
    steps = {
        "mean": f"Sum the observations and divide by the count, {len(values)}.",
        "median": "Sort the observations and take the middle value or average the middle pair.",
        "variance": f"Sum the squared deviations from the mean and divide by n − {correction}.",
        "std": f"Take the square root of the sum of squared deviations divided by n − {correction}.",
    }

    def verify():
        ref_mean, ref_var = _summary(values, correction)
        ordered = sorted(values)
        mid = len(values) // 2
        ref = dict(mean=ref_mean, median=(ordered[(len(values) - 1) // 2] + ordered[mid]) / 2,
                   variance=ref_var, std=math.sqrt(ref_var))
        keys = (operation,) if operation else estimates.keys()
        return all(close(estimates[key], ref[key], absolute=1e-13) for key in keys)

    return answer("statistics", text, *(steps.values() if operation is None else [steps[operation]]),
                  details=estimates, check=(verify, "Compute the reported statistics independently using scalar sums and sorting."))


def regression(source):
    parts = source.split(";")
    if len(parts) != 2:
        raise ValueError("Use 'stats regression [x1,x2,x3]; [y1,y2,y3]'.")
    x, y = map(_data, parts)
    if len(x) != len(y) or len(x) < 2 or max(x) == min(x) or max(y) == min(y):
        raise ValueError("Provide equally sized, nonconstant x and y samples with at least two observations.")
    fit = stats.linregress(x, y)
    slope, intercept, r2 = map(float, (fit.slope, fit.intercept, fit.rvalue**2))
    if not all(math.isfinite(v) for v in (slope, intercept, r2)):
        raise ValueError("The samples do not yield a finite regression.")

    def verify():
        mx, vx = _summary(x, 0)
        my, vy = _summary(y, 0)
        covariance = math.fsum((a - mx) * (b - my) for a, b in zip(x, y)) / len(x)
        expected_slope = covariance / vx
        residual = math.fsum((b - (slope * a + intercept))**2 for a, b in zip(x, y))
        return (close(slope, expected_slope) and close(intercept, my - expected_slope * mx)
                and close(r2, 1 - residual / (len(y) * vy)))

    return answer("statistics", f"slope = {slope:.12g}; intercept = {intercept:.12g}; R squared = {r2:.12g}",
                  "Fit the least-squares line. The slope is covariance divided by x variance.",
                  "Set the intercept so the line passes through the sample means. Compute the coefficient of determination.",
                  details=dict(slope=slope, intercept=intercept, r_squared=r2),
                  check=(verify, "Recompute the coefficients from scalar sums and R squared from unexplained variance."))


def confidence(source):
    parts = source.split(";")
    values = _data(parts[0])
    match = re.fullmatch(r"\s*level\s*=\s*(.+?)(%)?\s*", parts[1], re.I) if len(parts) == 2 else None
    if len(parts) > 2 or len(parts) == 2 and match is None:
        raise ValueError("Use 'stats confidence [1,2,3,4]; level=95%'.")
    level = _scalar(match[1]) / (100 if match[2] else 1) if match else .95
    if len(values) < 2 or not 0 < level < 1:
        raise ValueError("Use at least two observations and a confidence level strictly between zero and one.")
    mean, se = float(np.mean(values)), float(stats.sem(values))
    if not se:
        raise ValueError("A Student t interval requires nonzero sample variance.")
    low, high = (float(v) for v in stats.t.interval(level, len(values) - 1, loc=mean, scale=se))
    if not math.isfinite(low) or not math.isfinite(high):
        raise ValueError("The confidence interval is outside numeric range.")

    def verify():
        center, variance = _summary(values, 1)
        scale = math.sqrt(variance / len(values))
        left_tail = special.stdtr(len(values) - 1, (low - center) / scale)
        right_tail = special.stdtr(len(values) - 1, (center - high) / scale)
        return close(left_tail, (1 - level) / 2) and close(right_tail, left_tail)

    return answer("statistics", f"{level:.8%} confidence interval: [{low:.12g}, {high:.12g}]".replace(".00000000%", "%"),
                  f"Compute the sample mean {mean:.12g} and standard error {se:.12g}.",
                  f"Use the two-sided Student t quantiles with {len(values) - 1} degrees of freedom.",
                  assumptions=("Independent observations and an approximately normal sampling distribution for the mean.",),
                  details=dict(lower=low, upper=high, confidence=level),
                  check=(verify, "Evaluate the t CDF at both reported edges using independent sample moments."))


def t_test(source):
    parts = source.split(";")
    if len(parts) != 2:
        raise ValueError("Use 'stats t-test [2,3,4]; mu=0' or 'stats t-test [2,3,4]; [0,1,2]'.")
    x = _data(parts[0])
    if len(x) < 2:
        raise ValueError("A t-test needs at least two observations per sample.")
    match = re.fullmatch(r"\s*mu\s*=\s*(.+)", parts[1], re.I)
    mean_x, var_x = _summary(x, 1)
    if match:
        mu = _scalar(match[1])
        if not var_x:
            raise ValueError("The t statistic is undefined with zero sample variance.")
        result = stats.ttest_1samp(x, mu)
        expected = (mean_x - mu) / math.sqrt(var_x / len(x))
        df = len(x) - 1
        method = "one-sample"
    else:
        y = _data(parts[1])
        if len(y) < 2:
            raise ValueError("A t-test needs at least two observations per sample.")
        mean_y, var_y = _summary(y, 1)
        a, b = var_x / len(x), var_y / len(y)
        if not a and not b:
            raise ValueError("The t statistic is undefined when both samples have zero variance.")
        result = stats.ttest_ind(x, y, equal_var=False)
        expected = (mean_x - mean_y) / math.sqrt(a + b)
        df = 1 / ((a / (a + b))**2 / (len(x) - 1) + (b / (a + b))**2 / (len(y) - 1))
        method = "Welch two-sample"
    candidate, probability = float(result.statistic), float(result.pvalue)
    if not all(math.isfinite(v) for v in (candidate, probability)):
        raise ValueError("The t-test did not produce a finite statistic and probability.")

    def verify():
        tail = float(special.betainc(df / 2, .5, df / (df + expected**2)))
        if probability == tail == 0:
            return None
        return close(candidate, expected) and close(result.df, df) and close(probability, tail, rel=1e-8, absolute=0)

    return answer("statistics", f"t = {candidate:.12g}; df = {df:.12g}; two-sided p = {probability:.12g}",
                  f"For the {method} test, divide the mean difference by its estimated standard error.",
                  "Find the two-sided tail probability of the corresponding Student t distribution.",
                  assumptions=("Independent observations and approximately normal means.",),
                  details=dict(statistic=candidate, df=df, p_value=probability),
                  check=(verify, "Recompute t and degrees of freedom from scalar moments, then use the incomplete beta function for p."))


def _probability(candidate, ref, steps, *, strictly_positive, strictly_below_one):
    if not all(math.isfinite(value) for value in (candidate, ref)):
        raise ValueError("The probability did not yield a finite number.")
    def verify():
        if (candidate == ref == 0 and strictly_positive) or (candidate == ref == 1 and strictly_below_one):
            return None
        return 0 <= candidate <= 1 and close(candidate, ref, rel=2e-8, absolute=0)
    boundary = candidate == 0 and strictly_positive or candidate == 1 and strictly_below_one
    approximation = f"{candidate:.17g}" if not boundary and f"{candidate:.12g}" == "1" and candidate < 1 else f"{candidate:.12g}"
    display = f"P approximately {approximation} (numerical precision limit)" if boundary else f"P = {approximation}"
    return answer("statistics", candidate, *steps, display=display,
                  details={"probability": candidate},
                  check=(verify, "Compare with an independent probability formula and check the result is between zero and one."))


def normal(source):
    known = assignments(source)
    events = set(known) & {"below", "above", "between"}
    if len(events) != 1 or known.keys() - events - {"mean", "sd"}:
        raise ValueError("Specify optional mean, positive sd, and one event: below, above or between.")
    mean, sd = _scalar(known.get("mean", "0")), _scalar(known.get("sd", "1"))
    if sd <= 0:
        raise ValueError("Normal standard deviation must be positive.")
    event = events.pop()
    entries = known[event].split(",")
    if len(entries) != (2 if event == "between" else 1):
        raise ValueError("Use one cutoff, or two comma-separated bounds with 'between'.")
    z = [(_scalar(bound) - mean) / sd for bound in entries]
    if not all(math.isfinite(v) for v in z):
        raise ValueError("The standardized cutoff is outside numeric range.")
    sf = lambda x: math.erfc(x / math.sqrt(2)) / 2
    if event == "above":
        value, reference = stats.norm.sf(z[0]), sf(z[0])
    elif event == "below":
        value, reference = stats.norm.cdf(z[0]), sf(-z[0])
    else:
        low, high = z
        if low > high:
            raise ValueError("List the lower bound first.")
        if low < 0:
            value, reference = stats.norm.cdf(high) - stats.norm.cdf(low), sf(-high) - sf(-low)
        else:
            value, reference = stats.norm.sf(low) - stats.norm.sf(high), sf(low) - sf(high)
    return _probability(float(value), reference, ("Standardize each cutoff using z = (x − mean) / sd.",
                        f"Evaluate the normal probability {event} with standardized cutoff(s) {z}."),
                        strictly_positive=len(z) == 1 or z[0] < z[1], strictly_below_one=True)


def binomial(source):
    known = assignments(source)
    events = set(known) & {"exactly", "at_most", "at_least", "between"}
    if len(events) != 1 or set(known) - events != {"n", "p"}:
        raise ValueError("Supply n, p and exactly one of exactly, at_most, at_least or between.")
    n, p = (finite(parse(known[key]), numeric=True) for key in ("n", "p"))
    if n.is_integer is not True or not 0 <= n <= 1000 or not 0 <= p <= 1:
        raise ValueError("Use 0–1000 integer trials and a probability from zero to one.")
    if 0 < p < 1 and float(p) in {0, 1}:
        raise ValueError("This probability is too close to zero or one at the calculator's numeric precision.")
    p = float(p)
    n = int(n)
    event = events.pop()
    entries = [finite(parse(v), numeric=True) for v in known[event].split(",")]
    if len(entries) != (2 if event == "between" else 1) or not all(v.is_integer is True for v in entries):
        raise ValueError("The count or count range must contain integers.")
    k = int(entries[0])
    low, high = {"exactly": (k, k), "at_least": (k, n), "at_most": (0, k),
                 "between": (k, int(entries[-1]))}[event]
    if event == "between" and low > high:
        raise ValueError("List the lower count first.")
    a, b = max(low, 0), min(high, n)
    if event == "exactly":
        candidate = stats.binom.pmf(k, n, p)
    elif a > b:
        candidate = 0.0
    elif b == n:
        candidate = stats.binom.sf(a - 1, n, p)
    elif a == 0:
        candidate = stats.binom.cdf(b, n, p)
    else:
        candidate = np.sum(stats.binom.pmf(np.arange(a, b + 1), n, p))
    if p in {0, 1}:
        reference = float(a <= n * p <= b)
    else:
        reference = math.fsum(math.exp(math.log(math.comb(n, j)) + j * math.log(p) + (n - j) * math.log1p(-p))
                              for j in range(a, b + 1))
    return _probability(float(candidate), reference, (f"Use {n} independent trials with success probability {p:g}.",
                        f"Sum binomial probabilities for counts {a} to {b} within the support."),
                        strictly_positive=a <= b and 0 < p < 1,
                        strictly_below_one=(a > 0 or b < n) and 0 < p < 1)


def solve(source):
    if source.startswith(("[", "(")):
        return _descriptive(None, source)
    operation, _, payload = source.partition(" ")
    operation = operation.casefold()
    operation = {"stdev": "std", "stddev": "std", "t_test": "t-test", "ci": "confidence"}.get(operation, operation)
    if operation in {"mean", "median", "std", "variance"}:
        return _descriptive(operation, payload)
    methods = {"regression": regression, "confidence": confidence, "t-test": t_test, "normal": normal, "binomial": binomial}
    if operation in methods:
        return methods[operation](payload)
    raise ValueError("Use stats mean, median, std, variance, regression, confidence, t-test, normal or binomial.")
