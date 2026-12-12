"""Client to talk to Open Weather Map API."""  # pylint: disable=invalid-name

import datetime
import json
import logging
import math

import requests

from ..const import (
    FORECAST_DAY_END,
    FORECAST_DAY_START,
    MAPPING_CURRENT_PRECIPITATION,
    MAPPING_DEWPOINT,
    MAPPING_HUMIDITY,
    MAPPING_MAX_TEMP,
    MAPPING_MIN_TEMP,
    MAPPING_PRECIPITATION,
    MAPPING_PRESSURE,
    MAPPING_TEMPERATURE,
    MAPPING_WINDSPEED,
    OBSERVATION_TIME,
)
from ..pressure import relative_to_absolute_pressure
from . import fetch_gate

_LOGGER = logging.getLogger(__name__)

# Shared session so repeated calls reuse the TCP connection and don't re-resolve
# the API hostname on every request.
_SESSION = requests.Session()

# OWM free-tier endpoints (2.5 — no paid subscription required)
OWM_CURRENT_URL = "https://api.openweathermap.org/data/2.5/weather?units=metric&lat={}&lon={}&appid={}"
OWM_FORECAST_URL = "https://api.openweathermap.org/data/2.5/forecast?units=metric&lat={}&lon={}&appid={}"

# OWM reports wind at 10 m; ET calculations need 2 m height
_WIND_HEIGHT_CORRECTION = 4.87 / math.log((67.8 * 10) - 5.42)


def _compute_dew_point(temp_c: float, humidity: float) -> float:
    """Magnus formula: dew point (°C) from temperature (°C) and relative humidity (%)."""
    a, b = 17.625, 243.04
    gamma = math.log(max(humidity, 0.01) / 100.0) + (a * temp_c) / (b + temp_c)
    return (b * gamma) / (a - gamma)


class OWMClient:  # pylint: disable=invalid-name
    """Open Weather Map Client using free-tier 2.5 endpoints."""

    def __init__(
        self,
        api_key,
        api_version=None,  # ignored — kept for backwards-compatibility
        latitude=None,
        longitude=None,
        elevation=0,
        cache_seconds=0,
        override_cache=False,
    ) -> None:
        """Init."""
        self.api_key = api_key.strip().replace(" ", "")
        self.api_version = "2.5"
        self.longitude = longitude
        self.latitude = latitude
        self.elevation = elevation
        self.cache_seconds = cache_seconds
        self.override_cache = override_cache
        self._cached_data = None
        self._cached_data_at = None
        self._cached_forecast_data = None
        self._cached_forecast_at = None
        # The raw forecast document, kept alongside the parsed daily roll-up so
        # the three-hourly entries stay reachable. get_forecast_data folds them
        # into calendar days, which loses the intra-day shape the composed window
        # needs, and re-requesting for it would be a second call on a metered key.
        self._cached_forecast_doc = None
        self._data_gate = fetch_gate.FetchGate(self, "_cached_data_at")
        self._forecast_gate = fetch_gate.FetchGate(self, "_cached_forecast_at")

    def validate_key(self):
        """Test the API key using /data/2.5/weather (works on all OWM plans).

        Raises OSError on 401 (invalid key).
        """
        url = OWM_CURRENT_URL.format(self.latitude, self.longitude, self.api_key)
        req = _SESSION.get(url, timeout=30)
        if req.status_code == 401:
            raise OSError("OWM API key is invalid (HTTP 401)")
        if req.status_code not in (200, 403):
            raise OSError(f"OWM validation failed with HTTP {req.status_code}")

    def get_data(self):
        """Fetch and return current weather data from /data/2.5/weather."""
        return self._data_gate.run(self._fetch_data)

    def _fetch_data(self):
        """Body of ``get_data``, run inside ``_data_gate``."""
        if not fetch_gate.is_fresh(
            self._cached_data_at, self.cache_seconds, self.override_cache
        ):
            url = OWM_CURRENT_URL.format(self.latitude, self.longitude, self.api_key)
            try:
                req = _SESSION.get(url, timeout=60)
                # A bad status leaves as an OSError that does not carry the
                # response, so hand it to the gate for its ``Retry-After``.
                self._data_gate.note_response(req)
                doc = json.loads(req.text)
                _LOGGER.debug(
                    "OWMClient get_data called API %s and received %s",
                    url.replace(self.api_key, "***") if self.api_key else url,
                    doc,
                )

                if doc.get("cod") not in (200, "200"):
                    self.raiseHTTPError()

                main = doc.get("main", {})
                wind = doc.get("wind", {})
                rain = doc.get("rain", {})
                snow = doc.get("snow", {})

                temp = main["temp"]
                humidity = main["humidity"]
                pressure = relative_to_absolute_pressure(
                    main["pressure"], self.elevation
                )
                wind_speed = wind.get("speed", 0.0) * _WIND_HEIGHT_CORRECTION
                dew_point = _compute_dew_point(temp, humidity)
                current_precip = rain.get("1h", 0.0) + snow.get("1h", 0.0)

                _LOGGER.debug(
                    "OWMCLIENT actual precipitation (rain.1h + snow.1h): %s",
                    current_precip,
                )

                observation_dt = doc.get("dt")
                parsed_data = {
                    MAPPING_TEMPERATURE: temp,
                    MAPPING_HUMIDITY: humidity,
                    MAPPING_PRESSURE: pressure,
                    MAPPING_WINDSPEED: wind_speed,
                    MAPPING_DEWPOINT: dew_point,
                    MAPPING_CURRENT_PRECIPITATION: current_precip,
                    MAPPING_PRECIPITATION: current_precip,
                    OBSERVATION_TIME: (
                        datetime.datetime.fromtimestamp(observation_dt, tz=datetime.UTC)
                        if observation_dt
                        else None
                    ),
                }
                self._cached_data = parsed_data
                self._cached_data_at = datetime.datetime.now()
                return parsed_data
            except Exception as ex:
                _LOGGER.warning(ex)
                raise
        else:
            _LOGGER.debug("Returning cached OWM data")
            return self._cached_data

    def get_hourly_temperature_forecast(self):
        """``[(aware UTC datetime, temperature C)]`` from the three-hourly product.

        Three-hourly rather than hourly, which is what the free forecast endpoint
        supplies; the composed window reads extremes off the samples themselves
        rather than off an hourly grid, so a coarser series still places them.

        Reads an already-fetched document only; see
        ``OpenMeteoClient.get_hourly_temperature_forecast`` for why.
        """
        doc = self._cached_forecast_doc
        if not doc:
            return None
        # The list is UTC epochs regardless of the city's own zone, so no shift
        # is applied here; the caller localises.
        out = []
        for entry in doc.get("list") or []:
            temp = (entry.get("main") or {}).get("temp")
            stamp = entry.get("dt")
            if temp is None or stamp is None:
                continue
            try:
                out.append(
                    (
                        datetime.datetime.fromtimestamp(stamp, datetime.UTC),
                        float(temp),
                    )
                )
            except (TypeError, ValueError, OSError):
                continue
        return out or None

    def get_hourly_precipitation_forecast(self, covering_until=None):
        """``[(aware UTC datetime, mm/h)]`` from the three-hourly product.

        The free forecast reports ``rain.3h`` (and ``snow.3h``) as the
        accumulation over the three hours ENDING at the entry's stamp, so it is
        divided back to a rate. Handing back a rate rather than an accumulation
        is what lets this integrate to the same water as an hourly product; an
        entry with neither key saw no precipitation and reports zero, because a
        dry sample is coverage of the span rather than a hole in it.

        ``covering_until`` is accepted for one signature across the clients and
        ignored here: this client holds a single forecast document, so there is
        no other one it could serve instead.

        Reads only the already-fetched document and never issues a request of its
        own, for the same reason the temperature accessor does not.
        """
        doc = self._cached_forecast_doc
        if not doc:
            return None
        out = []
        for entry in doc.get("list") or []:
            stamp = entry.get("dt")
            if stamp is None:
                continue
            total = 0.0
            for key in ("rain", "snow"):
                amount = (entry.get(key) or {}).get("3h")
                if amount is not None:
                    try:
                        total += float(amount)
                    except (TypeError, ValueError):
                        continue
            try:
                out.append(
                    (
                        datetime.datetime.fromtimestamp(stamp, datetime.UTC),
                        total / 3.0,
                    )
                )
            except (TypeError, ValueError, OSError):
                continue
        return out or None

    def get_forecast_data(self):
        """Fetch and return daily forecast data from /data/2.5/forecast.

        The 3-hourly entries are aggregated into UTC calendar days, and each entry
        carries the span it covers (FORECAST_DAY_START/END).
        Today's partial data is excluded; up to 4 complete future days are returned.
        """
        return self._forecast_gate.run(self._fetch_forecast)

    def _fetch_forecast(self):
        """Body of ``get_forecast_data``, run inside ``_forecast_gate``."""
        if not fetch_gate.is_fresh(
            self._cached_forecast_at, self.cache_seconds, self.override_cache
        ):
            url = OWM_FORECAST_URL.format(self.latitude, self.longitude, self.api_key)
            try:
                req = _SESSION.get(url, timeout=60)
                self._forecast_gate.note_response(req)  # see _fetch_data
                doc = json.loads(req.text)
                _LOGGER.debug(
                    "OWMClient get_forecast_data called API %s and received %s",
                    url.replace(self.api_key, "***") if self.api_key else url,
                    doc,
                )

                if doc.get("cod") not in (200, "200"):
                    self.raiseHTTPError()

                self._cached_forecast_doc = doc
                entries = doc.get("list", [])
                if not entries:
                    _LOGGER.warning(
                        "Ignoring OWM input: missing or empty 'list' in forecast response"
                    )
                    return None

                today = datetime.datetime.now(datetime.UTC).date()
                daily_buckets: dict = {}
                for entry in entries:
                    day = datetime.datetime.fromtimestamp(
                        entry["dt"], datetime.UTC
                    ).date()
                    if day == today:
                        continue
                    daily_buckets.setdefault(day, []).append(entry)

                parsed_data_total = []
                for day in sorted(daily_buckets.keys()):
                    slots = daily_buckets[day]
                    mains = [s["main"] for s in slots]
                    temps = [m["temp"] for m in mains]
                    humidities = [m["humidity"] for m in mains]
                    pressures = [m["pressure"] for m in mains]
                    wind_speeds = [s.get("wind", {}).get("speed", 0.0) for s in slots]

                    avg_temp = sum(temps) / len(temps)
                    avg_humidity = sum(humidities) / len(humidities)
                    avg_pressure = sum(pressures) / len(pressures)
                    avg_wind = sum(wind_speeds) / len(wind_speeds)
                    min_temp = min(m.get("temp_min", m["temp"]) for m in mains)
                    max_temp = max(m.get("temp_max", m["temp"]) for m in mains)
                    rain = sum(s.get("rain", {}).get("3h", 0.0) for s in slots)
                    snow_mm = sum(s.get("snow", {}).get("3h", 0.0) for s in slots)

                    # The bucket IS a UTC calendar day (see the grouping above).
                    day_start = datetime.datetime(
                        day.year, day.month, day.day, tzinfo=datetime.UTC
                    )

                    parsed_data_total.append(
                        {
                            MAPPING_TEMPERATURE: avg_temp,
                            MAPPING_MIN_TEMP: min_temp,
                            MAPPING_MAX_TEMP: max_temp,
                            MAPPING_HUMIDITY: avg_humidity,
                            MAPPING_PRESSURE: relative_to_absolute_pressure(
                                avg_pressure, self.elevation
                            ),
                            MAPPING_WINDSPEED: avg_wind * _WIND_HEIGHT_CORRECTION,
                            MAPPING_DEWPOINT: _compute_dew_point(
                                avg_temp, avg_humidity
                            ),
                            MAPPING_PRECIPITATION: rain + snow_mm,
                            FORECAST_DAY_START: day_start,
                            FORECAST_DAY_END: day_start + datetime.timedelta(days=1),
                        }
                    )

                self._cached_forecast_data = parsed_data_total
                self._cached_forecast_at = datetime.datetime.now()
                return parsed_data_total
            except (requests.RequestException, json.JSONDecodeError) as ex:
                _LOGGER.error("Error reading from OWM forecast: %s", ex)
            else:
                return None
        else:
            _LOGGER.debug("Returning cached OWM forecastdata")
            return self._cached_forecast_data

    def raiseHTTPError(self):
        """Raise an OSError when the OWM API returns an HTTP error."""
        raise OSError(
            "Cannot interact with OWM API, check API key is valid and has not maxed out the allowed requests. If it is a new key, wait at least a day before reporting an issue."
        )

    def validationError(self, key, value, minval, maxval):
        """Raise a ValueError if the value for a key is outside the expected range."""
        raise ValueError(
            f"Value {value} is not valid for {key}. Excepted range: {minval}-{maxval}"
        )
