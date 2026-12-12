"""Expected answers from worked examples and independently constructed families."""

from fractions import Fraction
import math

import pytest

from services.science.dispatch import solve


EXAMPLES = [
    ("calculate 0.1 + 0.2", "3/10"),
    ("calculate 2^3^2", "512"),
    ("calculate sin(90°)", "1"),
    ("calculate (1/3 + 1/6)^2", "1/4"),
    ("math simplify sin(x)^2 + cos(x)^2", "1"),
    ("math simplify (x^2-1)/(x-1)", "x + 1"),
    ("math expand (x+1)^3", "x**3 + 3*x**2 + 3*x + 1"),
    ("math partial fractions 1/(x*(x+1))", "-1/(x + 1) + 1/x"),
    ("math partial fractions (2*x+3)/(x*(x+1))", "-1/(x + 1) + 3/x"),
    ("math partial fractions 1/(x^2-1)", "-1/(2*(x + 1)) + 1/(2*(x - 1))"),
    ("solve 0=0 for x", "x: all real numbers"),
    ("solve x^2+1=0", "No real solutions."),
    ("solve (x^2-1)/(x-1)=2", "No real solutions."),
    ("solve x/x=1", "x in Union(Interval.open(-oo, 0), Interval.open(0, oo))"),
    ("solve x^(2/3)=1", "x in {1}"),
    ("solve 2^x=8", "x in {3}"),
    ("solve x^2+y^2=5; x=1 for x,y", "(x, y) in {(1, -2), (1, 2)}"),
    ("solve x+y=2; x+y=3 for x,y", "No real solutions."),
    ("solve 1/(x-2)>0", "x in Interval.open(2, oo)"),
    ("solve 1 <= 2x+1 < 7", "x in Interval.Ropen(0, 3)"),
    ("solve x^2>=4", "x in Union(Interval(-oo, -2), Interval(2, oo))"),
    ("differentiate x^3 + sin(x) wrt x", "3*x**2 + cos(x)"),
    ("differentiate x^4 wrt x order 2", "12*x**2"),
    ("differentiate x^8 wrt x order 8", "40320"),
    ("differentiate x*y^2 wrt y", "2*x*y"),
    ("differentiate exp(2x) wrt x", "2*exp(2*x)"),
    ("differentiate ln(x) wrt x", "1/x"),
    ("differentiate (x+1)*(x-1)", "2*x"),
    ("integrate x^2 from 0 to 3", "9"),
    ("integrate x^2 from 3 to 0", "-9"),
    ("integrate 1/sqrt(x) wrt x from 0 to 1", "2"),
    ("integrate x^2 wrt x", "x**3/3 + C"),
    ("integrate cos(x) wrt x", "sin(x) + C"),
    ("integrate exp(x) wrt x", "exp(x) + C"),
    ("integrate 1/x wrt x", "log(Abs(x)) + C"),
    ("integrate sin(x) wrt x from 0 to pi", "2"),
    ("integrate 1/x wrt x from 1 to 2", "log(2)"),
    ("limit sin(x)/x as x -> 0", "1"),
    ("limit (x^2-4)/(x-2) as x -> 2", "4"),
    ("limit 1/x as x -> oo", "0"),
    ("limit (1/x) as x -> 0 side right", "oo"),
    ("limit (1/x) as x -> 0 side left", "-oo"),
    ("series exp(x) wrt x at 0 order 4", "1 + x + x**2/2 + x**3/6 + O(x**4)"),
    ("series sin(x) as x -> 0 order 6", "x - x**3/6 + x**5/120 + O(x**6)"),
    ("series 1/(1-x) wrt x order 4", "1 + x + x**2 + x**3 + O(x**4)"),
    ("series x^2 at 1 order 3", "2*x + (x - 1)**2 - 1"),
    ("ode y' = 2y", "y(x) = C1*exp(2*x)"),
    ("ode y' = 2y; y(0)=1", "y(x) = exp(2*x)"),
    ("ode y' = x; y(0)=3", "y(x) = x**2/2 + 3"),
    ("ode y'' = -y; y(0)=0; y'(0)=1", "y(x) = sin(x)"),
    ("matrix determinant [[1,2],[3,4]]", "-2"),
    ("matrix inverse [[1,2],[3,4]]", "[[-2, 1], [3/2, -1/2]]"),
    ("matrix eigenvalues [[2,1],[0,2]]", "2 (multiplicity 2)"),
    ("matrix eigenvalues [[1,0],[0,3]]", "1 (multiplicity 1), 3 (multiplicity 1)"),
    ("matrix rank [[1,2],[2,4]]", "1"),
    ("matrix rank [[0,0],[0,0]]", "0"),
    ("matrix rank [[1,2,3],[0,1,0]]", "2"),
    ("matrix transpose [[1,2,3],[4,5,6]]", "[[1, 4], [2, 5], [3, 6]]"),
    ("matrix multiply [[1,2]]; [[3],[4]]", "[11]"),
    ("matrix solve [[2,1],[1,-1]]; [5,1]", "[2, 1]"),
    ("vector dot [1,2,3]; [4,5,6]", "32"),
    ("vector cross [1,2,3]; [4,5,6]", "[-3, 6, -3]"),
    ("vector add [1,2]; [3,4]", "[4, 6]"),
    ("vector norm [3,4]", "5"),
    ("vector normalize [3,4]", "[3/5, 4/5]"),
    ("vector projection [2,3]; [1,0]", "[2, 0]"),
    ("vector angle [1,0]; [0,1]", "pi/2"),
    ("convert 36 km/h to m/s", "10 m/s"),
    ("convert 1/2 m to cm", "50 cm"),
    ("convert 1 + 2 m to cm", "300 cm"),
    ("convert ((1+2)*3) m to cm", "900 cm"),
    ("convert 1 m² to cm²", "10000 cm²"),
    ("convert negative forty degrees Celsius to Fahrenheit", "-40 Fahrenheit"),
    ("convert 1 N to kg*m/s^2", "1 kg*m/s^2"),
    ("convert 180 deg to rad", "3.14159265359 rad"),
    ("convert 25 C to F", "77 F"),
    ("convert -40 °C to °F", "-40 °F"),
    ("convert 32 F to C", "0 C"),
    ("convert 1 L to m^3", "0.001 m^3"),
    ("convert 1 MiB to byte", "1048576 byte"),
    ("convert 3 ft to inch", "36 inch"),
    ("units 5 m + 20 cm to m", "5.2 m"),
    ("units 5 m - 20 cm to cm", "480 cm"),
    ("units 5 m * 20 cm to m^2", "1 m^2"),
    ("units 36 km / 1 h to m/s", "10 m/s"),
    ("units 30 °C - 20 °C to delta_degF", "18 delta_degF"),
    ("physics velocity initial_velocity=2 m/s; acceleration=3 m/s^2; time=4 s", "14 m/s"),
    ("physics position initial_velocity=2 m/s; acceleration=3 m/s^2; time=4 s", "32 m"),
    ("physics find displacement given velocity=5 m/s; initial_velocity=1 m/s; acceleration=2 m/s^2", "6 m"),
    ("physics projectile speed=20 angle=45 gravity=10", "40 m"),
    ("physics projectile speed=20 angle=90 gravity=10", "0 m"),
    ("physics force mass=10 acceleration=3", "30 N"),
    ("physics third_law action_force=3 N", "-3 N"),
    ("physics find mass given force=2000 mN; acceleration=4 m/s^2 to g", "500 g"),
    ("physics work force=10 N; displacement=4 m; angle=60 deg", "20 J"),
    ("physics work force=10 N; displacement=4 m; angle=90 degrees", "0 J"),
    ("physics kinetic mass=2 speed=3", "9 J"),
    ("physics potential mass=2 height=10 gravity=10", "200 J"),
    ("physics momentum mass=2 velocity=-3", "-6 kg*m/s"),
    ("physics impulse force=12 N; time=50 ms", "0.6 N*s"),
    ("physics circular speed=6 m/s; radius=3 m", "12 m/s^2"),
    ("physics angular_speed angular_speed=3 rad/s; radius=2 m", "6 m/s"),
    ("physics gravitation mass1=2 kg; mass2=3 kg; distance=2 m", "1.001145e-10 N"),
    ("physics spring stiffness=50 N/m; displacement=0.1 m", "-5 N"),
    ("physics harmonic mass=1 kg; stiffness=4 N/m", "3.14159265359 s"),
    ("physics wave frequency=50 wavelength=2", "100 m/s"),
    ("physics period frequency=50 Hz", "0.02 s"),
    ("physics lens object_distance=15 cm; image_distance=30 cm to cm", "10 cm"),
    ("physics find angle2 given index1=1; index2=2; angle1=90 deg to deg", "30 deg"),
    ("physics find angle2 given index1=2; index2=1; angle1=30 deg to deg", "90 deg"),
    ("physics gas moles=1 temperature=300 volume=0.025", "99773.5514178 Pa"),
    ("physics heating mass=2 kg; specific_heat=500 J/(kg*K); temperature_change=5 delta_degC", "5000 J"),
    ("physics first_law heat=5 kJ; work=3000 J to kJ", "2 kJ"),
    ("physics ohm current=2 resistance=5", "10 V"),
    ("physics power voltage=12 current=2", "24 W"),
    ("physics series_resistance resistance1=6 ohm; resistance2=3 ohm", "9 ohm"),
    ("physics find resistance given resistance1=6 ohm; resistance2=3 ohm using parallel_resistance", "2 ohm"),
    ("physics magnetic_force charge=2 C; speed=3 m/s; field=5 T; angle=90 deg", "30 N"),
    ("physics magnetic_wire current=1 A; distance=1 m; permeability=6.283185307179586 T*m/A", "1 T"),
    ("chemistry element iron", {"atomic_number": 26, "symbol": "Fe"}),
    ("chemistry periodic table 8", {"atomic_number": 8, "symbol": "O"}),
    ("chemistry element Na", {"atomic_number": 11, "symbol": "Na"}),
    ("chemistry element uranium", {"atomic_number": 92, "symbol": "U"}),
    ("chemistry element Og", {"atomic_number": 118, "symbol": "Og"}),
    ("chemistry molar mass H₂O", {"molar_mass_g_per_mol": 18.015}),
    ("chemistry molar mass NaCl", {"molar_mass_g_per_mol": 58.44}),
    ("chemistry molar mass CO2", {"molar_mass_g_per_mol": 44.009}),
    ("chemistry molar mass Ca(OH)2", {"molar_mass_g_per_mol": 74.092}),
    ("chemistry molar mass CuSO4·5H2O", {"molar_mass_g_per_mol": 249.677}),
    ("chemistry molar mass K4[Fe(CN)6]", {"molar_mass_g_per_mol": 368.345}),
    ("chemistry balance Fe + O2 -> Fe2O3", "4Fe + 3O2 -> 2Fe2O3"),
    ("chemistry balance H2 + O2 -> H2O", "2H2 + O2 -> 2H2O"),
    ("chemistry balance C2H6 + O2 -> CO2 + H2O", "2C2H6 + 7O2 -> 4CO2 + 6H2O"),
    ("chemistry balance Al + HCl -> AlCl3 + H2", "2Al + 6HCl -> 2AlCl3 + 3H2"),
    ("chemistry balance Ca(OH)2 + HCl -> CaCl2 + H2O", "Ca(OH)2 + 2HCl -> CaCl2 + 2H2O"),
    ("chemistry stoichiometry H2 + O2 -> H2O; 3 mol H2 to H2O in g", "54.045 g H2O"),
    ("chemistry stoichiometry H2 + O2 -> H2O; 32 g O2 to H2O in mol", "2.00012500781 mol H2O"),
    ("chemistry stoichiometry CH4 + O2 -> CO2 + H2O; 3 mol CH4 to O2", "6 mol O2"),
    ("chemistry limiting H2 + O2 -> H2O; H2=3 mol; O2=1 mol",
     {"limiting": ["O2"], "yields_mol": {"H2O": 2}, "remaining_mol": {"H2": 1, "O2": 0}}),
    ("chemistry limiting reagent H2 + O2 -> H2O; H2=4 mol; O2=2 mol", {"limiting": ["H2", "O2"], "yields_mol": {"H2O": 4}}),
    ("chemistry percent yield actual=8 g; theoretical=10 g", "80%"),
    ("chemistry percent yield actual=250 mg; theoretical=0.5 g", "50%"),
    ("chemistry molarity amount=0.5 mol; volume=250 mL", "2 mol/L"),
    ("chemistry molarity mass=58.44 g; solute=NaCl; volume=1 L", "1 mol/L"),
    ("chemistry molarity concentration=1.5 mol/L; volume=2 L to mmol", "3000 mmol"),
    ("chemistry dilution initial_concentration=2 mol/L; initial_volume=50 mL; final_volume=200 mL", "0.5 mol/L"),
    ("chemistry dilution initial_concentration=2 mol/L; final_concentration=0.5 mol/L; final_volume=200 mL to mL", "50 mL"),
    ("chemistry ideal gas moles=1 mol; temperature=300 K; volume=25 L", "99773.5514178 Pa"),
    ("chemistry ideal gas find volume given pressure=100 kPa; moles=1 mol; temperature=300 K to L", "24.9433878545 L"),
    ("chemistry ph acid=0.01 mol/L", {"ph": 2, "poh": 12}),
    ("chemistry poh base=0.001 mol/L", {"ph": 11, "poh": 3}),
    ("chemistry ph acid=0 mol/L", {"ph": 7, "poh": 7}),
    ("chemistry convert 1 mol to mmol", "1000 mmol"),
    ("chemistry equilibrium H2 + I2 ⇌ 2HI; K=4; H2=1 mol/L; I2=1 mol/L; HI=0 mol/L",
     {"concentrations_mol_per_l": {"H2": .5, "I2": .5, "HI": 1}}),
    ("chemistry equilibrium H2 + I2 -> HI; K=4; H2=0 mol/L; I2=0 mol/L; HI=2 mol/L",
     {"concentrations_mol_per_l": {"H2": .5, "I2": .5, "HI": 1}}),
    ("stats [2,4,4,4,5,5,7,9]", {"mean": 5, "median": 4.5, "variance": 4, "std": 2}),
    ("stats mean [1,2,3]", "mean = 2"),
    ("stats median [8,2,3,10]", "median = 5.5"),
    ("stats std [1,2,3] sample", "std = 1"),
    ("stats std [1,2,3] population", {"std": math.sqrt(2/3)}),
    ("stats variance [2,4,6] sample", "variance = 4"),
    ("stats regression [1,2,3]; [1,3,2]", {"slope": .5, "intercept": 1, "r_squared": .25}),
    ("stats regression [1,2,3]; [3,2,1]", {"slope": -1, "intercept": 4, "r_squared": 1}),
    ("stats confidence [1,2,3,4]; level=95%", {"lower": .445739743239, "upper": 4.55426025676, "confidence": .95}),
    ("stats confidence [2,3,4]; level=90%", {"lower": 1.31414553915, "upper": 4.68585446085, "confidence": .90}),
    ("stats t-test [2,3,4]; mu=0", {"statistic": 5.19615242271, "df": 2, "p_value": .035098718646}),
    ("stats t-test [2,3,4]; [0,1,2]", {"statistic": 2.44948974278, "df": 4, "p_value": .0704839969102}),
    ("stats normal below=0", {"probability": .5}),
    ("stats normal above=8", {"probability": 6.22096057427e-16}),
    ("stats normal mean=10; sd=2; above=12", {"probability": .158655253931}),
    ("stats normal between=-1,1", {"probability": .682689492137}),
    ("stats binomial n=10; p=0.5; exactly=5", {"probability": .24609375}),
    ("stats binomial n=4; p=.5; at_most=1", {"probability": .3125}),
    ("stats binomial n=4; p=.5; at_least=3", {"probability": .3125}),
    ("stats binomial n=4; p=.5; between=1,3", {"probability": .875}),
    ("stats binomial n=10; p=1; exactly=10", {"probability": 1}),
    ("stats binomial n=10; p=0; at_least=1", {"probability": 0}),
]

GOLDEN = EXAMPLES + [
    (f"calculate 1/{n} + 1/{n + 1}", str(Fraction(1, n) + Fraction(1, n + 1))) for n in range(2, 15)
] + [
    (f"solve 3x + {n} = {4*n}", f"x in {{{n}}}") for n in range(1, 16)
] + [
    (f"solve x+y={2*n+3}; x-y=-3 for x,y", f"(x, y) in {{({n}, {n+3})}}") for n in range(1, 11)
] + [
    (f"solve x^2 < {n*n}", f"x in Interval.open(-{n}, {n})") for n in range(2, 12)
] + [
    (f"math factor x^2-{n*n}", f"(x - {n})*(x + {n})") for n in range(2, 12)
] + [
    (f"integrate {n}x wrt x from 0 to 2", str(2*n)) for n in range(1, 11)
] + [
    (f"matrix determinant [[{n},1],[2,3]]", str(n*3-2)) for n in range(1, 11)
] + [
    (f"convert {n} km to m", f"{n*1000} m") for n in range(1, 11)
] + [
    (f"physics find force given mass={n} kg; acceleration=2 m/s^2", f"{2*n} N") for n in range(1, 11)
] + [
    (f"chemistry molarity amount={n} mol; volume=2 L", f"{n/2:g} mol/L") for n in range(1, 11)
] + [
    (f"stats mean [{n},{n+2},{n+4}]", f"mean = {n+2}") for n in range(1, 11)
]


def _matches_detail(actual, expected):
    if isinstance(expected, dict):
        for key, value in expected.items():
            _matches_detail(actual[key], value)
    elif isinstance(expected, (int, float)):
        assert actual == pytest.approx(expected, rel=1e-7, abs=1e-25)
    else:
        assert actual == expected


@pytest.mark.parametrize("query,expected", GOLDEN, ids=[f"golden-{n:03d}" for n in range(1, len(GOLDEN) + 1)])
def test_golden_answer(query, expected):
    result = solve(query)
    assert result.success and result.verification.status == "verified", (query, result.render())
    if isinstance(expected, dict):
        _matches_detail(result.details, expected)
    else:
        assert result.value == expected or result.value.startswith(expected + " (approximately "), (query, result.value)
    assert result.steps and result.latex and "Verified" in result.speech
