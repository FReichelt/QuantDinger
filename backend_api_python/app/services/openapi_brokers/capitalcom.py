"""Capital.com CFD broker adapter (REST API v1).

Scope (intentionally conservative for live money):

* Market orders only (``POST /positions``), optionally with native stop-loss /
  take-profit levels attached to the opening deal. Working (limit/stop) orders
  are not routed by this adapter yet.
* The account must run with hedging mode **disabled** (netting). Then an order
  in the opposite direction of an open position reduces or closes it, which
  matches QuantDinger's netted long/short ledger. ``connect()`` fails closed
  when hedging mode is enabled unless ``allow_hedging_mode`` is set.
* Every accepted submission is verified through ``GET /confirms/{dealReference}``
  because Capital.com documents that a successful POST does not prove that the
  deal was opened.

API reference: https://open-api.capital.com/
"""

from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass, field
from decimal import ROUND_DOWN, Decimal
from typing import Any, Callable, Dict, List, Mapping, Optional

import requests

from .base import BrokerApiError, BrokerOrderResult, _number

LIVE_BASE_URL = "https://api-capital.backend-capital.com/api/v1"
DEMO_BASE_URL = "https://demo-api-capital.backend-capital.com/api/v1"

# QuantDinger / Forex-catalog symbol -> Capital.com epic. Anything not listed is
# sent unchanged (e.g. EURUSD, GBPJPY). Users can extend or override this via
# the credential's ``symbol_map``.
DEFAULT_SYMBOL_MAP: Dict[str, str] = {
    "XAUUSD": "GOLD",
    "XAGUSD": "SILVER",
}

_SESSION_ERRORS = (
    "error.invalid.session.token",
    "error.null.client.token",
    "error.null.account.token",
    "error.invalid.account.token",
    "error.security.client-token-missing",
)
# Capital.com expires tokens 10 minutes after last use; refresh a bit earlier.
_SESSION_IDLE_SECONDS = 9 * 60
# Documented limit: 10 requests/second per user and endpoint. Stay below it.
_MIN_REQUEST_INTERVAL = 0.12
_CONFIRM_ATTEMPTS = 6
_CONFIRM_DELAY = 0.35

# QuantDinger builds a fresh client per order dispatch and per position sync,
# while Capital.com allows only 20 logins per 5 minutes per API key. Share live
# session tokens between client instances of the same process.
_SESSION_CACHE: Dict[tuple, dict] = {}
_SESSION_CACHE_LOCK = threading.Lock()


def clear_session_cache() -> None:
    with _SESSION_CACHE_LOCK:
        _SESSION_CACHE.clear()


def _symbol_key(symbol: Any) -> str:
    value = str(symbol or "").strip().upper()
    for prefix in ("FOREX:", "CFD:", "CAPITALCOM:"):
        if value.startswith(prefix):
            value = value[len(prefix):]
    return value.replace("/", "").replace("-", "").replace("_", "").replace(" ", "")


def _bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class CapitalComConfig:
    api_key: str = field(repr=False)
    identifier: str
    password: str = field(repr=False)
    environment: str = "demo"
    account_id: str = ""
    symbol_map: Mapping[str, str] = field(default_factory=dict)
    allow_hedging_mode: bool = False
    timeout: int = 15


class CapitalComClient:
    """REST client exposing QuantDinger's broker-client contract for Capital.com."""

    broker_id = "capitalcom"

    def __init__(
        self,
        config: CapitalComConfig,
        *,
        session: Optional[requests.Session] = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ):
        if not str(config.api_key or "").strip() or not str(config.identifier or "").strip() or not str(config.password or ""):
            raise ValueError("brokerAccounts.credentialsRequired")
        environment = str(config.environment or "demo").strip().lower()
        if environment in ("paper", "testnet", "sandbox"):
            environment = "demo"
        if environment not in ("live", "demo"):
            raise ValueError("brokerAccounts.capitalcom.invalidEnvironment")
        self.config = config
        self.environment = environment
        self.base_url = LIVE_BASE_URL if environment == "live" else DEMO_BASE_URL
        self.timeout = max(3, min(int(config.timeout or 15), 60))
        self.session = session or requests.Session()
        self._sleep = sleep
        self._clock = clock
        self._lock = threading.RLock()
        self._cst = ""
        self._security_token = ""
        self._last_used = 0.0
        self._last_request = 0.0
        self.account_id = str(config.account_id or "").strip()
        self.account_currency = ""
        self.hedging_mode: Optional[bool] = None
        self.connected = False
        overrides = {_symbol_key(k): str(v).strip().upper() for k, v in dict(config.symbol_map or {}).items() if str(v or "").strip()}
        self._to_epic = {**DEFAULT_SYMBOL_MAP, **overrides}
        self._from_epic = {epic: symbol for symbol, epic in self._to_epic.items()}
        self._market_rules: Dict[str, dict] = {}
        self._orders: Dict[str, dict] = {}
        self._client_orders: Dict[str, str] = {}
        self._cache_key = (
            self.base_url,
            str(config.api_key).strip(),
            str(config.identifier).strip().lower(),
            self.account_id,
        )

    # ------------------------------------------------------------------
    # Transport
    # ------------------------------------------------------------------
    def _throttle(self) -> None:
        wait = _MIN_REQUEST_INTERVAL - (self._clock() - self._last_request)
        if wait > 0:
            self._sleep(wait)
        self._last_request = self._clock()

    @staticmethod
    def _error_detail(response: requests.Response) -> str:
        try:
            payload = response.json()
        except ValueError:
            return response.text[:200] if response.text else ""
        if isinstance(payload, dict):
            return str(payload.get("errorCode") or payload.get("message") or payload.get("error") or payload)
        return str(payload)

    def _login(self) -> None:
        self._throttle()
        response = self.session.post(
            f"{self.base_url}/session",
            json={
                "identifier": str(self.config.identifier).strip(),
                "password": str(self.config.password),
                "encryptedPassword": False,
            },
            headers={"X-CAP-API-KEY": str(self.config.api_key).strip(), "Content-Type": "application/json"},
            timeout=self.timeout,
        )
        if not response.ok:
            detail = self._error_detail(response)
            if response.status_code in (400, 401, 403):
                raise BrokerApiError(f"brokerAccounts.capitalcom.authFailed:{detail}")
            raise BrokerApiError(f"HTTP {response.status_code}: {detail}")
        cst = response.headers.get("CST", "")
        token = response.headers.get("X-SECURITY-TOKEN", "")
        if not cst or not token:
            raise BrokerApiError("brokerAccounts.capitalcom.authFailed:missing session tokens")
        self._cst, self._security_token = cst, token
        self._last_used = self._clock()
        try:
            body = response.json() or {}
        except ValueError:
            body = {}
        current = str(body.get("currentAccountId") or "")
        self.account_currency = str(body.get("currencyIsoCode") or self.account_currency or "")
        if self.account_id and current and current != self.account_id:
            self._request("PUT", "/session", json={"accountId": self.account_id}, _retry_auth=False)
        elif not self.account_id:
            self.account_id = current
        self._store_session()

    def _store_session(self) -> None:
        if not self._cst or not self._security_token:
            return
        with _SESSION_CACHE_LOCK:
            _SESSION_CACHE[self._cache_key] = {
                "cst": self._cst,
                "token": self._security_token,
                "last_used": self._last_used,
                "account_id": self.account_id,
                "currency": self.account_currency,
            }

    def _load_cached_session(self) -> bool:
        with _SESSION_CACHE_LOCK:
            cached = dict(_SESSION_CACHE.get(self._cache_key) or {})
        if not cached or self._clock() - float(cached.get("last_used") or 0.0) > _SESSION_IDLE_SECONDS:
            return False
        self._cst, self._security_token = cached["cst"], cached["token"]
        self._last_used = float(cached["last_used"])
        self.account_id = self.account_id or str(cached.get("account_id") or "")
        self.account_currency = self.account_currency or str(cached.get("currency") or "")
        return True

    def _drop_session(self) -> None:
        with _SESSION_CACHE_LOCK:
            cached = _SESSION_CACHE.get(self._cache_key)
            if cached and cached.get("cst") == self._cst:
                _SESSION_CACHE.pop(self._cache_key, None)
        self._cst = self._security_token = ""

    def _ensure_session(self) -> None:
        if self._cst and self._security_token and self._clock() - self._last_used <= _SESSION_IDLE_SECONDS:
            return
        if not self._load_cached_session():
            self._login()

    def _request(self, method: str, path: str, *, params: Optional[dict] = None,
                 json: Optional[dict] = None, _retry_auth: bool = True) -> Any:
        with self._lock:
            self._ensure_session()
            self._throttle()
            response = self.session.request(
                method,
                f"{self.base_url}{path}",
                params=params,
                json=json,
                headers={
                    "CST": self._cst,
                    "X-SECURITY-TOKEN": self._security_token,
                    "Content-Type": "application/json",
                },
                timeout=self.timeout,
            )
            self._last_used = self._clock()
            if response.status_code in (401, 403) and _retry_auth:
                detail = self._error_detail(response)
                if any(code in detail for code in _SESSION_ERRORS) or response.status_code == 401:
                    self._drop_session()
                    return self._request(method, path, params=params, json=json, _retry_auth=False)
            if response.ok:
                self._store_session()
            if response.status_code == 429:
                raise BrokerApiError("HTTP 429: rate limit exceeded")
            if not response.ok:
                raise BrokerApiError(f"HTTP {response.status_code}: {self._error_detail(response)}")
            if not response.content:
                return {}
            try:
                return response.json()
            except ValueError as exc:
                raise BrokerApiError(f"HTTP {response.status_code}: invalid JSON response") from exc

    # ------------------------------------------------------------------
    # Session / account
    # ------------------------------------------------------------------
    def connect(self) -> bool:
        with self._lock:
            self._ensure_session()
            preferences = self._request("GET", "/accounts/preferences") or {}
            self.hedging_mode = bool(preferences.get("hedgingMode"))
            if self.hedging_mode and not _bool(self.config.allow_hedging_mode):
                raise BrokerApiError("brokerAccounts.capitalcom.hedgingModeEnabled")
            self.connected = True
            return True

    def disconnect(self) -> None:
        """Forget this instance's session locally.

        The shared server session is not logged out: other clients of the same
        credential may still use it, and Capital.com expires it after 10 idle
        minutes anyway.
        """
        self._cst = self._security_token = ""
        self.connected = False

    def get_connection_status(self) -> dict:
        return {
            "connected": self.connected,
            "account_id": self.account_id,
            "paper": self.environment == "demo",
            "environment": self.environment,
            "hedging_mode": self.hedging_mode,
            "currency": self.account_currency or None,
        }

    def get_account_summary(self, **_: Any) -> dict:
        payload = self._request("GET", "/accounts") or {}
        accounts = [row for row in payload.get("accounts") or [] if isinstance(row, dict)]
        account = next((row for row in accounts if str(row.get("accountId")) == self.account_id), None)
        if account is None:
            account = next((row for row in accounts if row.get("preferred")), accounts[0] if accounts else None)
        if account is None:
            raise BrokerApiError("brokerAccounts.brokerAccountUnavailable")
        balance = account.get("balance") or {}
        cash = _number(balance.get("balance"))
        upl = _number(balance.get("profitLoss"))
        currency = str(account.get("currency") or self.account_currency or "USD")
        self.account_currency = currency
        return {
            "account": str(account.get("accountId") or self.account_id),
            "account_name": account.get("accountName"),
            "currency": currency,
            "equity": cash + upl,
            "cash": cash,
            "deposit": _number(balance.get("deposit")),
            "unrealized_pnl": upl,
            "buying_power": _number(balance.get("available")),
            "available": _number(balance.get("available")),
            "hedging_mode": self.hedging_mode,
        }

    # ------------------------------------------------------------------
    # Symbols / instrument rules
    # ------------------------------------------------------------------
    def to_epic(self, symbol: Any) -> str:
        key = _symbol_key(symbol)
        if not key:
            raise ValueError("brokerAccounts.invalidOrder")
        return self._to_epic.get(key, key)

    def from_epic(self, epic: Any) -> str:
        value = str(epic or "").strip().upper()
        return self._from_epic.get(value, value)

    def get_market_rules(self, symbol: Any) -> dict:
        epic = self.to_epic(symbol)
        cached = self._market_rules.get(epic)
        if cached is not None:
            return cached
        payload = self._request("GET", f"/markets/{epic}") or {}
        instrument = payload.get("instrument") or {}
        rules = payload.get("dealingRules") or {}
        snapshot = payload.get("snapshot") or {}
        result = {
            "epic": epic,
            "symbol": self.from_epic(epic),
            "name": instrument.get("name"),
            "type": instrument.get("type"),
            "currency": instrument.get("currency"),
            "lot_size": _number(instrument.get("lotSize"), 1.0),
            "min_deal_size": _number((rules.get("minDealSize") or {}).get("value")),
            "max_deal_size": _number((rules.get("maxDealSize") or {}).get("value")),
            "min_size_increment": _number((rules.get("minSizeIncrement") or {}).get("value")),
            "market_status": snapshot.get("marketStatus"),
            "bid": _number(snapshot.get("bid")),
            "offer": _number(snapshot.get("offer")),
        }
        self._market_rules[epic] = result
        return result

    get_instrument_rules = get_market_rules

    def normalize_strategy_quantity(self, symbol: Any, quantity: Any) -> float:
        """Round a strategy size down to the venue increment; reject sub-minimum sizes."""
        rules = self.get_market_rules(symbol)
        value = Decimal(str(abs(float(quantity or 0.0))))
        increment = Decimal(str(rules.get("min_size_increment") or 0))
        if increment > 0:
            value = (value / increment).to_integral_value(rounding=ROUND_DOWN) * increment
        maximum = Decimal(str(rules.get("max_deal_size") or 0))
        if maximum > 0 and value > maximum:
            value = (maximum / increment).to_integral_value(rounding=ROUND_DOWN) * increment if increment > 0 else maximum
        minimum = Decimal(str(rules.get("min_deal_size") or 0))
        if value <= 0 or (minimum > 0 and value < minimum):
            raise ValueError("brokerAccounts.capitalcom.belowMinDealSize")
        return float(value)

    def get_ticker(self, symbol: Any) -> dict:
        epic = self.to_epic(symbol)
        payload = self._request("GET", f"/markets/{epic}") or {}
        snapshot = payload.get("snapshot") or {}
        bid, offer = _number(snapshot.get("bid")), _number(snapshot.get("offer"))
        last = (bid + offer) / 2 if bid and offer else bid or offer
        return {"symbol": self.from_epic(epic), "bid": bid, "ask": offer, "last": last,
                "market_status": snapshot.get("marketStatus")}

    def get_prices(self, symbol: Any, *, resolution: str, max_bars: int = 1000,
                   start: str = "", end: str = "") -> List[dict]:
        """Return historical bid/ask candles from ``GET /prices/{epic}``.

        ``start`` and ``end`` are UTC timestamps in ``YYYY-MM-DDTHH:MM:SS``
        form. Capital.com caps one response at 1000 candles.
        """
        epic = self.to_epic(symbol)
        params: Dict[str, Any] = {
            "resolution": str(resolution or "MINUTE").strip().upper(),
            "max": max(1, min(int(max_bars or 1000), 1000)),
        }
        if start:
            params["from"] = start
        if end:
            params["to"] = end
        payload = self._request("GET", f"/prices/{epic}", params=params) or {}
        rows = payload.get("prices")
        if not isinstance(rows, list):
            return []
        return [row for row in rows if isinstance(row, dict)]

    def search_markets(self, term: str) -> List[dict]:
        payload = self._request("GET", "/markets", params={"searchTerm": str(term or "").strip()}) or {}
        return [
            {
                "epic": row.get("epic"),
                "symbol": self.from_epic(row.get("epic")),
                "name": row.get("instrumentName"),
                "type": row.get("instrumentType"),
                "market_status": row.get("marketStatus"),
                "bid": row.get("bid"),
                "offer": row.get("offer"),
            }
            for row in payload.get("markets") or [] if isinstance(row, dict)
        ]

    # ------------------------------------------------------------------
    # Positions / orders
    # ------------------------------------------------------------------
    def _position_row(self, item: dict) -> dict:
        position = item.get("position") or {}
        market = item.get("market") or {}
        epic = market.get("epic") or position.get("epic")
        direction = str(position.get("direction") or "").upper()
        side = "short" if direction == "SELL" else "long"
        size = abs(_number(position.get("size")))
        current = _number(market.get("bid") if side == "long" else market.get("offer"))
        return {
            "symbol": self.from_epic(epic),
            "epic": epic,
            "name": market.get("instrumentName"),
            "instrument_type": market.get("instrumentType"),
            "side": side,
            "quantity": size,
            "qty": size,
            "avg_entry_price": _number(position.get("level")),
            "current_price": current,
            "market_value": size * current if current else None,
            "unrealized_pnl": _number(position.get("upl")),
            "currency": position.get("currency"),
            "leverage": position.get("leverage"),
            "deal_id": position.get("dealId"),
            "stop_level": position.get("stopLevel"),
            "profit_level": position.get("profitLevel"),
            "created_at": position.get("createdDateUTC") or position.get("createdDate"),
        }

    def get_positions(self, raise_on_error: bool = True, **_: Any) -> List[dict]:
        payload = self._request("GET", "/positions") or {}
        rows = payload.get("positions")
        if not isinstance(rows, list):
            raise BrokerApiError("brokerAccounts.snapshotUnavailable")
        return [self._position_row(item) for item in rows if isinstance(item, dict)]

    def _working_order_row(self, item: dict) -> dict:
        order = item.get("workingOrderData") or {}
        market = item.get("marketData") or {}
        epic = order.get("epic") or market.get("epic")
        return {
            "id": str(order.get("dealId") or ""),
            "order_id": str(order.get("dealId") or ""),
            "symbol": self.from_epic(epic),
            "epic": epic,
            "side": "sell" if str(order.get("direction") or "").upper() == "SELL" else "buy",
            "order_type": str(order.get("orderType") or "").lower(),
            "status": "submitted",
            "quantity": _number(order.get("orderSize")),
            "filled_qty": 0.0,
            "limit_price": _number(order.get("orderLevel")),
            "submitted_at": order.get("createdDateUTC") or order.get("createdDate"),
        }

    def get_orders(self, status: str = "all", limit: int = 100, symbol: str = "",
                   raise_on_error: bool = True, **_: Any) -> List[dict]:
        limit = min(max(int(limit or 100), 1), 500)
        wanted = self.from_epic(self.to_epic(symbol)) if symbol else ""
        normalized = str(status or "all").strip().lower()
        rows: List[dict] = []
        if normalized in ("open", "pending", "all"):
            payload = self._request("GET", "/workingorders") or {}
            working = payload.get("workingOrders")
            if not isinstance(working, list):
                raise BrokerApiError("brokerAccounts.snapshotUnavailable")
            rows.extend(self._working_order_row(item) for item in working if isinstance(item, dict))
        if normalized not in ("open", "pending"):
            # Capital.com has no order-history endpoint keyed by our ids; expose
            # the deals this process has confirmed so fills views stay useful.
            rows.extend(dict(row) for row in reversed(list(self._orders.values())))
        if wanted:
            rows = [row for row in rows if row.get("symbol") == wanted]
        return rows[:limit]

    def _confirm(self, deal_reference: str) -> dict:
        last_error: Optional[Exception] = None
        for attempt in range(_CONFIRM_ATTEMPTS):
            try:
                payload = self._request("GET", f"/confirms/{deal_reference}") or {}
                if payload.get("dealStatus"):
                    return payload
            except BrokerApiError as exc:
                last_error = exc
                if "HTTP 404" not in str(exc):
                    raise
            self._sleep(_CONFIRM_DELAY * (attempt + 1))
        raise BrokerApiError(f"capitalcom_confirm_unavailable:{deal_reference}:{last_error or 'pending'}")

    def _result_from_confirm(self, confirm: dict, *, deal_reference: str, side: str,
                             quantity: float, client_order_id: str) -> BrokerOrderResult:
        accepted = str(confirm.get("dealStatus") or "").upper() == "ACCEPTED"
        epic = confirm.get("epic")
        filled = abs(_number(confirm.get("size"), quantity)) if accepted else 0.0
        level = _number(confirm.get("level")) if accepted else 0.0
        reason = str(confirm.get("reason") or confirm.get("rejectReason") or "")
        raw = {
            "id": deal_reference,
            "order_id": deal_reference,
            "deal_reference": deal_reference,
            "deal_id": confirm.get("dealId"),
            "client_order_id": client_order_id,
            "symbol": self.from_epic(epic),
            "epic": epic,
            "side": side,
            "order_type": "market",
            "status": "filled" if accepted else "rejected",
            "deal_status": confirm.get("dealStatus"),
            "position_status": confirm.get("status"),
            "quantity": quantity,
            "filled_qty": filled,
            "filled_avg_price": level,
            "affected_deals": confirm.get("affectedDeals") or [],
            "stop_level": confirm.get("stopLevel"),
            "profit_level": confirm.get("profitLevel"),
            "reason": reason or None,
            # Capital.com charges spreads/overnight funding instead of commissions.
            "commission": 0.0,
            "commission_ccy": self.account_currency or "",
            "fee_breakdown": {},
            "fee_status": "actual_zero" if accepted else "pending",
            "filled_at": confirm.get("dateUTC") or confirm.get("date"),
        }
        self._orders[deal_reference] = raw
        if client_order_id:
            self._client_orders[client_order_id] = deal_reference
        if len(self._orders) > 500:
            oldest = next(iter(self._orders))
            self._orders.pop(oldest, None)
        if not accepted:
            return BrokerOrderResult(False, order_id=deal_reference, status="rejected",
                                     message=f"capitalcom rejected: {reason or 'deal rejected'}", raw=raw)
        return BrokerOrderResult(True, order_id=deal_reference, filled=filled, avg_price=level,
                                 status="filled", message="brokerAccounts.orderPlaced", raw=raw)

    def place_market_order(self, *, symbol: str, side: str, quantity: float = 0.0, size: float = 0.0,
                           market_type: str = "Forex", client_order_id: str = "",
                           stop_loss_price: float = 0.0, take_profit_price: float = 0.0,
                           sl_price: float = 0.0, tp_price: float = 0.0,
                           trailing_stop_pct: float = 0.0, **_: Any) -> BrokerOrderResult:
        action = str(side or "").strip().lower()
        if action not in ("buy", "sell"):
            raise ValueError("brokerAccounts.invalidOrder")
        amount = abs(float(quantity or size or 0.0))
        if amount <= 0:
            raise ValueError("brokerAccounts.invalidOrder")
        if float(trailing_stop_pct or 0.0) > 0:
            raise ValueError("quickTrade.protection.unsupported")
        epic = self.to_epic(symbol)
        body: Dict[str, Any] = {
            "epic": epic,
            "direction": "BUY" if action == "buy" else "SELL",
            "size": amount,
            "guaranteedStop": False,
        }
        stop = float(stop_loss_price or sl_price or 0.0)
        take = float(take_profit_price or tp_price or 0.0)
        if stop > 0:
            body["stopLevel"] = stop
        if take > 0:
            body["profitLevel"] = take
        client_order_id = (client_order_id or f"qd_{uuid.uuid4().hex}")[:64]
        try:
            response = self._request("POST", "/positions", json=body) or {}
        except BrokerApiError as exc:
            text = str(exc)
            if text.startswith("HTTP 4") and not text.startswith(("HTTP 401", "HTTP 403", "HTTP 408")):
                # Explicit validation rejection: nothing was accepted.
                return BrokerOrderResult(False, status="rejected", message=f"capitalcom rejected: {text}",
                                         raw={"client_order_id": client_order_id, "symbol": self.from_epic(epic)})
            raise
        deal_reference = str(response.get("dealReference") or "")
        if not deal_reference:
            raise BrokerApiError("capitalcom_submit_unknown:missing dealReference")
        self._client_orders[client_order_id] = deal_reference
        confirm = self._confirm(deal_reference)
        return self._result_from_confirm(confirm, deal_reference=deal_reference, side=action,
                                         quantity=amount, client_order_id=client_order_id)

    def place_limit_order(self, **_: Any) -> BrokerOrderResult:
        raise ValueError("brokerAccounts.unsupportedOrderType")

    def get_order_status(self, order_id: str) -> BrokerOrderResult:
        reference = str(order_id or "").strip()
        if not reference:
            raise BrokerApiError("brokerAccounts.orderUnavailable")
        cached = self._orders.get(reference) or {}
        confirm = self._confirm(reference)
        return self._result_from_confirm(
            confirm,
            deal_reference=reference,
            side=str(cached.get("side") or ("buy" if str(confirm.get("direction") or "").upper() == "BUY" else "sell")),
            quantity=_number(cached.get("quantity"), abs(_number(confirm.get("size")))),
            client_order_id=str(cached.get("client_order_id") or ""),
        )

    def get_order_status_by_client_id(self, client_order_id: str) -> BrokerOrderResult:
        reference = self._client_orders.get(str(client_order_id or ""))
        if not reference:
            # Capital.com has no client order ids; after a restart the deal has
            # to be reconciled manually against the account activity.
            raise BrokerApiError("brokerAccounts.orderUnavailable")
        return self.get_order_status(reference)

    def cancel_order(self, order_id: str, **_: Any) -> bool:
        """Market deals cannot be cancelled; only working orders are deletable."""
        deal_id = str(order_id or "").strip()
        if not deal_id or deal_id in self._orders:
            return False
        try:
            self._request("DELETE", f"/workingorders/{deal_id}")
            return True
        except BrokerApiError:
            return False

    def close_positions(self, symbol: str) -> List[BrokerOrderResult]:
        """Close every open deal for one instrument (manual flatten helper)."""
        epic = self.to_epic(symbol)
        results = []
        for row in self.get_positions():
            if row.get("epic") != epic or not row.get("deal_id"):
                continue
            response = self._request("DELETE", f"/positions/{row['deal_id']}") or {}
            reference = str(response.get("dealReference") or "")
            if not reference:
                raise BrokerApiError("capitalcom_close_unknown:missing dealReference")
            confirm = self._confirm(reference)
            results.append(self._result_from_confirm(
                confirm, deal_reference=reference,
                side="sell" if row.get("side") == "long" else "buy",
                quantity=float(row.get("quantity") or 0.0), client_order_id="",
            ))
        return results
