"""Readings, first-order uncertainties and local lab report export."""

from dataclasses import dataclass
from decimal import Decimal, localcontext
import io
import math
from pathlib import Path
import re
import statistics
from tempfile import mkdtemp

_NUM = re.compile(r'[+-]?(?:\d{1,16}(?:\.\d{0,16})?|\.\d{1,16})(?:[eE][+-]?\d{1,2})?')
_HEADERS = {('y',), ('x', 'y'), ('y', 'uy'), ('x', 'y', 'uy'), ('x', 'y', 'ux', 'uy')}
MAX_CHARS = 32000


def _reading(text):
    if not _NUM.fullmatch(text):
        raise ValueError('Readings and uncertainties must be finite decimal numbers.')
    result = Decimal(text)
    if abs(result) > Decimal('1e50'):
        raise ValueError('Reading magnitude must be at most 1e50.')
    return result


def table(text):
    """Accept CSV, TSV, whitespace rows or one comma-separated series."""
    if not isinstance(text, str) or len(text) > MAX_CHARS:
        raise ValueError('Use a table of at most 32,000 characters.')
    lines = [line.strip() for line in text.replace('−', '-').strip().splitlines() if line.strip()]
    if len(lines) == 1:
        parts = re.split(r'\s*,\s*', lines[0].strip('[]'))
        lines = parts if all(_NUM.fullmatch(part) for part in parts) else lines
    rows = [re.split(r'\s*,\s*|\s+', line) for line in lines]
    if not rows:
        raise ValueError('Enter at least two readings.')
    header = tuple(item.lower().replace('_', '') for item in rows[0])
    if header in _HEADERS:
        rows.pop(0)
    else:
        header = {1: ('y',), 2: ('x', 'y'), 3: ('x', 'y', 'uy'), 4: ('x', 'y', 'ux', 'uy')}.get(len(rows[0]), ())
    if not header or not 2 <= len(rows) <= 1000 or any(len(row) != len(header) for row in rows):
        raise ValueError('Use 2–1,000 rows with y, x y, or an x y ux uy header for uncertainties.')
    columns = {key: tuple(_reading(value) for value in column) for key, column in zip(header, zip(*rows))}
    if any(value < 0 for key, values in columns.items() if key.startswith('u') for value in values):
        raise ValueError('Instrument uncertainties must be nonnegative.')
    return columns


def clipboard_table(text):
    if '\n' not in text or len(text) > MAX_CHARS:
        return 0
    try:
        table(text)
    except ValueError:
        return 0
    return .985


@dataclass(frozen=True)
class Summary:
    mean: float
    sd: float
    se: float
    uncertainty: float
    resolution: int


@dataclass(frozen=True)
class Fit:
    slope: float
    intercept: float
    slope_se: float | None
    intercept_se: float | None


@dataclass(frozen=True)
class Report:
    columns: dict
    summary: dict
    errors: dict
    fit: Fit | None
    formula: str = ''
    propagated: tuple[float, float] | None = None


def _fit(x, y):
    x, y = tuple(map(float, x)), tuple(map(float, y))
    center_x = statistics.fmean(x)
    dx = [value - center_x for value in x]
    center = statistics.fmean(y)
    sxx = math.fsum(value**2 for value in dx)
    if max(x) == min(x) or sxx == 0:
        return None
    slope = math.fsum(a * (b - center) for a, b in zip(dx, y)) / sxx
    intercept = center - slope * center_x
    if len(x) == 2:
        return Fit(slope, intercept, None, None)
    sigma = math.sqrt(math.fsum((b - center - slope * a)**2 for a, b in zip(dx, y)) / (len(x) - 2))
    return Fit(slope, intercept, sigma / math.sqrt(sxx),
               sigma * math.hypot(1 / math.sqrt(len(x)), center_x / math.sqrt(sxx)))


def _propagate(formula, summaries):
    import sympy as sp
    from .grading import expression

    source = re.sub(r'^\s*[a-zA-Z][a-zA-Z0-9_]{0,15}\s*=\s*', '', formula)
    names = {name: sp.Symbol(name, real=True) for name in summaries}
    expr = expression(source, names)
    point = {names[name]: summary.mean for name, summary in summaries.items()}
    try:
        value = float(expr.subs(point))
        uncertainty = math.hypot(*(float(sp.diff(expr, symbol).subs(point)) * summaries[name].uncertainty
                                   for name, symbol in names.items()))
    except (ArithmeticError, TypeError, ValueError):
        raise ValueError('The formula and its derivatives must be finite and real at the means.') from None
    if not math.isfinite(value) or not math.isfinite(uncertainty):
        raise ValueError('The formula and its derivatives must be finite and real at the means.')
    return value, uncertainty


def analyze(text, *, instrument_x='', instrument_y='', formula=''):
    columns = table(text)
    summary, errors = {}, {}
    if instrument_x.strip() and 'x' not in columns:
        raise ValueError('An x instrument uncertainty requires an x column.')
    for name, text in (('x', instrument_x), ('y', instrument_y)):
        if name not in columns:
            continue
        values = columns[name]
        instrument = float(_reading(text.strip())) if text.strip() else 0.
        if instrument < 0:
            raise ValueError('Instrument uncertainties must be nonnegative.')
        per_reading = tuple(map(float, columns.get('u' + name, (0,) * len(values))))
        mean = statistics.fmean(values)
        sd = float(statistics.stdev(values))
        se = sd / math.sqrt(len(values))
        combined = math.hypot(se, instrument, math.hypot(*per_reading) / len(values))
        summary[name] = Summary(mean, sd, se, combined, max(value.as_tuple().exponent for value in values))
        errors[name] = tuple(math.hypot(a, instrument) for a in per_reading)
    fit = _fit(columns['x'], columns['y']) if 'x' in columns else None
    propagated = _propagate(formula, summary) if formula.strip() else None
    return Report(columns, summary, errors, fit, formula.strip(), propagated)


def _rounded(value, place):
    with localcontext() as context:
        context.prec = 200
        rounded = Decimal(str(value)).quantize(Decimal(1).scaleb(place))
    return str(abs(rounded) if rounded.is_zero() else rounded)


def _place(value):
    number = Decimal(str(value))
    return number.adjusted() - int(number.as_tuple().digits[0] in {1, 2})


def _uncertainty(value):
    return _rounded(value, _place(value)) if value else '0'


def estimate(value, uncertainty, resolution=None):
    if uncertainty is None:
        return f'{value:.6g} (uncertainty needs at least three pairs)'
    if uncertainty == 0:
        return f'{_rounded(value, resolution) if resolution is not None else f"{value:.6g}"} ± 0'
    place = _place(uncertainty)
    return f'{_rounded(value, place)} ± {_rounded(uncertainty, place)}'


def calculations(report):
    lines = [f'{name}: mean {estimate(row.mean, row.uncertainty, row.resolution)}; sample SD {_uncertainty(row.sd)}; standard error {_uncertainty(row.se)}.'
             for name, row in report.summary.items()]
    if report.fit:
        fit = report.fit
        lines += [f'Least-squares slope: {estimate(fit.slope, fit.slope_se)}.',
                  f'Least-squares intercept: {estimate(fit.intercept, fit.intercept_se)}.']
    elif 'x' in report.columns:
        lines.append('A best-fit line requires distinct x values.')
    if report.propagated is not None:
        lines.append(f'{report.formula}: {estimate(*report.propagated)} (first-order propagated uncertainty).')
    return '\n'.join(lines)


def plot(report):
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure

    fig = Figure(figsize=(6.4, 4.2), layout='constrained')
    FigureCanvasAgg(fig)
    ax = fig.subplots()
    y = tuple(map(float, report.columns['y']))
    paired = 'x' in report.columns
    x = tuple(map(float, report.columns['x'])) if paired else range(1, len(y) + 1)
    xerr, yerr = report.errors.get('x', ()), report.errors['y']
    ax.errorbar(x, y, xerr=xerr if any(xerr) else None, yerr=yerr if any(yerr) else None, fmt='o', markersize=4,
                capsize=3, color='#2459a6', label='Readings')
    if report.fit:
        limits = [min(x), max(x)]
        ax.plot(limits, [report.fit.slope * point + report.fit.intercept for point in limits],
                color='#993b35', label='Least-squares fit')
        ax.legend()
    ax.set(xlabel='x' if paired else 'Reading number', ylabel='y', title='Lab readings')
    ax.grid(alpha=.2)
    target = io.BytesIO()
    fig.savefig(target, format='png', dpi=150)
    return target.getvalue()


def markdown(report):
    labels = report.columns.keys()
    table_heading = '| ' + ' | '.join(labels) + ' |\n|' + ' --- |' * len(labels)
    rows = '\n'.join('| ' + ' | '.join(map(str, row)) + ' |' for row in zip(*report.columns.values()))
    result = estimate(*report.propagated) if report.propagated is not None else estimate(
        report.summary['y'].mean, report.summary['y'].uncertainty, report.summary['y'].resolution)
    return (f'# Lab report\n\n## Aim\n[State the quantity or relationship being measured.]\n\n'
            f'## Apparatus\n- [Instrument, range and resolution]\n- [Other equipment]\n\n'
            f'## Readings\n{table_heading}\n{rows}\n\n## Calculations\n{calculations(report)}\n\n'
            'Mean uncertainty combines the standard error, independent per-reading instrument uncertainties '
            'and any shared instrument uncertainty in quadrature. Propagation assumes independent inputs. '
            'Fit errors use the residuals of unweighted least squares.\n\n'
            f'## Graph\n![Graph of lab readings](graph.png)\n\n## Result\n{result}\n\n'
            '## Sources of error\n- [Instrument resolution or calibration]\n- [Random variation or model limitations]\n')


def save(report, selected):
    parent = Path(selected).resolve(strict=True)
    if not parent.is_dir():
        raise ValueError('Choose an existing folder.')
    png, text = plot(report), markdown(report)
    lab = parent if parent.name.casefold() == 'lab' else parent / 'Lab'
    lab.mkdir(exist_ok=True)
    if lab.resolve() != lab:
        raise ValueError('Choose the Lab folder directly if it points elsewhere.')
    folder = Path(mkdtemp(prefix='report-', dir=lab))
    try:
        (folder / 'graph.png').write_bytes(png)
        (folder / 'report.md').write_text(text, encoding='utf-8')
    except OSError:
        for file in (folder / 'graph.png', folder / 'report.md'):
            file.unlink(missing_ok=True)
        folder.rmdir()
        raise
    return folder
