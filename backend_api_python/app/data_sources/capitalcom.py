"""Capital.com price history for CFD markets.

Candles come from ``GET /prices/{epic}`` of the Capital.com public API, so
backtests and live strategies see the same bid/ask prices the Capital.com
broker adapter trades at. The source authenticates with a dedicated,
system-level data login (``CAPITALCOM_DATA_*`` settings) rather than with a
user's broker credential, so market data never borrows one tenant's account
for another tenant. A demo API key is sufficient for price data.
"""
from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from app.data_sources.base import TIMEFRAME_SECONDS, BaseDataSource
from app.utils.logger import get_logger

logger = get_logger(__name__)

# Strategy timeframe -> Capital.com price resolution.
RESOLUTIONS: Dict[str, str] = {
    "1m": "MINUTE",
    "5m": "MINUTE_5",
    "15m": "MINUTE_15",
    "30m": "MINUTE_30",
    "1H": "HOUR",
    "4H": "HOUR_4",
    "1D": "DAY",
    "1W": "WEEK",
}
_TIMEFRAME_ALIASES = {"1h": "1H", "4h": "4H", "1d": "1D", "1w": "1W"}

# Capital.com returns at most 1000 candles per request.
_PAGE_SIZE = 1000
# Hard stop for one get_kline call (50 pages = 50,000 candles).
_MAX_PAGES = 50

_CLIENT_LOCK = threading.Lock()
_CLIENT_CACHE: Dict[tuple, Any] = {}


def _setting(name: str, default: str = "") -> str:
    return str(os.getenv(name, default) or default).strip()


def data_credentials() -> Dict[str, str]:
    """Return the configured Capital.com data login (secrets included)."""
    environment = _setting("CAPITALCOM_DATA_ENVIRONMENT", "demo").lower() or "demo"
    return {
        "api_key": _setting("CAPITALCOM_DATA_API_KEY"),
        "identifier": _setting("CAPITALCOM_DATA_IDENTIFIER"),
        "password": str(os.getenv("CAPITALCOM_DATA_PASSWORD", "") or ""),
        "environment": environment if environment in ("demo", "live") else "demo",
    }


def is_configured() -> bool:
    creds = data_credentials()
    return bool(creds["api_key"] and creds["identifier"] and creds["password"])


def forex_enabled() -> bool:
    """True when Forex K-lines should be served from Capital.com first."""
    flag = _setting("CAPITALCOM_DATA_FOR_FOREX", "false").lower() in ("1", "true", "yes", "on")
    return flag and is_configured()


def _symbol_map() -> Dict[str, str]:
    raw = _setting("CAPITALCOM_DATA_SYMBOL_MAP")
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except ValueError:
        logger.warning("CAPITALCOM_DATA_SYMBOL_MAP is not valid JSON; ignoring it")
        return {}
    if not isinstance(value, dict):
        return {}
    return {str(k): str(v) for k, v in value.items() if str(k).strip() and str(v).strip()}


def _normalize_timeframe(timeframe: str) -> str:
    raw = str(timeframe or "").strip()
    return _TIMEFRAME_ALIASES.get(raw.lower(), raw)


def _format_utc(ts: int) -> str:
    return datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def _parse_utc(value: Any) -> Optional[int]:
    text = str(value or "").strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f", "%Y/%m/%d %H:%M:%S"):
        try:
            return int(datetime.strptime(text, fmt).replace(tzinfo=timezone.utc).timestamp())
        except ValueError:
            continue
    return None


def _mid(price: Any) -> Optional[float]:
    if not isinstance(price, dict):
        return None
    bid, ask = price.get("bid"), price.get("ask")
    try:
        if bid is not None and ask is not None:
            return (float(bid) + float(ask)) / 2.0
        if bid is not None:
            return float(bid)
        if ask is not None:
            return float(ask)
    except (TypeError, ValueError):
        return None
    return None


class CapitalComDataSource(BaseDataSource):
    """K-lines and quotes for Capital.com CFDs (indices, commodities, FX, shares)."""

    name = "CFD/Capital.com"

    def __init__(self, client_factory=None):
        self._client_factory = client_factory

    # ------------------------------------------------------------------
    # Client
    # ------------------------------------------------------------------
    def _client(self):
        if self._client_factory is not None:
            return self._client_factory()
        creds = data_credentials()
        if not (creds["api_key"] and creds["identifier"] and creds["password"]):
            raise RuntimeError("capitalcom_data_not_configured")
        symbol_map = _symbol_map()
        key = (creds["environment"], creds["api_key"], creds["identifier"].lower(),
               json.dumps(symbol_map, sort_keys=True))
        with _CLIENT_LOCK:
            client = _CLIENT_CACHE.get(key)
            if client is None:
                from app.services.openapi_brokers import CapitalComClient, CapitalComConfig

                client = CapitalComClient(CapitalComConfig(
                    api_key=creds["api_key"],
                    identifier=creds["identifier"],
                    password=creds["password"],
                    environment=creds["environment"],
                    symbol_map=symbol_map,
                ))
                _CLIENT_CACHE.clear()
                _CLIENT_CACHE[key] = client
            return client

    # ------------------------------------------------------------------
    # K-lines
    # ------------------------------------------------------------------
    def _row(self, item: dict) -> Optional[Dict[str, Any]]:
        ts = _parse_utc(item.get("snapshotTimeUTC") or item.get("snapshotTime"))
        values = [_mid(item.get(key)) for key in ("openPrice", "highPrice", "lowPrice", "closePrice")]
        if ts is None or any(value is None for value in values):
            return None
        open_, high, low, close = values
        try:
            volume = float(item.get("lastTradedVolume") or 0.0)
        except (TypeError, ValueError):
            volume = 0.0
        return self.format_kline(ts, open_, high, low, close, volume)

    def _fetch_page(self, client, symbol: str, resolution: str, start: int, end: int) -> List[dict]:
        from app.services.openapi_brokers.base import BrokerApiError

        try:
            return client.get_prices(symbol, resolution=resolution, max_bars=_PAGE_SIZE,
                                     start=_format_utc(start), end=_format_utc(end))
        except BrokerApiError as exc:
            # Capital.com answers 404 (error.prices.not-found) for windows
            # without candles, for example a weekend or before listing.
            if "HTTP 404" in str(exc) or "not-found" in str(exc):
                return []
            raise

    def get_kline(
        self,
        symbol: str,
        timeframe: str,
        limit: int,
        before_time: Optional[int] = None,
        after_time: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        tf = _normalize_timeframe(timeframe)
        resolution = RESOLUTIONS.get(tf)
        if not resolution:
            logger.debug("Capital.com has no %s resolution for %s", timeframe, symbol)
            return []
        interval = TIMEFRAME_SECONDS[tf]
        limit = max(1, int(limit or 1))
        client = self._client()

        now = int(datetime.now(timezone.utc).timestamp())
        end = min(int(before_time), now) if before_time else now
        floor = int(after_time) if after_time is not None else None
        bars: Dict[int, Dict[str, Any]] = {}
        empty_windows = 0
        for _ in range(_MAX_PAGES):
            start = end - interval * _PAGE_SIZE
            if floor is not None:
                start = max(start, floor)
            if start >= end:
                break
            page = self._fetch_page(client, symbol, resolution, start, end)
            rows = [row for row in (self._row(item) for item in page) if row]
            if not rows:
                # Allow a few empty windows (weekends, holidays) before giving up.
                empty_windows += 1
                if empty_windows >= 3:
                    break
                end = start
                continue
            empty_windows = 0
            for row in rows:
                bars[int(row["time"])] = row
            earliest = min(int(row["time"]) for row in rows)
            if floor is None and len(bars) >= limit:
                break
            if earliest >= end:
                break
            end = earliest - 1
            if floor is not None and end <= floor:
                break

        result = [bars[ts] for ts in sorted(bars)]
        return self.filter_and_limit(
            result,
            limit,
            before_time,
            after_time=after_time,
            truncate=(after_time is None),
        )

    # ------------------------------------------------------------------
    # Quotes
    # ------------------------------------------------------------------
    def get_ticker(self, symbol: str) -> Dict[str, Any]:
        quote = self._client().get_ticker(symbol)
        last = float(quote.get("last") or 0.0)
        return {
            "symbol": symbol,
            "last": last,
            "price": last,
            "bid": quote.get("bid"),
            "ask": quote.get("ask"),
            "market_status": quote.get("market_status"),
        }
