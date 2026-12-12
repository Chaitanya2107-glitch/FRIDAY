"""Offline Pint quantities shared by conversions, physics and chemistry."""

from functools import lru_cache
import math
import operator
import re

import pint
from services.computation.expressions import finite
from .parser import parse, spoken_numbers
from .result import answer, close

_NUMBER = r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?"
_QUANTITY = re.compile(rf"({_NUMBER}|\([^()]+\))\s*(.*)", re.S)
_UNIT = re.compile(r"[A-Za-z0-9µμΩ°_ /.*^()+-]{1,80}")
_ALIASES = {"°C": "degC", "°F": "degF", "°": "deg", "Ω": "ohm", "µ": "u", "μ": "u"}
_SUPER = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹⁻⁺", "0123456789-+")
_TEMPERATURE = {"C": "degC", "F": "degF", "K": "K", "°C": "degC", "°F": "degF", "degC": "degC", "degF": "degF",
                "celsius": "degC", "fahrenheit": "degF", "kelvin": "K", "degrees celsius": "degC",
                "degrees fahrenheit": "degF", "degree celsius": "degC", "degree fahrenheit": "degF"}


@lru_cache(maxsize=1)
def registry():
    return pint.UnitRegistry()


def unit(source):
    source = source.strip() or "dimensionless"
    source = re.sub(r"[⁰¹²³⁴⁵⁶⁷⁸⁹⁻⁺]+", lambda m: "^" + m[0].translate(_SUPER), source)
    source = _TEMPERATURE.get(source.casefold(), source)
    if not _UNIT.fullmatch(source):
        raise ValueError(f"Unsupported unit: {source}.")
    for alias, standard in _ALIASES.items():
        source = source.replace(alias, standard)
    if any(abs(int(exponent)) > 12 for exponent in re.findall(r"(?:\*\*|\^)\s*([+-]?\d+)", source)):
        raise ValueError("Unit exponents are limited to -12 through 12.")
    try:
        return registry().parse_units(source)
    except (pint.PintError, AttributeError, TypeError) as error:
        raise ValueError(f"Unknown or invalid unit: {source}.") from error


def _quantity_parts(source):
    source = spoken_numbers(source.strip().replace("−", "-"))
    source = re.sub(r"^(?:minus|negative)\s+", "-", source, flags=re.I)
    match = _QUANTITY.fullmatch(source)
    if match and (not match[2] or re.match(r"[A-Za-zµμΩ°]", match[2])):
        return match[1], match[2]
    if re.fullmatch(r"(?:\([^()]+\)|[+-]?[.\d]+)", source):
        return source, ""
    for separator in re.finditer(r"\s+(?=[A-Za-zµμΩ°])", source):
        magnitude, units = source[:separator.start()], source[separator.end():]
        try:
            finite(parse(magnitude), numeric=True)
        except (SyntaxError, ValueError):
            continue
        return magnitude, units
    raise ValueError(f"Use a number followed by its unit, such as 3.5 kg: {source}.")


def quantity(source, default=None):
    magnitude, units = _quantity_parts(source)
    magnitude = float(finite(parse(magnitude), numeric=True))
    if not math.isfinite(magnitude):
        raise ValueError("Use a finite quantity.")
    result = registry().Quantity(magnitude, unit(units or default or ""))
    if result.check("[temperature]") and "delta_" not in str(result.units) and result.to("K").magnitude < 0:
        raise ValueError("Absolute temperature cannot be below zero kelvin.")
    return result


def convert_to(value, target):
    try:
        return value.to(unit(target))
    except pint.DimensionalityError as error:
        raise ValueError(f"Incompatible units: {error.units1} and {error.units2}.") from error


def shown(value, name=None):
    magnitude = float(value.magnitude)
    if not math.isfinite(magnitude):
        raise ValueError("The unit calculation did not yield a finite magnitude.")
    suffix = name if name is not None else f"{value.units:~}"
    return f"{magnitude:.12g}" + (f" {suffix}" if suffix else "")


def _split_target(source):
    parts = re.split(r"\s+to\s+", source.strip(), flags=re.I)
    if len(parts) > 2 or not all(parts):
        raise ValueError("Specify at most one output unit after 'to'.")
    return parts[0], parts[1] if len(parts) == 2 else ""


def convert(source):
    text, target = _split_target(source)
    if not target:
        raise ValueError("Specify the output unit, for example 'convert 36 km/h to m/s'.")
    amount, original = _quantity_parts(text)
    source_unit = _TEMPERATURE.get(original, _TEMPERATURE.get(original.casefold()))
    output_unit = _TEMPERATURE.get(target, _TEMPERATURE.get(target.casefold()))
    if source_unit and output_unit:
        from services.computation.science import convert as exact_temperature

        exact = finite(parse(amount), numeric=True)
        reference = exact_temperature(f"{exact} {source_unit[-1]} to {output_unit[-1]}")
        value = registry().Quantity(float(exact), unit(source_unit))
        converted = convert_to(value, output_unit)
        magnitude = float(parse(reference.value.split()[0]))
    else:
        value = quantity(text)
        converted = convert_to(value, target)
        magnitude = converted.magnitude
    displayed = shown(registry().Quantity(magnitude, converted.units), target)
    return answer("units", displayed, f"Start with {shown(value)}.",
                  f"Convert it to {target}: {displayed}.",
                  check=(lambda: converted.dimensionality == value.dimensionality and
                         close(magnitude, converted.magnitude) and
                         close(converted.to(value.units).magnitude, value.magnitude),
                         "Dimensions match and the reverse conversion recovers the original value."))


def arithmetic(source):
    source = source.replace("−", "-").replace("×", "*").replace("÷", "/")
    text, target = _split_target(source)
    match = re.fullmatch(r"(.+?)\s+([+*/-])\s+(.+)", text)
    if not match:
        raise ValueError("Put spaces around one arithmetic operator, for example 'units 5 m + 20 cm to m'.")
    a, b = quantity(match[1]), quantity(match[3])
    symbol = match[2]
    operation = {"+": operator.add, "-": operator.sub, "*": operator.mul, "/": operator.truediv}[symbol]
    try:
        value = operation(a, b)
    except pint.PintError as error:
        raise ValueError(f"Incompatible units for {symbol}: {a.units} and {b.units}.") from error
    converted = convert_to(value, target) if target else value
    displayed = shown(converted, target or None)

    def verify():
        x, y, out = (v.to_base_units() for v in (a, b, converted))
        # Pint tracks offset temperatures on subtraction; base units preserve that difference.
        dimension = (x.dimensionality if symbol in "+-" else
                     x.dimensionality * y.dimensionality if symbol == "*" else x.dimensionality / y.dimensionality)
        return out.dimensionality == dimension and close(out.magnitude, operation(x.magnitude, y.magnitude))

    return answer("units", displayed, f"Compute {shown(a)} {symbol} {shown(b)}.", f"Express the result as {displayed}.",
                  check=(verify, "Independent magnitude arithmetic in base units and a dimensional check."))
