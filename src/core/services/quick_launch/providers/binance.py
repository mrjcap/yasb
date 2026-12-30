import json
import logging
import re
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from typing import Any

from PyQt6.QtGui import QGuiApplication

from core.services.quick_launch.base_provider import BaseProvider, ProviderResult
from core.services.quick_launch.providers.resources.icons import ICON_BINANCE

_CACHE_MAX_AGE = 30.0  # seconds
_ERROR_RETRY_AGE = 5.0  # seconds


class BinanceProvider(BaseProvider):
    """Show live binance prices from Binance."""

    name = "binance"
    display_name = "Binance"
    input_placeholder = "Search crypto prices..."
    icon = ICON_BINANCE

    def __init__(self, config: dict[str, Any] | None = None):
        super().__init__(config)
        self._lock = threading.Lock()
        self._shutdown = False
        self._pairs: list[str] = [p.upper() for p in self.config.get("pairs", ["BTC/USDT"])]
        self._round: int = self.config.get("round", 2)
        self._prices: dict[str, float] = {}
        self._cache_timestamp: float | None = None
        self._error_timestamp: float | None = None
        self._fetch_attempted: bool = False
        self._is_fetching: bool = False
        self._error_msg: str | None = None
        self._open_url: bool = self.config.get("open_url", False)
        self._domain: str = self.config.get("domain", "api-gcp.binance.com")
        self._connect_about_to_quit()

    def on_deactivate(self) -> None:
        with self._lock:
            self._error_timestamp = None

    def shutdown(self) -> None:
        with self._lock:
            self._shutdown = True
        super().shutdown()

    def match(self, text: str) -> bool:
        if self.prefix:
            return text.strip().startswith(self.prefix)
        return True

    def get_results(self, text: str, **kwargs: Any) -> list[ProviderResult]:
        cancel_event = kwargs.get("cancel_event")
        if cancel_event and cancel_event.is_set():
            return []

        query = self.get_query_text(text).strip().upper()

        prices, is_fetching, error_msg = self._get_prices_snapshot()
        if prices is None:
            if is_fetching:
                return [
                    ProviderResult(
                        title="Loading crypto prices...",
                        description="Fetching latest data from Binance",
                        icon_path=ICON_BINANCE,
                        provider=self.name,
                        is_loading=True,
                    )
                ]
            else:
                desc = "Could not fetch prices from Binance"
                if error_msg:
                    desc = f"API Error: {error_msg}"
                return [
                    ProviderResult(
                        title="Crypto prices unavailable",
                        description=desc,
                        icon_path=ICON_BINANCE,
                        provider=self.name,
                    )
                ]

        quantity, symbol = self._parse_query(query)

        dyn_pair = None
        pair_match = re.match(r"^([A-Z0-9]+)(?:\s+TO\s+|\s*/\s*|\s+)([A-Z0-9]+)$", symbol.strip())
        if pair_match:
            dyn_pair = f"{pair_match.group(1)}/{pair_match.group(2)}"

        pairs_to_check = list(self._pairs)
        if dyn_pair and dyn_pair not in pairs_to_check:
            pairs_to_check.insert(0, dyn_pair)

        results: list[ProviderResult] = []
        for pair in pairs_to_check:
            if "/" not in pair:
                continue
            base = pair.split("/")[0]
            quote = pair.split("/")[1]

            if dyn_pair:
                if pair != dyn_pair:
                    continue
            elif symbol and symbol not in base:
                continue

            price = prices.get(pair.replace("/", ""), 0)

            if price == 0 and pair == dyn_pair and pair not in self._pairs:
                continue

            total = quantity * price

            if total > 0 and total < 0.01:
                display = f"{total:,.6f}"
            elif total > 0 and total < 1.0:
                display = f"{total:,.4f}"
            else:
                display = f"{total:,.{self._round}f}"

            title = f"{quantity} {base} = {display} {quote}"
            results.append(
                ProviderResult(
                    title=title,
                    description=f"{'Open Binance' if self._open_url else 'Copy'}",
                    icon_path=ICON_BINANCE,
                    provider=self.name,
                    action_data={
                        "pair": pair,
                        "base": base,
                        "value": display,
                        "title": title,
                    },
                )
            )

        if not results:
            return [
                ProviderResult(
                    title="No matching pairs",
                    description=f"No results for '{symbol}' in configured pairs",
                    icon_path=ICON_BINANCE,
                    provider=self.name,
                )
            ]
        return results

    def execute(self, result: ProviderResult) -> bool:
        pair = result.action_data.get("pair", "")
        base = result.action_data.get("base", "")
        title = result.action_data.get("title", "")
        if not base:
            return False

        if self._open_url:
            trade_pair = pair.replace("/", "_") if "/" in pair else f"{base}_USDT"
            url = f"https://www.binance.com/en/trade/{trade_pair}"
            webbrowser.open(url)

        clipboard = QGuiApplication.clipboard()
        if clipboard:
            clipboard.setText(title)
        return True

    def _parse_query(self, query: str):
        query = query.lower().strip().replace(",", "")
        quantity = 1.0
        match = re.match(r"^(\d+(?:\.\d+)?)(?:([kmbt])(?=\s|$))?", query)

        if match:
            num = float(match.group(1))
            suffix = match.group(2)

            if suffix == "k":
                num *= 1_000
            elif suffix == "m":
                num *= 1_000_000
            elif suffix == "b":
                num *= 1_000_000_000
            elif suffix == "t":
                num *= 1_000_000_000_000
            else:
                num = int(num) if num == int(num) else num

            quantity = num
            query = query[match.end() :].strip()

        symbol = query
        return quantity, symbol.upper()

    def _get_prices(self) -> dict[str, float] | None:
        prices, _, _ = self._get_prices_snapshot()
        return prices

    def _get_prices_snapshot(self) -> tuple[dict[str, float] | None, bool, str | None]:
        now = time.monotonic()
        should_spawn = False
        with self._lock:
            if self._shutdown:
                return (dict(self._prices) if self._prices else None), False, self._error_msg

            cache_fresh = (
                bool(self._prices)
                and self._cache_timestamp is not None
                and (now - self._cache_timestamp) < _CACHE_MAX_AGE
            )
            if cache_fresh:
                return dict(self._prices), False, None

            error_cooling_down = self._error_timestamp is not None and (now - self._error_timestamp) < _ERROR_RETRY_AGE
            if not self._is_fetching and not error_cooling_down:
                self._fetch_attempted = True
                self._is_fetching = True
                should_spawn = True

            prices_copy = dict(self._prices) if self._prices else None
            is_fetching = self._is_fetching
            error_msg = self._error_msg

        if should_spawn:

            def fetch_and_notify() -> None:
                fresh: dict[str, float] | None = None
                unexpected_err: str | None = None
                try:
                    fresh = self._fetch_prices()
                except Exception as e:
                    logging.warning("Binance fetch failed unexpectedly: %s", e)
                    unexpected_err = str(e)
                finally:
                    done_at = time.monotonic()
                    with self._lock:
                        if not self._shutdown:
                            if fresh:
                                self._prices = fresh
                                self._cache_timestamp = done_at
                                self._error_msg = None
                                self._error_timestamp = None
                            else:
                                if unexpected_err is not None:
                                    self._error_msg = unexpected_err
                                self._error_timestamp = done_at
                        self._is_fetching = False
                        refresh_cb = None if self._shutdown else self.request_refresh

                    if refresh_cb:
                        try:
                            refresh_cb()
                        except Exception as e:
                            logging.warning("Failed to request refresh: %s", e)

            threading.Thread(target=fetch_and_notify, daemon=True).start()

        return prices_copy, is_fetching, error_msg

    def _set_error(self, msg: str | None) -> None:
        with self._lock:
            if not self._shutdown:
                self._error_msg = msg

    def _fetch_prices(self) -> dict[str, float] | None:
        try:
            url = f"https://{self._domain}/api/v3/ticker/price"
            req = urllib.request.Request(url, headers={"User-Agent": "yasb/1.0"})
            with urllib.request.urlopen(req, timeout=5) as resp:  # noqa: S310
                data = json.loads(resp.read())

            prices: dict[str, float] = {}
            for entry in data:
                symbol = entry.get("symbol", "")
                price = entry.get("price")
                if symbol and price:
                    prices[symbol] = float(price)
            self._set_error(None)
            return prices if prices else None

        except urllib.error.HTTPError as e:
            if e.code == 429:
                self._set_error("Rate limit reached. Please wait a moment.")
            elif e.code == 403:
                self._set_error("Access denied. Your IP might be blocked.")
            elif e.code == 418:
                self._set_error("IP banned due to rate limit violations.")
            elif e.code == 404:
                self._set_error("Not found. Please verify the domain in the configuration file.")
            elif e.code >= 500:
                self._set_error(f"Binance server error ({e.code}).")
            else:
                try:
                    data = json.loads(e.read().decode())
                    msg = data.get("msg")
                    self._set_error(msg if msg else f"Request failed (Status {e.code})")
                except Exception:
                    self._set_error(f"HTTP Error {e.code}")
            return None

        except urllib.error.URLError as e:
            reason_str = str(e.reason).lower()
            if "getaddrinfo" in reason_str or "not known" in reason_str:
                self._set_error(
                    "DNS lookup failed. Check your connection and verify the domain in the configuration file."
                )
            elif "timed out" in reason_str or "timeout" in reason_str:
                self._set_error("Connection timed out. Try again later.")
            elif "ssl" in reason_str or "handshake" in reason_str:
                self._set_error("SSL error. Check your system clock or network.")
            elif "refused" in reason_str:
                self._set_error("Connection refused. Server might be down.")
            else:
                clean_reason = str(e.reason)
                if clean_reason.startswith("[Errno"):
                    try:
                        clean_reason = clean_reason.split("]", 1)[1].strip().capitalize()
                    except IndexError, AttributeError:
                        pass
                self._set_error(f"Network Error: {clean_reason}")
            return None

        except TimeoutError:
            self._set_error("Connection timed out. Try again later.")
            return None

        except json.JSONDecodeError:
            self._set_error("Invalid response from Binance API.")
            return None

        except Exception as e:
            logging.warning("Binance unexpected error: %s", e)
            self._set_error(f"Unexpected error: {e}")
            return None
