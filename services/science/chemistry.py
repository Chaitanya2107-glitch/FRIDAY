"""Offline periodic-table queries and idealized chemistry calculations."""

from collections import Counter
import math
import re

from services.computation.chemistry import WEIGHTS, compute as legacy, formula

from .parser import parse
from .physics import assignments
from .result import answer, close
from .units import _split_target, convert as convert_units, convert_to, quantity, registry, shown, unit


def element(text):
    import periodictable as table

    key = text.strip()
    try:
        if key.isdecimal():
            item = table.elements[int(key)]
        elif re.fullmatch(r"[A-Za-z]{1,2}", key):
            item = table.elements.symbol(key.capitalize())
        else:
            item = table.elements.name({"aluminium": "aluminum", "caesium": "cesium"}.get(key.lower(), key.lower()))
    except (ValueError, KeyError, IndexError, AttributeError):
        raise ValueError(f"No element matches {key}.") from None
    if not 1 <= item.number <= 118:
        raise ValueError("Use an element of the periodic table, atomic number 1 through 118.")
    text = f"{item.name.capitalize()} ({item.symbol}), atomic number {item.number}, listed atomic mass {item.mass:.10g} u"
    return answer("chemistry", text, "Read the element symbol, name, atomic number and listed mass from the local table.",
                  assumptions=("For an element without a standard atomic weight the table lists a representative isotope mass.",),
                  details={"symbol": item.symbol, "name": item.name, "atomic_number": item.number, "mass_u": item.mass},
                  check=(lambda: table.elements.symbol(item.symbol) is table.elements[item.number]
                         and table.elements.name(item.name) is item and
                         (item.symbol not in WEIGHTS or close(item.mass, float(WEIGHTS[item.symbol]), rel=.001)),
                         "Cross-check the lookup keys and compare with the local CIAAW value where available."))


def _mass(source):
    import periodictable as table

    counts = formula(source)
    weights = {key: float(WEIGHTS[key]) if key in WEIGHTS else table.elements.symbol(key).mass for key in counts}
    mass = math.fsum(counts[key] * weight for key, weight in weights.items())
    return mass, counts, weights


def molar_mass(source):
    import periodictable as table

    mass, counts, weights = _mass(source)
    terms = " + ".join(f"{count} × {weights[key]:.10g} ({key})" for key, count in counts.items())

    def verify():
        standardized = re.sub(r"\((?:s|l|g|aq)\)$", "", source).translate(
            str.maketrans("₀₁₂₃₄₅₆₇₈₉", "0123456789")).replace("·", "+").replace("[", "(").replace("]", ")")
        independent = table.formula(standardized)
        if {atom.symbol: amount for atom, amount in independent.atoms.items()} != counts:
            return False
        return close(mass, independent.mass, rel=.001)

    return answer("chemistry", mass, f"Count the atoms in {source}: {dict(counts)}.",
                  f"Sum their mass contributions in g/mol: {terms}.",
                  display=f"M({source}) approximately {mass:.8g} g/mol",
                  assumptions=("Approximate conventional atomic weights or representative isotope masses.",),
                  details={"atoms": dict(counts), "molar_mass_g_per_mol": mass},
                  check=(verify, "Independent Periodictable atom counts and approximate mass."))


def _reaction(source):
    reaction = source.replace("⇌", "->").replace("↔", "->").replace("<=>", "->").replace("→", "->")
    sides = reaction.split("->")
    if len(sides) != 2:
        raise ValueError("Use one reaction arrow between the reactants and the products.")
    stated = []
    species = []
    for side in sides:
        names = []
        for term in side.split("+"):
            match = re.fullmatch(r"\s*(?:([1-9][0-9]{0,5})\s*)?([A-Z].*?)\s*", term)
            if not match:
                raise ValueError("Use neutral chemical species, such as H2O.")
            stated.append(int(match[1]) if match[1] else None)
            names.append(match[2])
        species.append(names)
    balanced = legacy("balance " + " -> ".join(" + ".join(side) for side in species))
    terms, coefficients = balanced.details["species"], balanced.details["coefficients"]
    if any(stated):
        supplied = [coefficient or 1 for coefficient in stated]
        if any(a * coefficients[0] != b * supplied[0] for a, b in zip(supplied, coefficients)):
            raise ValueError("The supplied coefficients do not balance this reaction. Give the balanced equation or omit all coefficients.")
    split = len(species[0])
    if len(set(terms)) != len(terms):
        raise ValueError("List each species only once across the reaction.")
    return balanced, dict(zip(terms, coefficients)), terms[:split], terms[split:]


def _tally(coefficients, species):
    atoms = Counter()
    for name in species:
        atoms.update({key: value * coefficients[name] for key, value in formula(name).items()})
    return atoms


def balance(source):
    balanced, coefficients, reactants, products = _reaction(source)
    return answer("chemistry", balanced.value,
                  "Build the element-by-species conservation matrix. Take its nullspace and scale to the smallest positive integers.",
                  *balanced.steps, assumptions=balanced.assumptions, details=balanced.details,
                  check=(lambda: _tally(coefficients, reactants) == _tally(coefficients, products)
                         and math.gcd(*coefficients.values()) == 1,
                         "Independent atom counts agree and the coefficients are coprime."))


def _moles(text, species):
    value = quantity(text)
    if value.check("[mass]"):
        mass, _, _ = _mass(species)
        value = convert_to(value, "g") / registry().Quantity(mass, "g/mol")
    moles = convert_to(value, "mol").magnitude
    if moles < 0:
        raise ValueError(f"The amount of {species} must be nonnegative.")
    return moles


def _output_moles(value, species, target):
    amount = registry().Quantity(value, "mol")
    if registry().Quantity(1, unit(target)).check("[mass]"):
        amount *= registry().Quantity(_mass(species)[0], "g/mol")
    return convert_to(amount, target)


def stoichiometry(source):
    reaction, data = _sections(source)
    balanced, ratios, reactants, products = _reaction(reaction)
    if len(data) != 1 or not (match := re.fullmatch(r"(.+?)\s+(\S+)\s+to\s+(\S+)(?:\s+in\s+(.+))?", data[0])):
        raise ValueError("Use 'chemistry stoichiometry H2 + O2 -> H2O; 3 mol H2 to H2O in g'.")
    text, given, wanted, target = match.groups()
    if given not in ratios or wanted not in ratios:
        raise ValueError("Both the given and requested species must occur in the reaction.")
    moles = _moles(text, given)
    amount = moles * ratios[wanted] / ratios[given]
    result = _output_moles(amount, wanted, target or "mol")
    text = f"{shown(result, target)} {wanted}"
    return answer("chemistry", text, f"Balance the equation: {balanced.value}.",
                  f"Multiply {moles:.12g} mol {given} by {ratios[wanted]}/{ratios[given]} to obtain {amount:.12g} mol {wanted}.",
                  check=(lambda: _tally(ratios, reactants) == _tally(ratios, products)
                         and close(_moles(shown(result), wanted) * ratios[given], moles * ratios[wanted]),
                         "Atom conservation and the reverse mole ratio recover the input to display precision."))


def _sections(source):
    reaction, *data = (part.strip() for part in source.split(";"))
    if not data or not all(data):
        raise ValueError("Separate the reaction and data with semicolons.")
    return reaction, data


def _entries(items):
    result = {}
    for item in items:
        key, separator, value = item.partition("=")
        key, value = key.strip(), value.strip()
        if not separator or not key or not value or key in result:
            raise ValueError("Supply each species or option once as name=value.")
        result[key] = value
    return result


def limiting(source):
    reaction, data = _sections(source)
    balanced, ratios, reactants, products = _reaction(reaction)
    known = _entries(data)
    if set(known) != set(reactants):
        raise ValueError("Supply a mole or mass amount for every reactant only.")
    initial = {name: _moles(known[name], name) for name in reactants}
    extents = {name: amount / ratios[name] for name, amount in initial.items()}
    extent = min(extents.values())
    limited = [name for name, value in extents.items() if math.isclose(value, extent, rel_tol=1e-10)]
    remaining = {name: max(0, amount - extent * ratios[name]) for name, amount in initial.items()}
    yields = {name: extent * ratios[name] for name in products}
    displayed = f"Limiting reagent: {', '.join(limited)}. " + \
                "Theoretical yield: " + ", ".join(f"{value:.12g} mol {name}" for name, value in yields.items())

    def verify():
        before = _weighted_atoms(initial)
        after = _weighted_atoms({**remaining, **yields})
        return (all(close(before[key], after[key]) for key in before)
                and all(close(remaining[name], 0) for name in limited))

    return answer("chemistry", displayed, f"Balance: {balanced.value}.",
                  "Divide each reactant amount by its coefficient: " +
                  ", ".join(f"{name} = {value:.12g}" for name, value in extents.items()) + ".",
                  f"Use the minimum extent, {extent:.12g} mol. Multiply by each product coefficient.",
                  "Reactants remaining: " + ", ".join(f"{v:.12g} mol {k}" for k, v in remaining.items()) + ".",
                  details={"limiting": limited, "yields_mol": yields, "remaining_mol": remaining},
                  check=(verify, "Total atoms before and after agree and each limiting reactant is depleted."))


def _weighted_atoms(amounts):
    atoms = Counter()
    for name, amount in amounts.items():
        for element, count in formula(name).items():
            atoms[element] += count * amount
    return atoms


def percent_yield(source):
    known = assignments(source)
    if set(known) != {"actual", "theoretical"}:
        raise ValueError("Use 'chemistry percent yield actual=8 g; theoretical=10 g'.")
    actual, theoretical = (quantity(known[name]) for name in ("actual", "theoretical"))
    actual = convert_to(actual, str(theoretical.units))
    if actual.magnitude < 0 or theoretical.magnitude <= 0:
        raise ValueError("Actual yield must be nonnegative and theoretical yield must be positive.")
    percent = 100 * actual.magnitude / theoretical.magnitude
    return answer("chemistry", percent, f"Use compatible units: actual {shown(actual)}, theoretical {shown(theoretical)}.",
                  "Divide the actual yield by the theoretical yield and multiply by 100.",
                  display=f"{percent:.12g}%", check=(lambda: close(percent * theoretical.to_base_units().magnitude,
                  100 * actual.to_base_units().magnitude), "Cross-multiplication recovers the measured yield in base units."))


def concentration(source, *, dilution=False):
    units = ({"initial_concentration": "mol/L", "initial_volume": "L", "final_concentration": "mol/L", "final_volume": "L"}
             if dilution else {"concentration": "mol/L", "volume": "L", "amount": "mol"})
    text, target = _split_target(source)
    known = assignments(text)
    if not dilution and {"mass", "solute"} <= known.keys() and "amount" not in known:
        known["amount"] = f"{_moles(known.pop('mass'), known.pop('solute'))} mol"
    missing = units.keys() - known.keys()
    if len(missing) != 1 or known.keys() - units.keys():
        raise ValueError("Give all quantities except one: " + ", ".join(units) + ".")
    unknown = missing.pop()
    values = {name: convert_to(quantity(value, units[name]), units[name]).magnitude for name, value in known.items()}
    if any(v < 0 or name.endswith("volume") and v == 0 for name, v in values.items()):
        raise ValueError("Volumes must be positive and amounts or concentrations must be nonnegative.")
    left, right = (("initial_concentration", "initial_volume"), ("final_concentration", "final_volume")) if dilution else (
        ("concentration", "volume"), ("amount",))
    same, other = (left, right) if unknown in left else (right, left)
    divisor = math.prod(values[name] for name in same if name != unknown)
    if divisor == 0:
        raise ValueError("The known quantities do not determine a unique value.")
    value = math.prod(values[name] for name in other) / divisor
    values[unknown] = value
    if unknown.endswith("volume") and value <= 0:
        raise ValueError("The given values imply a nonpositive volume.")
    result = registry().Quantity(value, units[unknown])
    converted = convert_to(result, target) if target else result
    displayed = shown(converted, target or units[unknown])

    def verify():
        amounts = {name: registry().Quantity(v, units[name]) for name, v in values.items()}
        amounts[unknown] = converted
        a = math.prod(amounts[k] for k in left).to_base_units()
        b = math.prod(amounts[k] for k in right).to_base_units()
        return a.units == b.units and close(a.magnitude, b.magnitude)

    rule = "Conserve solute: initial concentration × initial volume = final concentration × final volume." if dilution else (
        "Concentration × volume = amount of solute.")
    return answer("chemistry", displayed, rule, f"Rearrange for {unknown} and convert the result.",
                  check=(verify, "Substitution with units recovers the same amount of solute on both sides."))


def acidity(source, *, poh=False):
    known = assignments(source)
    if set(known) not in ({"acid"}, {"base"}):
        raise ValueError("Give one strong acid or base concentration, such as 'chemistry ph acid=0.01 mol/L'.")
    kind, text = next(iter(known.items()))
    concentration = convert_to(quantity(text, "mol/L"), "mol/L").magnitude
    if concentration < 0:
        raise ValueError("Concentration cannot be negative.")
    kw = 1e-14
    abundant = (concentration + math.hypot(concentration, 2 * math.sqrt(kw))) / 2
    hydrogen, hydroxide = (abundant, kw / abundant) if kind == "acid" else (kw / abundant, abundant)
    ph, phoh = -math.log10(hydrogen), -math.log10(hydroxide)
    text = f"pOH = {phoh:.10g}, pH = {ph:.10g}" if poh else f"pH = {ph:.10g}, pOH = {phoh:.10g}"
    return answer("chemistry", text, f"Use {concentration:.12g} mol/L of strong {kind} equivalents and Kw = 1e-14.",
                  f"Enforce water autoionization and charge balance: [H+] = {hydrogen:.12g} M, [OH-] = {hydroxide:.12g} M.",
                  "Take minus the base-10 logarithm of each concentration.",
                  assumptions=("Ideal aqueous solution at 25 °C. Give acid or base equivalents after full dissociation.",),
                  details={"ph": ph, "poh": phoh, "hydrogen_mol_per_l": hydrogen, "hydroxide_mol_per_l": hydroxide},
                  check=(lambda: close(10**(-ph) * 10**(-phoh), kw, absolute=0) and close(
                      10**(-ph) - 10**(-phoh), concentration if kind == "acid" else -concentration, absolute=1e-18),
                         "Convert both logarithms back and check water equilibrium and charge balance."))


def equilibrium(source):
    from scipy.optimize import brentq
    from services.computation.expressions import finite

    reaction, data = _sections(source)
    balanced, ratios, reactants, products = _reaction(reaction)
    known = _entries(data)
    if "K" not in known or set(known) - {"K"} != set(ratios):
        raise ValueError("Give a positive K and each species' initial concentration, including zeros.")
    k = float(finite(parse(known.pop("K")), numeric=True))
    initial = {key: convert_to(quantity(value, "mol/L"), "mol/L").magnitude for key, value in known.items()}
    if k <= 0 or min(initial.values()) < 0:
        raise ValueError("K must be positive and initial concentrations nonnegative.")
    if sum(ratios.values()) > 24:
        raise ValueError("Use a simple equilibrium with at most 24 total stoichiometric coefficients.")
    signed = {name: -ratio if name in reactants else ratio for name, ratio in ratios.items()}
    low = max(-initial[name] / ratios[name] for name in products)
    high = min(initial[name] / ratios[name] for name in reactants)
    if low >= high:
        raise ValueError("The initial amounts provide no feasible interval with positive concentrations.")

    def residual(fraction):
        if fraction <= 0 or fraction >= 1:
            return -math.inf if fraction <= 0 else math.inf
        extent = low + (high - low) * fraction
        return math.fsum(signed[name] * math.log(initial[name] + extent * signed[name]) for name in ratios) - math.log(k)

    extent = low + (high - low) * brentq(residual, 0, 1, xtol=1e-15)
    final = {name: initial[name] + extent * signed[name] for name in ratios}
    if min(final.values()) <= 0:
        raise ValueError("The equilibrium is too close to the numerical boundary to report positive concentrations.")
    table = "ICE table (mol/L)\nSpecies | Initial | Change | Equilibrium\n" + "\n".join(
        f"{name} | {initial[name]:.9g} | {extent * signed[name]:+.9g} | {value:.9g}" for name, value in final.items())
    displayed = ", ".join(f"[{name}] = {value:.10g} mol/L" for name, value in final.items())

    def verify():
        quotient = math.prod(final[p]**ratios[p] for p in products) / math.prod(final[r]**ratios[r] for r in reactants)
        changes = [(final[name] - initial[name]) / signed[name] for name in ratios]
        return close(quotient, k, rel=1e-8, absolute=0) and all(close(change, extent) for change in changes)

    return answer("chemistry", displayed, f"Balance the reaction: {balanced.value}.", table,
                  "Solve the equilibrium quotient for the feasible reaction extent.",
                  assumptions=("One homogeneous ideal equilibrium with all listed species in the quotient. Activities are concentration divided by 1 mol/L.",),
                  details={"concentrations_mol_per_l": final}, check=(verify, "Recompute the equilibrium quotient and check stoichiometric changes."))


def solve(source):
    from .physics import solve as physics

    operations = {"molar mass": molar_mass, "element": element, "periodic table": element, "balance": balance,
                  "stoichiometry": stoichiometry, "limiting reagent": limiting, "limiting": limiting,
                  "percent yield": percent_yield, "molarity": concentration,
                  "dilution": lambda text: concentration(text, dilution=True), "convert": convert_units,
                  "ph": acidity, "poh": lambda text: acidity(text, poh=True), "equilibrium": equilibrium}
    if source.casefold().startswith("ideal gas "):
        data, target = _split_target(source[10:])
        return physics((data + " using gas" if data.casefold().startswith("find ") else "gas " + data) +
                       (f" to {target}" if target else ""))
    for prefix, operation in operations.items():
        if source.casefold().startswith(prefix + " "):
            return operation(source[len(prefix) + 1:].strip())
    raise ValueError("No chemistry solver for this command. Options: " + ", ".join(operations) + ", ideal gas.")
