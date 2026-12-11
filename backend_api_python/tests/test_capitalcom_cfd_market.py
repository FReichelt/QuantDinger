"""CFD market: Capital.com price source, routing, policy and live gates."""

from datetime import datetime, timezone

import pytest

from app.data_sources import capitalcom as capitalcom_data
from app.data_sources.capitalcom import CapitalComDataSource
from app.data_sources.factory import DataSourceFactory
from app.markets.cfd import cfd_quote_currency
from app.markets.registry import list_market_keys, serialize_market_module, MARKET_MODULES
from app.services.broker_market_policy import (
    allows_spot_short,
    is_compatible_credential,
    validate_strategy_config,
)
from app.services.openapi_brokers.base import BrokerApiError
from app.services.strategy_v2.contract import StrategyV2ContractError
from app.services.strategy_v2.deployment import StrategyV2DeploymentService
from app.services.strategy_v2.instruments import parse_instrument
from app.services.strategy_v2.live_execution import LiveOrderRequest, StrategyV2OrderGateway
from app.services.symbol_master_sync import FETCHERS, fetch_cfd_symbols

from tests.test_capitalcom_broker import FakeResponse, make_client


def _ts(text):
    return int(datetime.strptime(text, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp())


def _candle(text, bid, ask=None):
    ask = bid + 1.0 if ask is None else ask
    price = {"bid": bid, "ask": ask}
    return {
        "snapshotTimeUTC": text,
        "openPrice": price,
        "highPrice": {"bid": bid + 5, "ask": ask + 5},
        "lowPrice": {"bid": bid - 5, "ask": ask - 5},
        "closePrice": price,
        "lastTradedVolume": 42,
    }


class FakePriceClient:
    """Serves candles per requested window and records the windows."""

    def __init__(self, candles, *, not_found=False):
        self.candles = candles
        self.not_found = not_found
        self.calls = []

    def get_prices(self, symbol, *, resolution, max_bars, start, end):
        self.calls.append((symbol, resolution, max_bars, start, end))
        if self.not_found:
            raise BrokerApiError("HTTP 404: error.prices.not-found")
        lo, hi = _ts(start), _ts(end)
        rows = [c for c in self.candles if lo <= _ts(c["snapshotTimeUTC"]) <= hi]
        return rows[-max_bars:]


# ---------------------------------------------------------------------------
# Instrument parsing, routing and catalog
# ---------------------------------------------------------------------------

def test_cfd_prefix_parses_to_cfd_market():
    spec = parse_instrument("CFD:US100")
    assert (spec.market, spec.symbol, spec.market_type) == ("CFD", "US100", "")
    assert parse_instrument("cfd:oil_crude").symbol == "OIL_CRUDE"


def test_factory_routes_cfd_to_capitalcom_source():
    assert DataSourceFactory.normalize_market("cfd") == "CFD"
    assert DataSourceFactory.normalize_market("CFD") == "CFD"
    assert isinstance(DataSourceFactory.get_source("CFD"), CapitalComDataSource)


def test_cfd_market_module_is_registered_with_capitalcom_live_broker():
    assert "CFD" in list_market_keys()
    snapshot = serialize_market_module(MARKET_MODULES["CFD"], env={})
    assert snapshot["live_brokers"] == ["capitalcom"]
    assert "live" in snapshot["features"]
    assert snapshot["status"] == "blocked"  # data login not configured
    configured = serialize_market_module(MARKET_MODULES["CFD"], env={"CAPITALCOM_DATA_API_KEY": "x"})
    assert configured["status"] == "ready"


def test_cfd_catalog_seed_rows():
    rows = fetch_cfd_symbols()
    assert FETCHERS["CFD"] is fetch_cfd_symbols
    symbols = {row.symbol: row for row in rows}
    assert {"US500", "US100", "US30", "DE40", "UK100"} <= set(symbols)
    assert all(row.market == "CFD" and row.exchange == "capitalcom" for row in rows)
    assert symbols["DE40"].currency == "EUR"


def test_cfd_quote_currency():
    assert cfd_quote_currency("CFD:DE40") == "EUR"
    assert cfd_quote_currency("UK100") == "GBP"
    assert cfd_quote_currency("CFD:OIL_CRUDE") == ""


# ---------------------------------------------------------------------------
# Broker policy and live gates
# ---------------------------------------------------------------------------

def test_policy_allows_capitalcom_cfd_both_directions():
    validate_strategy_config(exchange_id="capitalcom", market_category="CFD",
                             market_type="spot", trade_direction="both")
    assert is_compatible_credential("capitalcom", "CFD")
    assert not is_compatible_credential("alpaca", "CFD")
    with pytest.raises(ValueError):
        validate_strategy_config(exchange_id="alpaca", market_category="CFD", market_type="spot")


@pytest.mark.parametrize("market,allowed", [("Forex", True), ("CFD", True), ("USStock", False), ("Crypto", False)])
def test_spot_short_allowed_only_for_cfd_style_markets(market, allowed):
    assert allows_spot_short(market) is allowed


def _request(market_category, action="open_short"):
    return LiveOrderRequest(
        strategy_id=1, strategy_run_id=1, user_id=1, symbol="US100", action=action,
        quantity=1.0, reference_price=100.0, signal_timestamp=1, market_type="spot",
        execution_mode="live", exchange_id="capitalcom", market_category=market_category,
    )


@pytest.mark.parametrize("market", ["Forex", "CFD"])
def test_live_short_orders_pass_validation_for_capitalcom_markets(market):
    assert StrategyV2OrderGateway._validate(_request(market)).action == "open_short"


def test_live_short_orders_still_rejected_for_spot_stocks():
    with pytest.raises(ValueError, match="spotShortUnsupported"):
        StrategyV2OrderGateway._validate(_request("USStock"))


def test_live_cfd_deployment_requires_capitalcom(monkeypatch):
    from app.services.strategy_v2 import deployment

    monkeypatch.setattr(deployment, "is_trading_venue_enabled", lambda _ex: True)
    StrategyV2DeploymentService._validate_execution_account(("CFD",), "capitalcom", "live")
    with pytest.raises(StrategyV2ContractError, match="cfdCredentialRequired"):
        StrategyV2DeploymentService._validate_execution_account(("CFD",), "alpaca", "live")


def test_live_cfd_quote_currency_comes_from_instrument():
    currency = StrategyV2DeploymentService._validate_live_quote_currency(
        markets=("CFD",),
        instruments=[{"market": "CFD", "symbol": "DE40"}],
        products=[],
        execution_mode="live",
    )
    assert currency == "EUR"


# ---------------------------------------------------------------------------
# Capital.com price source
# ---------------------------------------------------------------------------

def test_adapter_get_prices_sends_resolution_window_and_cap():
    client, session = make_client({
        ("GET", "/prices/US100"): FakeResponse(body={"prices": [_candle("2026-12-10T10:00:00", 100.0)]}),
    })
    rows = client.get_prices("CFD:US100", resolution="minute_15", max_bars=5000,
                             start="2026-12-10T09:00:00", end="2026-12-10T11:00:00")
    assert len(rows) == 1
    method, path, params, _headers = session.calls[-1]
    assert (method, path) == ("GET", "/prices/US100")
    assert params == {"resolution": "MINUTE_15", "max": 1000,
                      "from": "2026-12-10T09:00:00", "to": "2026-12-10T11:00:00"}


def test_kline_rows_use_mid_prices_and_respect_limit():
    candles = [_candle(f"2026-12-10T{h:02d}:00:00", 100.0 + h) for h in range(0, 10)]
    fake = FakePriceClient(candles)
    source = CapitalComDataSource(client_factory=lambda: fake)
    rows = source.get_kline("US100", "1H", 3, before_time=_ts("2026-12-10T10:00:00"))
    assert [r["time"] for r in rows] == [_ts(f"2026-12-10T0{h}:00:00") for h in (7, 8, 9)]
    assert rows[-1]["close"] == pytest.approx(109.5)  # mid of 109 / 110
    assert rows[-1]["high"] == pytest.approx(114.5)
    assert rows[-1]["volume"] == 42
    assert fake.calls[0][1] == "HOUR"


def test_kline_pages_back_to_after_time_for_backtests(monkeypatch):
    monkeypatch.setattr(capitalcom_data, "_PAGE_SIZE", 4)
    candles = [_candle(f"2026-12-10T{h:02d}:00:00", 100.0 + h) for h in range(0, 12)]
    fake = FakePriceClient(candles)
    source = CapitalComDataSource(client_factory=lambda: fake)
    rows = source.get_kline("DE40", "1H", 2, before_time=_ts("2026-12-10T12:00:00"),
                            after_time=_ts("2026-12-10T01:00:00"))
    assert [r["time"] for r in rows] == [_ts(f"2026-12-10T{h:02d}:00:00") for h in range(1, 12)]
    assert len(fake.calls) >= 3  # paged in windows of 4 candles


def test_kline_treats_not_found_windows_as_empty():
    source = CapitalComDataSource(client_factory=lambda: FakePriceClient([], not_found=True))
    assert source.get_kline("US30", "15m", 10, before_time=_ts("2026-12-10T12:00:00")) == []


def test_unsupported_timeframe_returns_no_rows():
    fake = FakePriceClient([])
    source = CapitalComDataSource(client_factory=lambda: fake)
    assert source.get_kline("US30", "3m", 10) == []
    assert fake.calls == []


def test_data_source_requires_configured_login(monkeypatch):
    for key in ("CAPITALCOM_DATA_API_KEY", "CAPITALCOM_DATA_IDENTIFIER", "CAPITALCOM_DATA_PASSWORD"):
        monkeypatch.delenv(key, raising=False)
    assert not capitalcom_data.is_configured()
    with pytest.raises(RuntimeError, match="capitalcom_data_not_configured"):
        CapitalComDataSource().get_kline("US100", "1H", 5)


def test_forex_prefers_capitalcom_only_when_enabled(monkeypatch):
    from app.data_sources.forex import ForexDataSource

    bar = {"time": _ts("2026-12-10T10:00:00"), "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 0.0}
    monkeypatch.setattr(CapitalComDataSource, "get_kline", lambda self, *a, **k: [bar])
    monkeypatch.setattr(ForexDataSource, "_get_kline_twelvedata", lambda self, *a, **k: [])
    monkeypatch.setattr(ForexDataSource, "_get_kline_tiingo", lambda self, *a, **k: [])
    monkeypatch.setattr(ForexDataSource, "_get_kline_yfinance", lambda self, *a, **k: [])

    monkeypatch.setattr(capitalcom_data, "forex_enabled", lambda: False)
    assert ForexDataSource().get_kline("EURUSD", "15m", 5) == []

    monkeypatch.setattr(capitalcom_data, "forex_enabled", lambda: True)
    assert ForexDataSource().get_kline("EURUSD", "15m", 5) == [bar]


def test_forex_flag_needs_credentials(monkeypatch):
    monkeypatch.setenv("CAPITALCOM_DATA_FOR_FOREX", "true")
    for key in ("CAPITALCOM_DATA_API_KEY", "CAPITALCOM_DATA_IDENTIFIER", "CAPITALCOM_DATA_PASSWORD"):
        monkeypatch.delenv(key, raising=False)
    assert capitalcom_data.forex_enabled() is False
    monkeypatch.setenv("CAPITALCOM_DATA_API_KEY", "k")
    monkeypatch.setenv("CAPITALCOM_DATA_IDENTIFIER", "me@example.com")
    monkeypatch.setenv("CAPITALCOM_DATA_PASSWORD", "pw")
    assert capitalcom_data.forex_enabled() is True
