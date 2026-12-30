"""Regression tests for winget table parsing, clock alarms, keyboard handles, weather rain, and spectrum bounds."""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest

from core.services.audio_visualizer.spectrum import SpectrumAnalyzer
from core.services.clock import alarms as alarms_mod
from core.services.clock.alarms import Alarm, AlarmService
from core.services.language import keyboard as kbd_mod
from core.services.updates import winget
from core.services.weather import conditions, forecast


def test_winget_stops_at_second_table_and_keeps_multiword_headers() -> None:
    sample = "\n".join(
        [
            "Name   Id             Version  Available Version  Source",
            "--------------------------------------------------------",
            "Git    Git.Git        2.47.0   2.47.1             winget",
            "",
            "Name   Id             Version  Available",
            "----------------------------------------",
            "Other  Other.Pkg      1.0.0    2.0.0",
        ]
    )
    rows = winget.parse_table(sample)
    assert [r["id"] for r in rows] == ["Git.Git"]
    assert rows[0]["availableVersion"] == "2.47.1"


def test_alarm_dst_fold_and_missed_oneshot(monkeypatch: pytest.MonkeyPatch) -> None:
    base_dt = datetime(2026, 11, 1, 1, 30)
    t0 = base_dt.replace(fold=0).timestamp()
    t1 = base_dt.replace(fold=1).timestamp()
    alarm = Alarm(id=1, hour=1, minute=30, days=[], name="Fold", on=True, after=t0)
    if t1 > t0:
        assert alarm.next_ring(t0) == t1

    now = datetime(2026, 12, 20, 7, 5)
    old = datetime(2026, 12, 16, 7, 0)
    monkeypatch.setattr(alarms_mod, "time", SimpleNamespace(time=lambda: now.timestamp()))
    svc = AlarmService.__new__(AlarmService)
    svc.alarms = [
        Alarm(id=2, hour=7, minute=0, days=[], name="Old", on=True, after=(old - timedelta(minutes=1)).timestamp())
    ]
    svc.timers = []
    svc.widgets = []
    svc.ready = True
    svc.ringing = []
    svc.alarms_changed = cast(Any, SimpleNamespace(emit=lambda: None))
    svc.timers_changed = cast(Any, SimpleNamespace(emit=lambda: None))
    svc.ringing_changed = cast(Any, SimpleNamespace(emit=lambda: None))
    svc.now_changed = cast(Any, SimpleNamespace(emit=lambda: None))
    svc._save = lambda: None  # pyright: ignore[reportPrivateUsage]
    svc._schedule = lambda: None  # pyright: ignore[reportPrivateUsage]
    svc.check()
    assert svc.ringing == []
    assert svc.alarms[0].on is False


def test_keyboard_skips_device_and_ime_handles(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []

    def fake_locale(loc_id: int, _kind: int) -> str:
        calls.append(loc_id)
        return "en"

    monkeypatch.setattr(kbd_mod, "_locale_info", fake_locale)
    info = kbd_mod.language_info(0xF0010409)
    assert info["layout_name"] == ""
    assert info["full_layout_name"] == ""
    assert info["layout_country_name"] == ""
    assert all(cid == 0x0409 for cid in calls)


def test_weather_thunderstorm_codes_and_showers() -> None:
    assert {95, 96, 99}.issubset(conditions.RAIN_CODES)
    data: dict[str, Any] = {
        "current": {
            "time": "2026-12-30T12:00",
            "temperature_2m": 10.0,
            "apparent_temperature": 9.0,
            "relative_humidity_2m": 80,
            "surface_pressure": 1010.0,
            "precipitation": 0.0,
            "cloud_cover": 90,
            "weather_code": 95,
            "wind_speed_10m": 10.0,
            "wind_direction_10m": 180,
            "wind_gusts_10m": 15.0,
            "is_day": 1,
        },
        "current_units": {"temperature_2m": "°C"},
        "daily": {
            "time": ["2026-12-30"],
            "weather_code": [95],
            "temperature_2m_max": [12.0],
            "temperature_2m_min": [6.0],
            "apparent_temperature_max": [11.0],
            "apparent_temperature_min": [5.0],
            "sunrise": ["2026-12-30T07:00"],
            "sunset": ["2026-12-30T17:00"],
            "precipitation_probability_max": [60],
            "precipitation_sum": [1.0],
            "rain_sum": [0.0],
            "showers_sum": [1.0],
            "snowfall_sum": [0.0],
            "uv_index_max": [1.0],
            "wind_speed_10m_max": [15.0],
            "wind_gusts_10m_max": [25.0],
            "wind_direction_10m_dominant": [180],
        },
        "daily_units": {"temperature_2m_max": "°C"},
        "hourly": {
            "time": ["2026-12-30T12:00"],
            "temperature_2m": [10.0],
            "apparent_temperature": [9.0],
            "relative_humidity_2m": [80],
            "surface_pressure": [1010.0],
            "cloud_cover": [90],
            "precipitation": [0.5],
            "rain": [0.0],
            "showers": [0.5],
            "snowfall": [0.0],
            "precipitation_probability": [60],
            "weather_code": [80],
            "wind_speed_10m": [10.0],
            "wind_direction_10m": [180],
            "wind_gusts_10m": [15.0],
            "uv_index": [1.0],
            "visibility": [10000.0],
            "is_day": [1],
        },
        "hourly_units": {"temperature_2m": "°C"},
    }
    settings: dict[str, Any] = {"units": "metric", "timeFormat": "24h", "forecastDays": 1, "hideDecimal": False}
    place: dict[str, Any] = {"name": "Test"}
    parsed = forecast.forecast_model(data, settings, place)
    assert parsed["values"]["rain_chance"] == "60%"


def test_spectrum_bins_never_wrap_backward() -> None:
    analyzer = SpectrumAnalyzer(bands=64, fft_size=64, sample_rate=48000, f_min=50.0, f_max=20000.0)
    prev_start = 0
    for start, end in analyzer._band_bins:  # pyright: ignore[reportPrivateUsage]
        if (start, end) == (0, 0):
            continue
        assert start >= prev_start
        prev_start = start
