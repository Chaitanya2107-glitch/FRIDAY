"""The sole optional network boundary; disabled unless coordinates are opted in."""
import math


def request_forecast(latitude, longitude, *, timeout, **fields):
    import httpx

    with httpx.Client(timeout=timeout, trust_env=False, follow_redirects=False) as client:
        response = client.get('https://api.open-meteo.com/v1/forecast', params={
            'latitude': latitude, 'longitude': longitude, **fields})
        response.raise_for_status()
        if len(response.content) > 131072:
            raise ValueError('Weather response is too large.')
        return response.json()


def fetch(settings):
    if settings.get('briefings.weather', False) is not True:
        return ''
    latitude, longitude = settings.get('briefings.latitude'), settings.get('briefings.longitude')
    if (type(latitude) not in {int, float} or type(longitude) not in {int, float}
            or not math.isfinite(latitude) or not math.isfinite(longitude)
            or not -90 <= latitude <= 90 or not -180 <= longitude <= 180):
        return ''
    try:
        data = request_forecast(latitude, longitude, timeout=3, current='temperature_2m,weather_code', forecast_days=1)
        temperature = data['current']['temperature_2m']
        if type(temperature) not in {float, int} or not math.isfinite(temperature):
            return ''
        return f'Outside: {round(temperature)}°C.'
    except Exception:  # noqa: BLE001
        return ''  # Optional weather must fail silently, including malformed responses.
