# Aether Quant v9 (test)

v9 is the repaired copy of Aether Quant v8.8 (from commit `8419dc0` of the v8.8 repository). It trades its own Alpaca **paper** account and keeps its own records, while v8.8 stays frozen in [MakkosHUN/autotradingbot](https://github.com/MakkosHUN/autotradingbot) until 2 January 2027.

The trading rules (engines, signals, sizes, stops and targets) are the same as v8.8. The changes fix safety, isolation and record-keeping. They do not make the bot more profitable. Whether any engine has an edge is a separate question for a backtest that runs these same rules on past data.

## What changed from v8.8

| ID | v8.8 problem | v9 behaviour |
|---|---|---|
| Isolation | — | Refuses to run unless the Alpaca account number equals `ALPACA_ACCOUNT_NUMBER`, and refuses any spreadsheet that holds v8.8 records. A new, empty spreadsheet is marked `aether-quant-v9` on the first run. |
| S2 | Admin password in the code; a Discord link could sell all crypto | Admin sign-in uses `ADMIN_PASSWORD` from Streamlit Secrets, typed in the sidebar. Discord links can no longer trade. The manual order desk is removed. Emergency controls work only on the confirmed v9 account. |
| T1 | Missing market data read as calm markets; hedge sold; earnings and spread checks passed | Missing SPY/VIX blocks new entries for every engine. The hedge is neither bought nor sold without data. Unknown earnings dates and missing crypto quotes block entries. |
| T2 | Crypto stops checked only when the bot ran | Every crypto position gets a resting GTC stop-limit order at the broker, using the same stop rule as the software check. |
| T3 | Predator skipped earnings, cooldown and correlation checks; open bids ignored by the 65% limit | Predator applies all three checks. Every engine's exposure check counts open buy orders. |
| T4 | Crypto-vs-stock correlation never compared (time zones) | Return series are compared on calendar dates. |
| T5 | Yahoo headlines of any age | Yahoo headlines get the same 24-hour rule as Alpaca's (72-hour backup). Headlines without a publish time are dropped. |
| R1 | Slippage left out market orders and compared limit fills with their own limit | Each order records the live bid/ask when sent (`Order Intents` sheet). Slippage is measured against that arrival mid; stop fills against the stop price. Column `Method` says which. |
| R2 | Duplicate near-zero crypto rows; exits logged at pre-order price | `Closed Trades` is written only from broker fills, with the exit reason taken from the order intent. |
| R3 | Predator trades credited to CORE/MOMENTUM | Every order's `client_order_id` names its engine (`v9-PREDATOR-AAPL-…`). Positions and closed trades are credited to the engine that opened them. |
| R4 | Dashboard backtest invented news scores from same-day prices | Withdrawn. |
| R5 | 95% CVaR labelled 99%; Discord showed made-up crypto stops | Label fixed; Discord shows the real broker stop. |
| A1 | Engine settings editable in the sheet without a commit | Settings are fixed in `bot.py`. The `Engine Config` sheet is a read-only copy, rewritten each run. |
| A2 | Unpinned libraries | Every package pinned: `requirements-bot.txt` (bot), `requirements.txt` (dashboard). |
| Exit codes | Broker or Google failure ended as a green run | Such runs stop before trading, post the reason to Discord and fail (red). |

Behaviour changes to be aware of:

- Positions opened by Predator are now managed by Predator's own bracket orders and the stop-ratchet safety net, not by the CORE or MOMENTUM sentiment exits.
- Settings cannot be changed from the dashboard.
- Discord messages start with `[v9 TEST]`.

## Secrets

GitHub (Settings → Secrets and variables → Actions): `APCA_API_KEY_ID`, `APCA_API_SECRET_KEY`, `ALPACA_ACCOUNT_NUMBER`, `GOOGLE_CREDENTIALS`, `GOOGLE_SHEET_ID`, `DISCORD_WEBHOOK_URL`, `DASHBOARD_URL` (optional).

Streamlit app: the same Alpaca, Google and Discord values, plus `ADMIN_PASSWORD`, and optionally `GITHUB_REPO` and `GITHUB_PAT` for the run button.

No key, password or token belongs in the code.

## Tests

```
pip install "pandas==3.1.2" "numpy==2.5.5" "pytest==8.4.2" "streamlit==1.56.0" "plotly==7.2.0"
python -m pytest -q tests
```

The tests replace Alpaca, Yahoo Finance, Google Sheets, Discord and FinBERT with fakes, so they need no keys and never trade. They also run automatically on every change (`.github/workflows/tests.yml`).

What the tests cannot show: how Alpaca, Yahoo and Google behave live (for example the exact crypto price increments), and how FinBERT scores real headlines. The first live runs on the paper account are the check for that.

## Backtest

`backtest/` replays bot.py's own decision functions on past prices and reports, per engine, whether the rules made money after costs. Start it from the **Actions** tab: **AETHER QUANT v9 BACKTEST (no trading)**, then **Run workflow**. The report appears on the run's summary page and as the downloadable `backtest-report` (report, every simulated trade, equity curves).

- **news off** (default): 5 years of stock engines on daily bars and about 2 years of crypto on hourly bars, with every FinBERT score at 0. Tests the technical rules alone. About 30 minutes.
- **news on**: 1 year, with Alpaca's historical headlines scored by the same FinBERT model. The first run can take several hours; scores are cached, so a run that stops early can simply be started again.

Covered: CORE, MOMENTUM, MEAN_REV, SMALL_CAP, COMMODITIES, DEFENSE, PREDATOR (daily) and CRYPTO (hourly), each in its own simulated $100,000 account. Not covered: DISCOVERY and TAIL_HEDGE. The report lists its other limits, the largest being that the stock lists were chosen in 2026 with hindsight.

The replay replaces only `bot.yf` with a history that is cut off at the simulated time; tests check that changing later prices never changes an earlier decision.

## Two instances: v9 lab and v10 official

| | v9 lab | v10 official |
| --- | --- | --- |
| Purpose | Research: keeps all 10 engines running to collect data | The track record shown to investors |
| Code | `bot.py` (may change) | `v10/bot.py`, frozen; see `v10/FREEZE.md` |
| Engines | All 10 | CORE and COMMODITIES, the only engines profitable in both backtests |
| Workflow | `schedule.yml` | `v10.yml` with `AQ_PROFILE=v10` |
| Secrets | `APCA_…`, `ALPACA_ACCOUNT_NUMBER`, `GOOGLE_SHEET_ID`, `DISCORD_WEBHOOK_URL` | the same names with a `V10_` prefix; `GOOGLE_CREDENTIALS` is shared |
| Records | its own spreadsheet, marker `aether-quant-v9` | its own spreadsheet, marker `aether-quant-v10` |

Both write a **Daily Performance** sheet: one row per trading day with equity, daily and cumulative return, SPY, alpha and drawdown, overwritten by each run until 16:30 New York time so the last run leaves the closing values.

A dashboard for v10 is the same `dashboard.py` with the v10 values in its Streamlit Secrets plus `INSTANCE_TAG = "aether-quant-v10"`.
