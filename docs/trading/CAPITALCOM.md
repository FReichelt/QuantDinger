# Capital.com CFD adapter

Status: **experimental, backend only.** Contract-tested against recorded API shapes, not yet accepted against a live Capital.com account. Run it on a **demo** account first.

Capital.com is a pure CFD broker with a public REST API (<https://open-api.capital.com/>). This adapter lets QuantDinger strategies, bots and the broker-account API trade the **Forex** market (FX pairs, gold and silver) as CFDs, **long and short**.

## What is supported

| Area | Support |
|---|---|
| Market category | `Forex` (market type `spot`). Symbols come from the existing Forex catalog, e.g. `EURUSD`, `GBPJPY`, `XAUUSD`. |
| Directions | `open_long`, `add_long`, `close_long`, `reduce_long`, `open_short`, `add_short`, `close_short`, `reduce_short`, including stop/profit/trailing close signals |
| Order types | Market orders (`POST /positions`), verified with `GET /confirms/{dealReference}` |
| Native protection | Optional `stopLevel` / `profitLevel` on the opening deal (opt-in, see below). No trailing stops. |
| Bots | `trend` and `dca` on Forex |
| Environments | `demo` (`demo-api-capital.backend-capital.com`) and `live` (`api-capital.backend-capital.com`) |
| Market data | Unchanged: Forex K-lines/quotes still come from Twelve Data / Tiingo / yfinance. Broker prices include spread and may differ slightly. |

Not supported yet: limit/stop working orders, index/commodity/share CFDs (they need their own market category and price source), UI forms (the QuantDinger-Vue frontend does not know this broker yet), automatic reconciliation of ambiguous submissions after a process restart.

## Requirements on the Capital.com account

1. **Hedging mode must be OFF** (netting). QuantDinger keeps one netted long/short ledger per symbol. With hedging off, a SELL against an open BUY reduces or closes it, which is what the strategy ledger expects. `connect()` refuses an account with hedging mode on (`brokerAccounts.capitalcom.hedgingModeEnabled`). Change it in the Capital.com platform settings; the adapter never changes account settings itself.
2. Create an API key in the Capital.com web platform (Settings → API integrations). This requires 2FA. You set a **custom API key password** when creating the key; that password, not your login password, is used below.
3. Capital.com tokens expire after 10 minutes without use; the adapter re-authenticates automatically. Login is limited to 1 request per second and 20 per 5 minutes per API key.

## Connect an account

There is no web form yet, so use the broker-account API. Get a QuantDinger JWT from `POST /api/auth/login` (`data.token`), then:

```bash
curl -X POST http://localhost:5000/api/capitalcom/connect \
  -H "Authorization: Bearer $QD_TOKEN" -H "Content-Type: application/json" \
  -d '{
        "name": "Capital.com Demo",
        "environment": "demo",
        "apiKey": "<capital.com api key>",
        "identifier": "<capital.com login e-mail>",
        "password": "<api key custom password>",
        "accountId": "",
        "symbolMap": {"XAUUSD": "GOLD", "XAGUSD": "SILVER"},
        "nativeCfdProtection": false
      }'
```

The response contains `credential_id`. Credentials are stored encrypted in `qd_exchange_credentials` like every other broker.

- `accountId` (optional): Capital.com sub-account to switch to after login. Empty uses the account that is active after login.
- `symbolMap` (optional): QuantDinger symbol → Capital.com epic. Defaults: `XAUUSD → GOLD`, `XAGUSD → SILVER`; every other symbol is sent unchanged (`EURUSD` → `EURUSD`). Find epics with `GET /api/capitalcom/markets?search=gold`.
- `nativeCfdProtection` (optional, default `false`): when `true`, strategy stop-loss/take-profit prices are attached to the opening deal as broker-side `stopLevel`/`profitLevel`. A broker-side stop can close the position without a QuantDinger signal; the position sync then has to reconcile the ledger. Leave it off unless you want that.

If `ENABLED_TRADING_VENUES` is set in your `.env`, add `capitalcom` to it.

### Other endpoints

All generic broker-account routes work with `capitalcom`:

| Route | Purpose |
|---|---|
| `GET /api/capitalcom/accounts` / `status` | Saved credentials, connection state, hedging mode |
| `GET /api/capitalcom/account` | Balance, equity (balance + open P/L), available margin |
| `GET /api/capitalcom/positions` | Open deals, mapped back to QuantDinger symbols (`GOLD` → `XAUUSD`) |
| `GET /api/capitalcom/orders` | Working orders plus deals confirmed by this process |
| `POST /api/capitalcom/order` | Manual market order: `{"symbol":"EURUSD","side":"sell","quantity":1000,"orderType":"market","sl_price":1.11}` |
| `GET /api/capitalcom/markets?search=` | Epic search (Capital.com-specific) |
| `POST /api/capitalcom/close-position` | Close every open deal of one symbol: `{"symbol":"XAUUSD"}` (Capital.com-specific) |

## Strategies

Create the strategy with market category `Forex`, market type `spot` and the Capital.com credential. Long-only, short-only and both directions are allowed. The shared broker execution path then:

1. takes the account lock and refuses to submit while another order for the same symbol is in flight;
2. checks netted account inventory: an entry is blocked while the account holds the opposite side (`positionOwnership.oppositeInventory`); an exit is capped to what this strategy owns;
3. rounds the size **down** to the instrument's `minSizeIncrement` and rejects sizes below `minDealSize` (`brokerAccounts.capitalcom.belowMinDealSize`);
4. submits a market deal and confirms it; the fill price is the confirm `level`, the fill size the confirm `size`.

Sizes are in Capital.com units: base-currency units for FX (`EURUSD` 1000 = 1,000 EUR), troy ounces for gold. The strategy's notional sizing does not apply CFD leverage, so positions are sized as if fully funded. Margin requirements are lower; losses are not.

## Failure handling

| Situation | Outcome |
|---|---|
| HTTP 4xx on submit (validation, unknown epic) | Explicit rejection, nothing accepted |
| Confirm `REJECTED` (e.g. market closed, insufficient funds) | Rejection with the broker reason |
| HTTP 429 | Rate-limit error, eligible for QuantDinger's safe retry |
| Timeout / HTTP 5xx / missing confirm | Ambiguous: the order is marked submit-unknown. Capital.com has no client order ids, so after a restart check the account activity in the Capital.com platform and reconcile manually. |
| Session expired | Re-login and one retry |
| A working order (placed manually in the Capital.com platform) exists for the symbol | Strategy orders for that symbol are deferred (`positionOwnership.ordersPending`) until it is gone |

Session tokens are shared between all client instances of one credential inside a backend process, because QuantDinger creates a client per order and per position sync while Capital.com allows only 20 logins per 5 minutes per API key.

Commissions are reported as zero (`fee_status=actual_zero`); Capital.com earns the spread and charges overnight funding, which QuantDinger does not import.

## Risk note

CFDs are leveraged products. Under ESMA rules retail leverage is capped (1:30 major FX, 1:20 gold), there is negative-balance protection, and most retail CFD accounts lose money. Run strategies on the demo environment for several weeks before going live, keep position limits small and monitor the worker logs.

## Implementation map

- `app/services/openapi_brokers/capitalcom.py`: REST client (session, rate limiting, positions, market deals, confirms, dealing rules, symbol mapping)
- `app/services/live_trading/factory.py`: `create_capitalcom_client`
- `app/services/broker_market_policy.py`: `capitalcom → Forex/spot`, not long-only; Forex added to live markets and `trend`/`dca` bots
- `app/routes/openapi_brokers.py`: credential schema and the two Capital.com-specific routes
- Shared execution, ownership, position sync and fill sync include `capitalcom` next to the other REST brokers
- Tests: `tests/test_capitalcom_broker.py`
