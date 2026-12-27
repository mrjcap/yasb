import json
import logging
import os
import re
import tempfile
import threading
import time
from threading import Event
from typing import Any
from xml.etree import ElementTree

from PyQt6.QtGui import QGuiApplication

from core.services.quick_launch.base_provider import BaseProvider, ProviderResult
from core.services.quick_launch.providers.resources.icons import ICON_CURRENCY
from core.utils.system import app_data_path

_ECB_URL = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml"
_ECB_NS = {
    "gesmes": "http://www.gesmes.org/xml/2002-08-01",
    "ecb": "http://www.ecb.int/vocabulary/2002-08-01/eurofxref",
}
_CACHE_FILE = str(app_data_path("services/quick_launch/currency_rates.json"))
_CACHE_MAX_AGE = 12 * 3600  # 12 hours
_RETRY_COOLDOWN = 60.0  # seconds before retrying after a failed network fetch

# Common currencies shown when only source currency is typed
_COMMON_TARGETS = ("USD", "EUR", "GBP", "JPY", "CHF", "CAD", "AUD", "CNY")

_CURRENCY_SYMBOLS: dict[str, str] = {
    "USD": "$",
    "EUR": "€",
    "GBP": "£",
    "JPY": "¥",
    "CNY": "¥",
    "CHF": "CHF",
    "CAD": "C$",
    "AUD": "A$",
    "KRW": "₩",
    "INR": "₹",
    "BRL": "R$",
    "TRY": "₺",
    "PLN": "zł",
    "SEK": "kr",
    "NOK": "kr",
    "DKK": "kr",
    "CZK": "Kč",
    "HUF": "Ft",
    "RUB": "₽",
    "THB": "฿",
    "MXN": "Mex$",
    "ZAR": "R",
    "SGD": "S$",
    "HKD": "HK$",
    "NZD": "NZ$",
}

# Input pattern: amount, source currency, optional target currency
_QUERY_RE = re.compile(
    r"^([\d.,]+)?\s*([a-zA-Z]{3})\s+(?:to\s+)?([a-zA-Z]{3})$",
)
# Single currency pattern for showing rate overview
_SINGLE_RE = re.compile(r"^([\d.,]+)?\s*([a-zA-Z]{3})$")


class CurrencyProvider(BaseProvider):
    """Convert between currencies using ECB daily rates (cached 12h)."""

    name = "currency"
    display_name = "Currency Converter"
    input_placeholder = "Convert currency, e.g. 100 usd eur..."
    icon = ICON_CURRENCY

    def __init__(self, config: dict[str, Any] | None = None):
        super().__init__(config)
        self._lock = threading.Lock()
        self._shutdown = False
        self._rates: dict[str, float] | None = None  # rates relative to EUR
        self._rates_timestamp: float = 0.0
        self._last_attempt: float | None = None
        self._fetching = False
        self._disk_checked = False
        self._connect_about_to_quit()

    def on_deactivate(self) -> None:
        with self._lock:
            if self._rates is None:
                self._last_attempt = None

    def shutdown(self) -> None:
        with self._lock:
            self._shutdown = True
        super().shutdown()

    def _emit_refresh(self) -> None:
        with self._lock:
            if self._shutdown:
                return
            cb = self.request_refresh
        if cb:
            try:
                cb()
            except Exception:
                pass

    def match(self, text: str) -> bool:
        if self.prefix:
            return text.strip().startswith(self.prefix)
        return True

    def get_results(self, text: str, **kwargs: Any) -> list[ProviderResult]:
        cancel_event = kwargs.get("cancel_event")
        if cancel_event and cancel_event.is_set():
            return []

        query = self.get_query_text(text).strip()
        if not query:
            return [
                ProviderResult(
                    title="Type currency conversion",
                    description="e.g. 100 usd eur, 50 gbp jpy, usd eur",
                    icon_path=ICON_CURRENCY,
                    provider=self.name,
                )
            ]

        rates, is_fetching = self._get_rates_snapshot(cancel_event=cancel_event)
        if cancel_event and cancel_event.is_set():
            return []
        if rates is None:
            if is_fetching:
                return [
                    ProviderResult(
                        title="Loading currency rates...",
                        description="Fetching latest ECB exchange rates",
                        icon_path=ICON_CURRENCY,
                        provider=self.name,
                        is_loading=True,
                    )
                ]
            return [
                ProviderResult(
                    title="Currency rates unavailable",
                    description="No internet connection and no cached rates",
                    icon_path=ICON_CURRENCY,
                    provider=self.name,
                )
            ]

        # Try full conversion: [amount] SRC DST
        m = _QUERY_RE.match(query)
        if m:
            amount_str, src, dst = m.group(1), m.group(2).upper(), m.group(3).upper()
            amount = self._parse_amount(amount_str) if amount_str else 1.0
            return self._convert(rates, amount, src, dst)

        # Try single currency: [amount] SRC -> show common targets
        m = _SINGLE_RE.match(query)
        if m:
            amount_str, src = m.group(1), m.group(2).upper()
            amount = self._parse_amount(amount_str) if amount_str else 1.0
            if src in rates or src == "EUR":
                return self._show_overview(rates, amount, src)

        # Try partial match - suggest currencies
        upper_query = query.upper().split()
        if len(upper_query) == 1 and len(upper_query[0]) <= 3:
            partial = upper_query[0]
            matches = [c for c in sorted(rates.keys()) if c.startswith(partial)]
            if "EUR".startswith(partial):
                matches.insert(0, "EUR")
            if matches:
                results: list[ProviderResult] = []
                for code in matches[:10]:
                    sym = _CURRENCY_SYMBOLS.get(code, code)
                    results.append(
                        ProviderResult(
                            title=f"{code}",
                            description=f"{sym} · Type amount and target e.g. 100 {code.lower()} usd",
                            icon_path=ICON_CURRENCY,
                            provider=self.name,
                        )
                    )
                return results

        return [
            ProviderResult(
                title="Invalid format",
                description="Use: [amount] SRC DST  e.g. 100 usd eur",
                icon_path=ICON_CURRENCY,
                provider=self.name,
            )
        ]

    def execute(self, result: ProviderResult) -> bool:
        value = result.action_data.get("copy_value", "")
        if value:
            clipboard = QGuiApplication.clipboard()
            if clipboard:
                clipboard.setText(value)
        return False  # Keep popup open

    def _convert(self, rates: dict[str, float], amount: float, src: str, dst: str) -> list[ProviderResult]:
        src_rate = self._get_rate(rates, src)
        dst_rate = self._get_rate(rates, dst)
        if src_rate is None:
            return [
                ProviderResult(
                    title=f"Unknown currency: {src}",
                    description="Check currency code",
                    icon_path=ICON_CURRENCY,
                    provider=self.name,
                )
            ]
        if dst_rate is None:
            return [
                ProviderResult(
                    title=f"Unknown currency: {dst}",
                    description="Check currency code",
                    icon_path=ICON_CURRENCY,
                    provider=self.name,
                )
            ]

        converted = amount * (dst_rate / src_rate)
        rate = dst_rate / src_rate
        dst_sym = _CURRENCY_SYMBOLS.get(dst, dst)

        # Format the converted value
        if converted >= 1000:
            display = f"{converted:,.2f}"
        elif converted >= 1:
            display = f"{converted:.4f}".rstrip("0").rstrip(".")
        else:
            display = f"{converted:.6f}".rstrip("0").rstrip(".")

        # Format amount
        if amount == int(amount):
            amt_display = f"{int(amount):,}"
        else:
            amt_display = f"{amount:,.2f}"

        return [
            ProviderResult(
                title=f"{dst_sym}{display} {dst}",
                description=f"{amt_display} {src} -> {dst} · Rate: {rate:.6f}".rstrip("0").rstrip("."),
                icon_path=ICON_CURRENCY,
                provider=self.name,
                action_data={"copy_value": display},
            )
        ]

    def _show_overview(self, rates: dict[str, float], amount: float, src: str) -> list[ProviderResult]:
        targets = [c for c in _COMMON_TARGETS if c != src]
        results: list[ProviderResult] = []
        src_rate = self._get_rate(rates, src)
        if src_rate is None:
            return []

        if amount == int(amount):
            amt_display = f"{int(amount):,}"
        else:
            amt_display = f"{amount:,.2f}"

        for dst in targets:
            dst_rate = self._get_rate(rates, dst)
            if dst_rate is None:
                continue
            converted = amount * (dst_rate / src_rate)
            dst_sym = _CURRENCY_SYMBOLS.get(dst, dst)

            if converted >= 1000:
                display = f"{converted:,.2f}"
            elif converted >= 1:
                display = f"{converted:.4f}".rstrip("0").rstrip(".")
            else:
                display = f"{converted:.6f}".rstrip("0").rstrip(".")

            results.append(
                ProviderResult(
                    title=f"{dst_sym}{display} {dst}",
                    description=f"{amt_display} {src} -> {dst}",
                    icon_path=ICON_CURRENCY,
                    provider=self.name,
                    action_data={"copy_value": display},
                )
            )
        return results

    def _get_rate(self, rates: dict[str, float], code: str) -> float | None:
        if code == "EUR":
            return 1.0
        return rates.get(code)

    def _parse_amount(self, s: str) -> float:
        s = s.replace(",", "")
        try:
            return float(s)
        except ValueError:
            return 1.0

    def _get_rates(self) -> dict[str, float] | None:
        rates, _ = self._get_rates_snapshot()
        return rates

    def _get_rates_snapshot(self, cancel_event: Event | None = None) -> tuple[dict[str, float] | None, bool]:
        wall_now = time.time()
        mono_now = time.monotonic()

        with self._lock:
            if self._shutdown:
                return (dict(self._rates) if self._rates else None), False
            if self._rates and (wall_now - self._rates_timestamp) < _CACHE_MAX_AGE:
                return dict(self._rates), False
            need_disk = not self._disk_checked

        if need_disk:
            if cancel_event and cancel_event.is_set():
                return None, False
            disk_rates, disk_ts = self._load_cache()
            with self._lock:
                self._disk_checked = True
                if disk_rates and (self._rates is None or disk_ts > self._rates_timestamp):
                    self._rates = disk_rates
                    self._rates_timestamp = disk_ts

        should_spawn = False
        with self._lock:
            if self._shutdown:
                return (dict(self._rates) if self._rates else None), False
            if self._rates and (wall_now - self._rates_timestamp) < _CACHE_MAX_AGE:
                return dict(self._rates), False

            can_retry = self._last_attempt is None or (mono_now - self._last_attempt) >= _RETRY_COOLDOWN
            if not self._fetching and can_retry and not (cancel_event and cancel_event.is_set()):
                self._fetching = True
                self._last_attempt = mono_now
                should_spawn = True

            current_rates = dict(self._rates) if self._rates else None
            is_fetching = self._fetching

        if should_spawn:

            def _do_fetch() -> None:
                fresh: dict[str, float] | None = None
                try:
                    fresh = self._fetch_rates()
                except Exception as exc:
                    logging.warning("Failed to fetch ECB rates: %s", exc)
                finally:
                    should_save = False
                    should_refresh = False
                    with self._lock:
                        if not self._shutdown:
                            if fresh:
                                self._rates = fresh
                                self._rates_timestamp = time.time()
                                should_save = True
                            should_refresh = True
                        self._fetching = False
                    if should_save and fresh:
                        self._save_cache(fresh)
                    if should_refresh:
                        self._emit_refresh()

            threading.Thread(target=_do_fetch, daemon=True).start()

        return current_rates, is_fetching

    def _fetch_rates(self) -> dict[str, float] | None:
        try:
            import urllib.request

            req = urllib.request.Request(_ECB_URL, headers={"User-Agent": "yasb/1.0"})
            with urllib.request.urlopen(req, timeout=5) as resp:  # noqa: S310
                xml_data = resp.read()

            root = ElementTree.fromstring(xml_data)  # noqa: S314
            cube = root.find(".//ecb:Cube/ecb:Cube", _ECB_NS)
            if cube is None:
                return None

            rates: dict[str, float] = {}
            for child in cube:
                currency = child.get("currency")
                rate = child.get("rate")
                if currency and rate:
                    rates[currency] = float(rate)

            return rates if rates else None
        except Exception as e:
            logging.warning("Failed to fetch ECB rates: %s", e)
            return None

    def _load_cache(self) -> tuple[dict[str, float] | None, float]:
        try:
            if not os.path.isfile(_CACHE_FILE):
                return None, 0.0
            with open(_CACHE_FILE, encoding="utf-8") as f:
                data = json.load(f)
            return data.get("rates"), float(data.get("timestamp", 0.0))
        except Exception:
            return None, 0.0

    def _save_cache(self, rates: dict[str, float]):
        tmp_path: str | None = None
        try:
            parent = os.path.dirname(_CACHE_FILE)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=parent or None,
                prefix=".currency_rates.",
                suffix=".tmp",
                delete=False,
            ) as f:
                tmp_path = f.name
                json.dump({"rates": rates, "timestamp": time.time()}, f)
            os.replace(tmp_path, _CACHE_FILE)
            tmp_path = None
        except Exception as e:
            logging.warning("Failed to save currency cache: %s", e)
            if tmp_path:
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
