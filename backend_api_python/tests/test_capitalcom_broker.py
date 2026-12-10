"""Capital.com CFD adapter: transport, order semantics and QuantDinger wiring."""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.services.broker_market_policy import is_long_only_broker, validate_strategy_config
from app.services.live_trading import account_positions, alpaca_ownership
from app.services.live_trading.broker_snapshot import broker_position_maps
from app.services.openapi_brokers import CapitalComClient, CapitalComConfig
from app.services.openapi_brokers.base import BrokerApiError
from app.services.openapi_brokers.capitalcom import DEMO_BASE_URL, LIVE_BASE_URL, clear_session_cache
from app.services.pending_orders.broker_support import broker_protection_kwargs
from app.services.quick_trade.protection_policy import validate_manual_protection


@pytest.fixture(autouse=True)
def _fresh_session_cache():
    clear_session_cache()
    yield
    clear_session_cache()


class FakeResponse:
    def __init__(self, status=200, body=None, headers=None):
        self.status_code = status
        self._body = body
        self.headers = headers or {}
        self.content = b"" if body is None else json.dumps(body).encode()
        self.text = self.content.decode()

    @property
    def ok(self):
        return 200 <= self.status_code < 300

    def json(self):
        if self._body is None:
            raise ValueError("no body")
        return self._body


class FakeSession:
    """Routes (method, path) to queued responses and records every call."""

    def __init__(self, routes=None, *, hedging=False):
        self.calls = []
        self.logins = 0
        self.routes = {
            ("GET", "/accounts/preferences"): [FakeResponse(body={"hedgingMode": hedging, "leverages": {}})],
        }
        for key, value in (routes or {}).items():
            self.routes[key] = list(value) if isinstance(value, list) else [value]

    def post(self, url, json=None, headers=None, timeout=None):
        assert url.endswith("/session")
        self.logins += 1
        self.calls.append(("POST", "/session", json, headers))
        return FakeResponse(
            body={"currentAccountId": "ACC-1", "currencyIsoCode": "EUR"},
            headers={"CST": f"cst-{self.logins}", "X-SECURITY-TOKEN": f"tok-{self.logins}"},
        )

    def request(self, method, url, params=None, json=None, headers=None, timeout=None):
        path = url.split("/api/v1", 1)[1]
        self.calls.append((method, path, json if json is not None else params, headers))
        queue = self.routes.get((method, path))
        if not queue:
            raise AssertionError(f"unexpected call {method} {path}")
        return queue.pop(0) if len(queue) > 1 else queue[0]

    def close(self):
        pass


def make_client(routes=None, *, hedging=False, **config):
    session = FakeSession(routes, hedging=hedging)
    params = dict(api_key="key", identifier="me@example.com", password="pw", environment="demo")
    params.update(config)
    client = CapitalComClient(CapitalComConfig(**params), session=session, sleep=lambda _s: None)
    return client, session


def test_requires_credentials_and_valid_environment():
    with pytest.raises(ValueError, match="credentialsRequired"):
        CapitalComClient(CapitalComConfig(api_key="", identifier="x", password="y"))
    with pytest.raises(ValueError, match="invalidEnvironment"):
        CapitalComClient(CapitalComConfig(api_key="k", identifier="x", password="y", environment="prod"))
    assert make_client(environment="live")[0].base_url == LIVE_BASE_URL
    assert make_client(environment="paper")[0].base_url == DEMO_BASE_URL


def test_config_repr_hides_secrets():
    text = repr(CapitalComConfig(api_key="SECRET-KEY", identifier="me", password="SECRET-PW"))
    assert "SECRET" not in text


def test_connect_logs_in_and_uses_session_tokens():
    client, session = make_client()
    assert client.connect() is True
    login = session.calls[0]
    assert login[2] == {"identifier": "me@example.com", "password": "pw", "encryptedPassword": False}
    assert login[3]["X-CAP-API-KEY"] == "key"
    prefs = session.calls[1]
    assert prefs[3]["CST"] == "cst-1" and prefs[3]["X-SECURITY-TOKEN"] == "tok-1"
    status = client.get_connection_status()
    assert status["connected"] and status["paper"] and status["account_id"] == "ACC-1"
    assert status["hedging_mode"] is False


def test_clients_of_one_credential_share_a_session():
    first, session = make_client({("GET", "/positions"): FakeResponse(body={"positions": []})})
    first.connect()
    second = CapitalComClient(first.config, session=session, sleep=lambda _s: None)
    second.connect()
    assert second.get_positions() == []
    assert session.logins == 1
    second.disconnect()
    third = CapitalComClient(first.config, session=session, sleep=lambda _s: None)
    third.connect()
    assert session.logins == 1  # disconnect is local; the server session stays usable


def test_connect_fails_closed_when_hedging_mode_is_enabled():
    client, _ = make_client(hedging=True)
    with pytest.raises(BrokerApiError, match="hedgingModeEnabled"):
        client.connect()
    assert client.connected is False
    allowed, _ = make_client(hedging=True, allow_hedging_mode=True)
    assert allowed.connect() is True


def test_switches_to_configured_sub_account():
    client, session = make_client(
        {("PUT", "/session"): FakeResponse(body={"trailingStopsEnabled": False})},
        account_id="ACC-2",
    )
    client.connect()
    assert ("PUT", "/session", {"accountId": "ACC-2"}) == session.calls[1][:3]
    assert client.account_id == "ACC-2"


def test_expired_session_is_renewed_once():
    client, session = make_client({
        ("GET", "/accounts"): [
            FakeResponse(401, {"errorCode": "error.invalid.session.token"}),
            FakeResponse(body={"accounts": [{"accountId": "ACC-1", "currency": "EUR", "preferred": True,
                                             "balance": {"balance": 1000, "deposit": 1000,
                                                         "profitLoss": -25.5, "available": 800}}]}),
        ],
    })
    client.connect()
    summary = client.get_account_summary()
    assert session.logins == 2
    assert summary["equity"] == pytest.approx(974.5)
    assert summary["cash"] == 1000 and summary["buying_power"] == 800 and summary["currency"] == "EUR"


def test_positions_map_epics_back_to_quantdinger_symbols():
    client, _ = make_client({("GET", "/positions"): FakeResponse(body={"positions": [
        {"position": {"dealId": "d1", "direction": "SELL", "size": 2, "level": 2400.5, "upl": 12.0, "currency": "USD"},
         "market": {"epic": "GOLD", "instrumentName": "Gold", "bid": 2390.0, "offer": 2390.6}},
        {"position": {"dealId": "d2", "direction": "BUY", "size": 1000, "level": 1.08, "upl": -1.0},
         "market": {"epic": "EURUSD", "bid": 1.079, "offer": 1.0791}},
    ]})})
    client.connect()
    rows = client.get_positions(raise_on_error=True)
    assert rows[0]["symbol"] == "XAUUSD" and rows[0]["side"] == "short" and rows[0]["quantity"] == 2
    assert rows[0]["current_price"] == 2390.6  # shorts are valued at the offer
    assert rows[1]["symbol"] == "EURUSD" and rows[1]["side"] == "long"
    sizes, prices, _ = broker_position_maps(rows)
    assert sizes["XAU/USD"] == {"long": 0.0, "short": 2.0}
    assert sizes["EUR/USD"]["long"] == 1000 and prices["EUR/USD"]["long"] == pytest.approx(1.08)


def test_market_order_is_confirmed_and_reconcilable_by_client_id():
    client, session = make_client({
        ("POST", "/positions"): FakeResponse(body={"dealReference": "o_123"}),
        ("GET", "/confirms/o_123"): [
            FakeResponse(404, {"errorCode": "error.not-found.dealReference"}),
            FakeResponse(body={"dealStatus": "ACCEPTED", "dealId": "p_1", "epic": "GOLD", "level": 2401.2,
                               "size": 1.5, "direction": "BUY", "status": "OPEN",
                               "affectedDeals": [{"dealId": "p_1", "status": "OPENED"}]}),
        ],
    })
    client.connect()
    result = client.place_market_order(symbol="XAU/USD", side="buy", quantity=1.5, client_order_id="qd_9_77")
    post = next(call for call in session.calls if call[:2] == ("POST", "/positions"))
    assert post[2] == {"epic": "GOLD", "direction": "BUY", "size": 1.5, "guaranteedStop": False}
    assert result.success and result.status == "filled"
    assert result.order_id == "o_123" and result.filled == 1.5 and result.avg_price == 2401.2
    assert result.raw["client_order_id"] == "qd_9_77" and result.raw["symbol"] == "XAUUSD"
    assert result.raw["fee_status"] == "actual_zero"
    again = client.get_order_status_by_client_id("qd_9_77")
    assert again.order_id == "o_123" and again.filled == 1.5
    filled = client.get_orders(status="filled", symbol="XAUUSD")
    assert [row["order_id"] for row in filled] == ["o_123"]


def test_sell_order_sends_stop_and_profit_levels():
    client, session = make_client({
        ("POST", "/positions"): FakeResponse(body={"dealReference": "o_9"}),
        ("GET", "/confirms/o_9"): FakeResponse(body={"dealStatus": "ACCEPTED", "epic": "EURUSD",
                                                     "level": 1.1, "size": 1000}),
    })
    client.connect()
    client.place_market_order(symbol="EURUSD", side="sell", quantity=1000,
                              stop_loss_price=1.11, take_profit_price=1.09)
    post = next(call for call in session.calls if call[:2] == ("POST", "/positions"))
    assert post[2]["direction"] == "SELL"
    assert post[2]["stopLevel"] == 1.11 and post[2]["profitLevel"] == 1.09
    with pytest.raises(ValueError, match="protection.unsupported"):
        client.place_market_order(symbol="EURUSD", side="sell", quantity=1000, trailing_stop_pct=0.01)


def test_rejected_deal_and_validation_errors_are_explicit_rejections():
    client, _ = make_client({
        ("POST", "/positions"): [
            FakeResponse(body={"dealReference": "o_r"}),
            FakeResponse(400, {"errorCode": "error.invalid.size.minvalue"}),
        ],
        ("GET", "/confirms/o_r"): FakeResponse(body={"dealStatus": "REJECTED", "reason": "MARKET_CLOSED"}),
    })
    client.connect()
    rejected = client.place_market_order(symbol="EURUSD", side="buy", quantity=1)
    assert not rejected.success and "MARKET_CLOSED" in rejected.message and rejected.filled == 0
    invalid = client.place_market_order(symbol="EURUSD", side="buy", quantity=1)
    assert not invalid.success and "error.invalid.size.minvalue" in invalid.message


def test_server_errors_stay_ambiguous():
    client, _ = make_client({("POST", "/positions"): FakeResponse(503, {"errorCode": "service.unavailable"})})
    client.connect()
    with pytest.raises(BrokerApiError, match="HTTP 503"):
        client.place_market_order(symbol="EURUSD", side="buy", quantity=1)


def test_limit_orders_are_not_routed():
    client, _ = make_client()
    with pytest.raises(ValueError, match="unsupportedOrderType"):
        client.place_limit_order(symbol="EURUSD", side="buy", quantity=1, price=1.0)


def test_unknown_client_order_id_requires_manual_reconciliation():
    client, _ = make_client()
    with pytest.raises(BrokerApiError, match="orderUnavailable"):
        client.get_order_status_by_client_id("qd_1_1")


def test_quantity_is_rounded_down_to_dealing_rules():
    client, session = make_client({("GET", "/markets/GOLD"): FakeResponse(body={
        "instrument": {"epic": "GOLD", "name": "Gold", "lotSize": 1, "currency": "USD"},
        "dealingRules": {"minDealSize": {"value": 0.1}, "minSizeIncrement": {"value": 0.1},
                         "maxDealSize": {"value": 1000}},
        "snapshot": {"marketStatus": "TRADEABLE", "bid": 2400, "offer": 2400.5},
    })})
    client.connect()
    assert client.normalize_strategy_quantity("XAUUSD", 1.2789) == pytest.approx(1.2)
    with pytest.raises(ValueError, match="belowMinDealSize"):
        client.normalize_strategy_quantity("XAUUSD", 0.05)
    # Instrument rules are cached per epic.
    assert sum(1 for call in session.calls if call[1] == "/markets/GOLD") == 1


def test_symbol_map_override():
    client, _ = make_client(symbol_map={"US500": "US500", "xau/usd": "GOLD_SPOT"})
    assert client.to_epic("XAUUSD") == "GOLD_SPOT"
    assert client.from_epic("GOLD_SPOT") == "XAUUSD"
    assert client.to_epic("Forex:GBP/JPY") == "GBPJPY"


def test_policy_and_protection_wiring():
    assert not is_long_only_broker("capitalcom")
    validate_strategy_config(exchange_id="capitalcom", market_category="Forex",
                             market_type="spot", trade_direction="short")
    values = validate_manual_protection({"side": "buy", "sl_price": 1.05, "orderType": "market"},
                                        exchange_id="capitalcom", market_type="Forex")
    assert values["sl_price"] == 1.05
    with pytest.raises(ValueError, match="protection.unsupported"):
        validate_manual_protection({"side": "buy", "trailing_stop_pct": 0.01},
                                   exchange_id="capitalcom", market_type="Forex")
    # Native CFD stops are opt-in because they can close positions without a signal.
    assert broker_protection_kwargs("capitalcom", {}, {}, ref_price=1, stop_price=0.9, take_price=1.2) == {}
    assert broker_protection_kwargs(
        "capitalcom", {}, {"native_cfd_protection": True}, ref_price=1, stop_price=0.9, take_price=1.2,
    ) == {"stop_loss_price": 0.9, "take_profit_price": 1.2}
    assert broker_protection_kwargs("forthright", {}, {}, ref_price=7, stop_price=0, take_price=0) == {
        "reference_price": 7,
    }


def test_factory_builds_connected_capitalcom_client(monkeypatch):
    from app.services.live_trading import factory

    monkeypatch.setattr(factory, "is_trading_venue_enabled", lambda _venue: True)
    monkeypatch.setattr(CapitalComClient, "connect", lambda self: True)
    client = factory.create_client({
        "exchange_id": "capitalcom", "api_key": "k", "identifier": "me", "password": "pw",
        "environment": "demo", "symbol_map": {"DE40": "DE40"},
    }, market_type="spot")
    assert isinstance(client, CapitalComClient)
    assert client.environment == "demo" and client.to_epic("DE40") == "DE40"
    live = factory.create_client({
        "exchange_id": "capitalcom", "api_key": "k", "identifier": "me", "password": "pw", "environment": "live",
    }, market_type="spot")
    assert live.base_url == LIVE_BASE_URL


def _ownership_fixture(monkeypatch, positions, allocations):
    db = MagicMock()
    db.__enter__.return_value = db
    cur = db.cursor.return_value

    def query(sql, params):
        assert params[1] == ["spot", "forex"]
        cur.fetchall.return_value = allocations

    cur.execute.side_effect = query
    monkeypatch.setattr(account_positions, "get_db_connection", lambda: db)
    monkeypatch.setattr(alpaca_ownership, "ensure_alpaca_settled", lambda **kw: None)
    monkeypatch.setattr(alpaca_ownership, "evaluate_and_record_ownership", lambda **kw: SimpleNamespace(allowed=True))
    client = object.__new__(CapitalComClient)
    monkeypatch.setattr(client, "get_positions", lambda **kw: positions)
    monkeypatch.setattr(client, "get_orders", lambda **kw: [])
    monkeypatch.setattr(client, "normalize_strategy_quantity", lambda _symbol, qty: float(qty))
    return client


def test_short_entry_is_allowed_without_opposite_inventory(monkeypatch):
    client = _ownership_fixture(monkeypatch, positions=[], allocations=[])
    quantity = alpaca_ownership.guarded_alpaca_quantity(
        client=client, strategy_id=5, user_id=7, credential_id=33, symbol="EURUSD",
        signal_type="open_short", amount=1000, order_id=1, exchange_id="capitalcom",
    )
    assert quantity == 1000


def test_short_exit_is_capped_to_strategy_inventory(monkeypatch):
    client = _ownership_fixture(
        monkeypatch,
        positions=[{"symbol": "XAUUSD", "side": "short", "quantity": 3.0}],
        allocations=[
            {"strategy_id": 5, "side": "short", "size": 1.0, "symbol": "XAUUSD"},
            {"strategy_id": 6, "side": "short", "size": 2.0, "symbol": "XAUUSD"},
        ],
    )
    quantity = alpaca_ownership.guarded_alpaca_quantity(
        client=client, strategy_id=5, user_id=7, credential_id=33, symbol="XAUUSD",
        signal_type="close_short", amount=3.0, order_id=2, exchange_id="capitalcom",
    )
    assert quantity == 1.0


def test_long_entry_blocked_while_account_is_short(monkeypatch):
    client = _ownership_fixture(monkeypatch, positions=[{"symbol": "EURUSD", "side": "short", "quantity": 500}],
                                allocations=[])
    with pytest.raises(ValueError, match="oppositeInventory"):
        alpaca_ownership.guarded_alpaca_quantity(
            client=client, strategy_id=5, user_id=7, credential_id=33, symbol="EURUSD",
            signal_type="open_long", amount=1000, order_id=3, exchange_id="capitalcom",
        )


def test_route_credential_payload_validation():
    from app.routes.openapi_brokers import _client, _public_error, _request_config

    config = _request_config("capitalcom", {
        "apiKey": " key ", "identifier": "me@example.com", "password": "pw", "environment": "live",
        "symbolMap": '{"DE40": "DE40"}', "nativeCfdProtection": "true",
    })
    assert config["api_key"] == "key" and config["environment"] == "live"
    assert config["symbol_map"] == {"DE40": "DE40"} and config["native_cfd_protection"] is True
    assert config["market_category"] == "Forex"
    assert isinstance(_client("capitalcom", config), CapitalComClient)
    with pytest.raises(ValueError, match="credentialsRequired"):
        _request_config("capitalcom", {"apiKey": "k", "identifier": "me"})
    with pytest.raises(ValueError, match="invalidEnvironment"):
        _request_config("capitalcom", {"apiKey": "k", "identifier": "me", "password": "p", "environment": "x"})
    with pytest.raises(ValueError, match="invalidSymbolMap"):
        _request_config("capitalcom", {"apiKey": "k", "identifier": "me", "password": "p", "symbolMap": "{bad"})
    assert _public_error(BrokerApiError("brokerAccounts.capitalcom.authFailed:error.invalid.details"),
                         "fallback") == "brokerAccounts.capitalcom.authFailed"
    assert _public_error(ValueError("brokerAccounts.capitalcom.hedgingModeEnabled"),
                         "fallback") == "brokerAccounts.capitalcom.hedgingModeEnabled"
