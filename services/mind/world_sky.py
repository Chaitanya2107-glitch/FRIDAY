"""Local sunrise, civil twilight and an approximate lunar phase."""
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, tzinfo
from math import acos, asin, cos, degrees, radians, sin, tan, tau

SECONDS_PER_DAY = 86400
UNIX_JULIAN_DAY = 2440587.5
PHASES = ('new', 'waxing_crescent', 'first_quarter', 'waxing_gibbous',
          'full', 'waning_gibbous', 'last_quarter', 'waning_crescent')


@dataclass(frozen=True)
class SunTimes:
    dawn: float | None
    sunrise: float | None
    sunset: float | None
    dusk: float | None
    polar_day: bool

    def phase(self, stamp: float, twilight_minutes: int) -> tuple[str, int | None]:
        rise, sunset = self.sunrise, self.sunset
        if rise is None or sunset is None:
            return ('day', None) if self.polar_day else ('night', 0)
        daylight = max(0, round(sunset - stamp)) if stamp >= rise else 0
        half = (rise + sunset) / 2
        if (self.dawn if self.dawn is not None else rise) <= stamp < min(half, rise + twilight_minutes * 60):
            return 'dawn', daylight
        if max(half, sunset - twilight_minutes * 60) <= stamp < (self.dusk if self.dusk is not None else sunset):
            return 'sunset', daylight
        return ('day' if rise <= stamp < sunset else 'night'), daylight


def _sun(stamp: float) -> tuple[float, float]:
    # NOAA / Meeus solar declination and equation of time, using Julian centuries since J2000.
    t = (UNIX_JULIAN_DAY + stamp / SECONDS_PER_DAY - 2451545.) / 36525
    longitude = radians((280.46646 + t * (36000.76983 + .0003032 * t)) % 360)
    anomaly = radians((357.52911 + t * (35999.05029 - .0001537 * t)) % 360)
    eccentricity = .016708634 - t * (.000042037 + .0000001267 * t)
    center = ((1.914602 - t * (.004817 + .000014 * t)) * sin(anomaly)
              + (.019993 - .000101 * t) * sin(2 * anomaly) + .000289 * sin(3 * anomaly))
    omega = radians(125.04 - 1934.136 * t)
    apparent = longitude + radians(center - .00569 - .00478 * sin(omega))
    obliquity = radians(23.439291 - t * (.0130042 + t * (.00000016 - .0000005 * t)) + .00256 * cos(omega))
    y = tan(obliquity / 2) ** 2
    equation = (y * sin(2 * longitude) - 2 * eccentricity * sin(anomaly)
                + 4 * eccentricity * y * sin(anomaly) * cos(2 * longitude)
                - y * y * sin(4 * longitude) / 2 - 1.25 * eccentricity ** 2 * sin(2 * anomaly))
    return asin(sin(obliquity) * sin(apparent)), 4 * degrees(equation)


def solar_times(day: date, zone: tzinfo, latitude: float, longitude: float) -> SunTimes:
    midnight = datetime.combine(day, time(), UTC).timestamp()
    transit = 720 - 4 * longitude
    _, equation = _sun(midnight + transit * 60)
    solar_date = datetime.fromtimestamp(midnight + (transit - equation) * 60, zone).date()
    midnight += (day - solar_date).days * SECONDS_PER_DAY
    declination, equation = _sun(midnight + (transit - equation) * 60)
    latitude = radians(latitude)

    def crossing(altitude: float, direction: int) -> float | None:
        guess = midnight + (transit - equation) * 60
        for _ in range(2):
            decl, offset = _sun(guess)
            distance = (sin(radians(altitude)) - sin(latitude) * sin(decl)) / (cos(latitude) * cos(decl))
            if not -1 <= distance <= 1:
                return None
            guess = midnight + (transit - offset + direction * 4 * degrees(acos(distance))) * 60
        return guess

    return SunTimes(crossing(-6, -1), crossing(-.833, -1), crossing(-.833, 1), crossing(-6, 1),
                    abs(latitude - declination) < radians(90.833))


def moon_phase(stamp: float) -> tuple[str, float]:
    # Mean synodic month from the 2000 January new moon is enough for an eight-phase display.
    cycles = (UNIX_JULIAN_DAY + stamp / SECONDS_PER_DAY - 2451550.2597) / 29.530588853
    fraction = cycles % 1
    return PHASES[int(fraction * len(PHASES) + .5) % len(PHASES)], (1 - cos(tau * fraction)) / 2
