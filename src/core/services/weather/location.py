"""The place each location id shows and its last forecast, kept in services/weather/locations.json in YASB's app data
folder."""

import json
import logging
import math
import os
import tempfile
import time
from contextlib import suppress
from pathlib import Path
from typing import Any, TypeIs, cast

from core.utils.system import app_data_path

LOCATION_FILE = "services/weather/locations.json"
# What a place keeps of the geocoding result it was picked from
PLACE_FIELDS = ("name", "latitude", "longitude", "country", "admin1", "admin2", "admin3", "timezone")
COORDINATES = ("latitude", "longitude")


def _object(value: Any) -> dict[str, Any]:
    return cast(dict[str, Any], value) if isinstance(value, dict) else {}


def _read() -> dict[str, Any]:
    path = app_data_path(LOCATION_FILE)
    if not path.exists():
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        logging.warning("Could not read %s: %s", path, e)
        return {}
    return _object(data)


def _write(data: dict[str, Any]) -> None:
    path = app_data_path(LOCATION_FILE)
    tmp_path: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, raw_tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
        tmp_path = Path(raw_tmp)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False, allow_nan=False)
            f.flush()
        for attempt in range(5):
            try:
                os.replace(tmp_path, path)
                tmp_path = None
                break
            except PermissionError:
                if path.is_dir() or attempt == 4:
                    raise
                time.sleep(0.01 * (attempt + 1))
    except (OSError, ValueError) as e:
        if tmp_path is not None:
            with suppress(OSError):
                tmp_path.unlink(missing_ok=True)
        logging.error("Could not write %s: %s", path, e)


def _entry(location_id: str) -> dict[str, Any]:
    return _object(_read().get(location_id))


def _is_finite_number(value: Any) -> TypeIs[int | float]:
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


def has_coordinates(place: dict[str, Any]) -> bool:
    lat = place.get("latitude")
    lon = place.get("longitude")
    return (
        _is_finite_number(lat)
        and _is_finite_number(lon)
        and -90.0 <= float(lat) <= 90.0
        and -180.0 <= float(lon) <= 180.0
    )


def _cached_days(forecast: Any) -> int:
    if not isinstance(forecast, dict):
        return 0
    daily = cast(dict[str, Any], forecast).get("daily")
    times = cast(dict[str, Any], daily).get("time") if isinstance(daily, dict) else None
    return len(cast(list[Any], times)) if isinstance(times, list) else 0


def _parse_timestamp_ms(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    try:
        parsed = int(value)
    except TypeError, ValueError, OverflowError:
        return 0
    return parsed if parsed > 0 else 0


def place_fields(source: dict[str, Any]) -> dict[str, Any]:
    place = {field: source.get(field) or "" for field in PLACE_FIELDS}
    place.update({field: source[field] for field in COORDINATES})
    return place


def region(place: dict[str, Any]) -> str:
    """Where a place lies, such as "Île-de-France, France"."""
    parts: list[str] = []
    for field in ("admin3", "admin2", "admin1", "country"):
        part = str(place.get(field) or "")
        if part and part != place.get("name") and part not in parts:
            parts.append(part)
    return ", ".join(parts)


def place_row(place: dict[str, Any]) -> dict[str, Any]:
    """A place as QML gets it: its saved fields and where it lies."""
    return {**place_fields(place), "region": region(place)}


def load_location(location_id: str) -> dict[str, Any] | None:
    """The saved place, or None when there is none or it has no coordinates."""
    entry = _entry(location_id)
    return place_fields(entry) if has_coordinates(entry) else None


def save_location(location_id: str, place: dict[str, Any]) -> None:
    data = _read()
    previous = _object(data.get(location_id))
    entry = place_fields(place)
    entry["name"] = entry["name"] or "Unknown"
    # The forecast stays when only the name changes
    if all(previous.get(field) == entry[field] for field in COORDINATES):
        entry.update(
            {key: previous[key] for key in ("cached_data", "last_updated_ms", "units", "caches") if key in previous}
        )
    data[location_id] = entry
    _write(data)


def delete_location(location_id: str) -> None:
    data = _read()
    if data.pop(location_id, None) is not None:
        _write(data)


def load_weather_cache(
    location_id: str, units: str | None = None, min_days: int = 0
) -> tuple[dict[str, Any] | None, int, str]:
    """The last forecast, when it was fetched in ms since the epoch, and its units."""
    entry = _entry(location_id)
    primary_forecast = _object(entry.get("cached_data"))
    primary_ts = _parse_timestamp_ms(entry.get("last_updated_ms"))
    primary_units = str(entry.get("units") or "")

    if units is None:
        if not primary_forecast:
            return None, 0, ""
        return primary_forecast, primary_ts, primary_units

    candidates: list[tuple[dict[str, Any], int, str]] = []
    if primary_forecast:
        candidates.append((primary_forecast, primary_ts, primary_units))
    raw_caches = entry.get("caches")
    if isinstance(raw_caches, dict):
        for slot in cast(dict[str, Any], raw_caches).values():
            slot_obj = _object(slot)
            slot_forecast = _object(slot_obj.get("cached_data"))
            if slot_forecast:
                candidates.append(
                    (
                        slot_forecast,
                        _parse_timestamp_ms(slot_obj.get("last_updated_ms")),
                        str(slot_obj.get("units") or ""),
                    )
                )

    best: tuple[dict[str, Any], int, str] | None = None
    for cand_forecast, cand_ts, cand_units in candidates:
        if cand_units != units or _cached_days(cand_forecast) < min_days:
            continue
        if best is None or cand_ts > best[1]:
            best = (cand_forecast, cand_ts, cand_units)
    return best if best is not None else (None, 0, "")


def save_weather_cache(location_id: str, forecast: dict[str, Any], units: str) -> None:
    data = _read()
    entry = _object(data.get(location_id))
    if not entry:
        return
    now = int(time.time() * 1000)
    new_days = _cached_days(forecast)
    existing_forecast = _object(entry.get("cached_data"))
    existing_units = str(entry.get("units") or "")
    existing_days = _cached_days(existing_forecast)

    if not existing_forecast or (existing_units == units and new_days >= existing_days):
        entry.update({"cached_data": forecast, "last_updated_ms": now, "units": units})
        raw_caches = entry.get("caches")
        if isinstance(raw_caches, dict):
            caches = cast(dict[str, Any], raw_caches)
            caches.pop(f"{units}:{new_days}", None)
            if not caches:
                entry.pop("caches", None)
    else:
        raw_caches = entry.get("caches")
        caches = cast(dict[str, Any], raw_caches) if isinstance(raw_caches, dict) else {}
        caches[f"{units}:{new_days}"] = {"cached_data": forecast, "last_updated_ms": now, "units": units}
        entry["caches"] = caches
    _write(data)
