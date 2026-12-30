"""Regression tests for QuickLaunch OKLab/rgba parsing, calculator commas/percentages, binance suffix, and negative units."""

from __future__ import annotations

import math

from core.services.quick_launch.providers import binance, calculator, color, unit_converter


def test_oklab_and_rgba_parsing() -> None:
    L, a, b = color._rgb_to_oklab(0, 255, 0)  # pyright: ignore[reportPrivateUsage]
    assert math.isclose(L, 0.8664, abs_tol=1e-3)
    assert math.isclose(a, -0.2339, abs_tol=1e-3)
    assert math.isclose(b, 0.1795, abs_tol=1e-3)

    assert color._parse_color("rgba(255, 0, 0, 50%)") == (255, 0, 0, 128)  # pyright: ignore[reportPrivateUsage]
    assert color._parse_color("rgba(255, 0, 0, 1.2.3)") is None  # pyright: ignore[reportPrivateUsage]
    assert color._parse_color("oklab(., 0, 0)") is None  # pyright: ignore[reportPrivateUsage]


def test_calculator_binance_and_units() -> None:
    calc = calculator.CalculatorProvider()
    assert calc.get_results("min(1, 2) + 1,000")[0].title == "1001"
    assert calc.get_results("10% of 200 + 5")[0].title == "25"

    bp = binance.BinanceProvider()
    assert bp._parse_query("1btc")[:2] == (1, "BTC")  # pyright: ignore[reportPrivateUsage]
    assert bp._parse_query("10k btc")[:2] == (10000.0, "BTC")  # pyright: ignore[reportPrivateUsage]

    uc = unit_converter.UnitConverterProvider()
    res = uc.get_results("-40 c to f")
    assert res and "-40" in res[0].title
