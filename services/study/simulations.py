"""Closed-form playback using metrics verified by the M1 formula catalog."""

from dataclasses import dataclass
import math
import re

from services.science import compute

PATTERN = r'(?:(?:simulate|show) (?:a |an |the )?)?(?:projectile\b.*|pendulum\b.*|rc circuit\b.*|(?:simple |circular )?orbit\b.*)'


@dataclass(frozen=True)
class Simulation:
    kind: str
    title: str
    duration: float
    inputs: tuple
    metrics: dict

    def point(self, seconds):
        seconds = max(0., min(seconds, self.duration))
        if self.kind == 'projectile':
            span, height = self.metrics['Range'][0], self.metrics['Peak'][0]
            fraction = seconds / self.duration
            return span * fraction, 4 * height * fraction * (1 - fraction)
        if self.kind == 'pendulum':
            length, amplitude = self.inputs
            angle = amplitude * math.cos(math.tau * seconds / self.duration)
            return length * math.sin(angle), -length * math.cos(angle)
        if self.kind == 'rc':
            final, tau = self.metrics['Final charge'][0], self.metrics['Time constant'][0]
            return seconds, final * -math.expm1(-seconds / tau)
        radius, = self.inputs
        angle = math.tau * seconds / self.duration
        return radius * math.cos(angle), radius * math.sin(angle)

    def description(self):
        return '\n'.join(f'{name}: {quantity:.5g} {unit}' for name, (quantity, unit) in self.metrics.items())


def _positive(label, value, low, high):
    if not low <= value <= high or not math.isfinite(value):
        raise ValueError(f'{label} is outside this simulation’s range ({low:g} to {high:g} in SI units).')
    return value


def setup(text, *, solver=compute):
    from .grading import measurement

    text = re.sub(r'^(?:simulate|show) (?:a |an |the )?', '', text.strip(), flags=re.I)
    if len(text) > 256:
        raise ValueError('Use short units and numeric values for the simulation.')

    def solve(formula, given):
        result = solver(f'physics {formula} {given}')
        if not result.success or not result.verification or result.verification.status != 'verified':
            raise ValueError('M1 could not verify the simulation values. Check the inputs and try again.')
        return result.details['magnitude'], result.details['unit']

    if text.casefold().startswith('projectile'):
        match = re.fullmatch(r'projectile(?: at (.+?) (?:and|at) (.+))?', text, re.I)
        if not match:
            raise ValueError('Say “projectile at 20 m/s and 45 degrees”.')
        speed = _positive('Launch speed', measurement(match[1] or '20 m/s', 'm/s'), .1, 500)
        angle = _positive('Launch angle', measurement(match[2] or '45 degrees', 'deg'), .1, 90)
        given = f'speed={speed:.12g} m/s; angle={angle:.12g} deg'
        metrics = {'Range': solve('projectile', given), 'Peak': solve('projectile_height', given),
                   'Time of flight': solve('projectile_time', given)}
        return Simulation('projectile', 'Projectile trajectory', metrics['Time of flight'][0], (), metrics)

    if match := re.fullmatch(r'pendulum(?: at (.+?) and (.+))?', text, re.I):
        length = _positive('Length', measurement(match[1] or '1 m', 'm'), .02, 50)
        angle = _positive('Small angle', measurement(match[2] or '10 degrees', 'deg'), .1, 15)
        period = solve('pendulum', f'length={length:.12g} m')
        return Simulation('pendulum', 'Small-angle pendulum', period[0], (length, math.radians(angle)), {'Period': period})

    if match := re.fullmatch(r'rc circuit(?: with (.+?)(?:,| and)\s*(.+?)(?:,| and)\s*(.+))?', text, re.I):
        resistance = _positive('Resistance', measurement(match[1] or '1 kohm', 'ohm'), 1, 1e7)
        capacitance = _positive('Capacitance', measurement(match[2] or '100 uF', 'F'), 1e-9, 1.)
        voltage = _positive('Voltage', measurement(match[3] or '5 V', 'V'), .01, 100.)
        tau = solve('rc_time_constant', f'resistance={resistance:.12g} ohm; capacitance={capacitance:.12g} F')
        charge = solve('capacitor_charge', f'voltage={voltage:.12g} V; capacitance={capacitance:.12g} F')
        return Simulation('rc', 'RC circuit charge', 5 * tau[0], (), {'Time constant': tau, 'Final charge': charge})

    if match := re.fullmatch(r'(?:(?:simple|circular) )?orbit(?: at (.+))?', text, re.I):
        radius = _positive('Orbital radius', measurement(match[1] or '7000 km', 'm'), 6.371e6, 1e9)
        period = solve('orbit_period', f'radius={radius:.12g} m')
        return Simulation('orbit', 'Circular Earth orbit', period[0], (radius,), {'Orbital period': period})
    raise ValueError('Try “pendulum”, “RC circuit” or “simple orbit at 7000 km”.')
