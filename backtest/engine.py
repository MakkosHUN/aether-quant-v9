"""Aether Quant v9 backtest engine.

Replays bot.py's own decision functions on historical prices. The functions are
called unchanged; only bot.yf (Yahoo Finance) is replaced by HistoricalYF, which
serves each request from stored history cut off at the simulated time, so no
decision can see the future.

Engines covered: CORE, MOMENTUM, MEAN_REV, SMALL_CAP, COMMODITIES, DEFENSE and
PREDATOR on daily bars, CRYPTO on hourly bars. DISCOVERY (its universe comes
from live market-wide screens and news) and TAIL_HEDGE (needs historical
options data) are not covered. Each engine trades its own simulated $100,000
account with its own capital cap, so engines can be judged separately.
"""
import bisect
import logging
import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

NY = ZoneInfo("America/New_York")
START_EQUITY = 100_000.0

# Per-side trading cost in basis points: spread + slippage (+ fees for crypto).
# Alpaca charges no stock commission; its crypto taker fee is the bulk of the 30 bps.
DEFAULT_COST_BPS = {
    "CORE": 3.0, "COMMODITIES": 3.0, "DEFENSE": 3.0, "MEAN_REV": 3.0,
    "MOMENTUM": 5.0, "PREDATOR": 3.0, "SMALL_CAP": 10.0, "CRYPTO": 30.0,
}

# Settings copied from the run_equity_tranche(...) calls in bot.run_bot().
EQUITY_ENGINE_SPECS = {
    "CORE":        dict(pool="CORE_POOL",       top_n=8, mode="core",      buy_min=0.10,  exit_max=-0.15, sl=1.5, tp=3.5, ratchet=0.020, sma200=True,  strategy="core"),
    "MOMENTUM":    dict(pool="MOMENTUM_POOL",   top_n=6, mode="momentum",  buy_min=0.05,  exit_max=-0.12, sl=1.0, tp=2.0, ratchet=0.020, sma200=False, strategy="momentum"),
    "MEAN_REV":    dict(pool="MEAN_REV_POOL",   top_n=5, mode="mean_rev",  buy_min=-0.10, exit_max=-0.30, sl=1.0, tp=1.8, ratchet=0.020, sma200=False, strategy="mean_rev"),
    "SMALL_CAP":   dict(pool="SMALL_CAP_POOL",  top_n=5, mode="small_cap", buy_min=0.10,  exit_max=-0.12, sl=1.2, tp=2.5, ratchet=0.020, sma200=False, strategy="small_cap"),
    "COMMODITIES": dict(pool="COMMODITY_POOL",  top_n=3, mode="core",      buy_min=0.05,  exit_max=-0.20, sl=1.5, tp=3.0, ratchet=0.020, sma200=True,  strategy="core"),
    "DEFENSE":     dict(pool="DEFENSE_POOL",    top_n=4, mode="core",      buy_min=0.05,  exit_max=-0.20, sl=1.5, tp=3.0, ratchet=0.020, sma200=True,  strategy="core"),
}
ENGINE_ORDER = ["CORE", "MOMENTUM", "MEAN_REV", "SMALL_CAP", "COMMODITIES", "DEFENSE", "PREDATOR", "CRYPTO"]


# =====================================================================
# Historical stand-in for yfinance
# =====================================================================
def _period_delta(period):
    p = str(period or "1y")
    if p.endswith("mo"):
        return timedelta(days=31 * int(p[:-2]))
    if p.endswith("d"):
        return timedelta(days=int(p[:-1]))
    if p.endswith("y"):
        return timedelta(days=366 * int(p[:-1]))
    return timedelta(days=366)


class _HistTicker:
    def __init__(self, hist, sym):
        self._h = hist
        self._sym = sym

    def history(self, period="1mo", interval="1d", **_):
        return self._h.window(self._sym, period, interval)

    @property
    def options(self):  # no historical options chains: the GEX sensor reports "n/a"
        raise RuntimeError("no historical options data")

    @property
    def news(self):  # Yahoo keeps no headline archive
        return []


class HistoricalYF:
    """Serves daily bars (equities, ETFs, ^VIX, crypto daily) and hourly crypto
    bars, always cut off at `now`. Keys are Yahoo symbols (BTC-USD, ^VIX)."""

    def __init__(self, daily, hourly=None):
        self.daily = {k: v.sort_index() for k, v in daily.items() if v is not None and len(v)}
        self.hourly = {k: v.sort_index() for k, v in (hourly or {}).items() if v is not None and len(v)}
        self.now = None          # pd.Timestamp (tz-aware)
        self._idx_cache = {}

    def _cut(self, df, now):
        key = id(df)
        idx = self._idx_cache.get(key)
        if idx is None:
            idx = df.index.tz_convert("UTC") if df.index.tz is not None else df.index.tz_localize("UTC")
            # Always nanoseconds: pandas may store dates in other units, which would
            # silently move the cut-off (a look-ahead leak caught by the tests).
            idx = idx.as_unit("ns").asi8
            self._idx_cache[key] = (df, idx)
        else:
            idx = idx[1]
        pos = int(np.searchsorted(idx, pd.Timestamp(now).tz_convert("UTC").as_unit("ns").value, side="right"))
        return df.iloc[:pos]

    def _crypto_daily(self, sym, period="1mo"):
        """Daily crypto bars rebuilt from hourly ones, today's bar partial, as Yahoo serves them live."""
        h = self._cut(self.hourly[sym], self.now)
        h = h[h.index > (self.now - _period_delta(period) - timedelta(days=1))]
        if h.empty:
            return h
        return h.resample("1D").agg({"Open": "first", "High": "max", "Low": "min",
                                     "Close": "last", "Volume": "sum"}).dropna(subset=["Close"])

    def window(self, sym, period="1mo", interval="1d"):
        if self.now is None:
            raise RuntimeError("HistoricalYF.now is not set")
        if interval == "1h":
            src = self.hourly.get(sym)
            if src is None:
                return pd.DataFrame()
            df = self._cut(src, self.now)
        elif sym in self.hourly and sym not in self.daily:
            df = self._crypto_daily(sym, period)
        else:
            src = self.daily.get(sym)
            if src is None:
                return pd.DataFrame()
            df = self._cut(src, self.now)
        if df.empty:
            return df
        start = self.now - _period_delta(period)
        idx = df.index.tz_convert("UTC") if df.index.tz is not None else df.index.tz_localize("UTC")
        return df[idx > start.tz_convert("UTC")]

    # --- the yfinance calls bot.py makes ---
    def Ticker(self, sym):
        return _HistTicker(self, sym)

    def download(self, tickers, period="5d", interval="1d", group_by="ticker", **_):
        tickers = [tickers] if isinstance(tickers, str) else list(tickers)
        frames = {t: self.window(t, period, interval) for t in tickers}
        frames = {t: f for t, f in frames.items() if not f.empty}
        if len(tickers) == 1:
            return next(iter(frames.values()), pd.DataFrame())
        if not frames:
            return pd.DataFrame()
        return pd.concat(frames, axis=1)


# =====================================================================
# Bookkeeping
# =====================================================================
@dataclass
class Position:
    symbol: str
    qty: float
    entry_px: float
    entry_time: pd.Timestamp
    stop: float
    target: float | None
    reason: str
    atr_entry: float = 0.0


@dataclass
class Trade:
    engine: str
    symbol: str
    entry_time: pd.Timestamp
    exit_time: pd.Timestamp
    qty: float
    entry_px: float
    exit_px: float
    cost: float
    pnl_gross: float
    pnl_net: float
    ret_net: float
    entry_reason: str
    exit_reason: str


@dataclass
class EngineBook:
    name: str
    cost_bps: float
    cash: float = START_EQUITY
    positions: dict = field(default_factory=dict)
    trades: list = field(default_factory=list)
    curve: dict = field(default_factory=dict)          # date -> equity
    last_stop_exit: dict = field(default_factory=dict) # symbol -> timestamp
    last_exit: dict = field(default_factory=dict)      # symbol -> timestamp
    score_hist: dict = field(default_factory=dict)     # symbol -> [(time, score)]
    blocks: dict = field(default_factory=dict)         # block reason -> count
    signals: int = 0

    def realized(self):
        return sum(t.pnl_net for t in self.trades)

    def equity(self):
        return START_EQUITY + self.realized()

    def invested(self, prices):
        return sum(p.qty * prices.get(s, p.entry_px) for s, p in self.positions.items())

    def block(self, why):
        self.blocks[block_label(why)] = self.blocks.get(block_label(why), 0) + 1

    def open(self, sym, qty, px_mid, when, stop, target, reason, atr=0.0):
        fill = px_mid * (1 + self.cost_bps / 1e4)
        self.positions[sym] = Position(sym, float(qty), fill, when, stop, target, reason, atr)

    def close(self, sym, px_mid, when, why, is_stop=False):
        p = self.positions.pop(sym)
        fill = px_mid * (1 - self.cost_bps / 1e4)
        gross = (px_mid - p.entry_px / (1 + self.cost_bps / 1e4)) * p.qty
        net = (fill - p.entry_px) * p.qty
        cost = gross - net
        self.trades.append(Trade(self.name, sym, p.entry_time, when, p.qty, p.entry_px, fill, cost,
                                 gross, net, (fill / p.entry_px) - 1.0, p.reason, why))
        self.last_exit[sym] = when
        if is_stop:
            self.last_stop_exit[sym] = when


def block_label(why):
    """Groups block reasons that carry numbers into one plain label."""
    w = str(why)
    for key, label in [("DATA OUTAGE", "Market gate: missing data"), ("PANIC BLOCK", "Market gate: SPY fell 1.5%+"),
                       ("NEG-GEX/VIX", "Market gate: VIX high"), ("CIRCUIT BREAKER", "Daily loss breaker"),
                       ("STAGING", "Waiting for 2nd scan"), ("EOD-WAIT", "Waiting for end of day"),
                       ("Sell-The-News", "Sell-the-news dump"), ("Fading 5D Sentiment", "Fading news sentiment"),
                       ("Weak 5D-RS", "Weaker than SPY over 5 days"), ("No 5D Pullback", "No 5-day pullback"),
                       ("Falling Knife", "Falling knife")]:
        if key in w:
            return label
    return w.split("(")[0].strip()[:40] or "other"


def _ratchet_stop(entry, price, stop, atr_val, trigger):
    """The three-stage stop ratchet used by run_equity_tranche and the OCO safety net."""
    gain = (price - entry) / entry
    if gain < trigger:
        return stop, None
    if gain >= 0.060:
        new_stop, lbl = round(max(entry * 1.035, price - 1.2 * atr_val), 2), "Stage-3"
    elif gain >= 0.040:
        new_stop, lbl = round(entry * 1.020, 2), "Stage-2"
    else:
        new_stop, lbl = round(entry * 1.002, 2), "Stage-1"
    if new_stop > stop + 0.05 and new_stop < price - 0.05:
        return new_stop, lbl
    return stop, None


def _bracket_exit(book, sym, bar, when):
    """Intrabar stop / target check on one bar. Stop first when both are touched (conservative)."""
    p = book.positions[sym]
    o, h, l = float(bar["Open"]), float(bar["High"]), float(bar["Low"])
    if o <= p.stop:
        book.close(sym, o, when, "Stop (gap)", is_stop=True)
    elif l <= p.stop:
        book.close(sym, p.stop, when, "Stop", is_stop=True)
    elif p.target is not None and o >= p.target:
        book.close(sym, o, when, "Target (gap)")
    elif p.target is not None and h >= p.target:
        book.close(sym, p.target, when, "Target")


# =====================================================================
# News
# =====================================================================
class NoNews:
    label = "none (FinBERT score 0.000 everywhere)"

    def score(self, ticker, when):
        return 0.0


class HistoricalNews:
    """Rebuilds what get_fresh_dual_news + get_finbert_sentiment would have returned.

    items: {alpaca_symbol: sorted list of (utc_ns, headline)}
    scores: {headline: weighted per-headline FinBERT score}
    The live bot reads Alpaca's 15 newest headlines, keeps those from the last 24
    hours, or up to 5 from 24-72 hours when none is fresh. Yahoo headlines are
    left out because Yahoo keeps no archive.
    """
    label = "Alpaca historical headlines scored with FinBERT"

    def __init__(self, items, scores):
        self.items = items
        self.scores = scores
        self._times = {k: [t for t, _ in v] for k, v in items.items()}

    @staticmethod
    def alpaca_symbol(ticker):
        return ticker.replace("/", "")

    def headlines(self, ticker, when):
        sym = self.alpaca_symbol(ticker)
        times = self._times.get(sym)
        if not times:
            return []
        t_ns = when.tz_convert("UTC").value
        pos = bisect.bisect_right(times, t_ns)
        newest15 = self.items[sym][max(0, pos - 15):pos][::-1]
        fresh, backup, seen = [], [], set()
        for ts, title in newest15:
            title = (title or "").strip()
            if not title or title.lower() in seen:
                continue
            age_h = (t_ns - ts) / 3.6e12
            if age_h <= 24:
                seen.add(title.lower())
                fresh.append(title)
            elif age_h <= 72:
                backup.append(title)
        return fresh if fresh else backup[:5]

    def score(self, ticker, when):
        clean = [h[:512] for h in self.headlines(ticker, when) if h and len(h.strip()) > 10]
        vals = [self.scores[h] for h in clean if h in self.scores]
        return round(sum(vals) / len(vals), 3) if vals else 0.0


def weighted_headline_score(result):
    """Same weighting as bot.get_finbert_sentiment, for one headline's FinBERT output."""
    scores = {item["label"]: item["score"] for item in result}
    net = scores.get("positive", 0.0) - scores.get("negative", 0.0)
    return net if scores.get("neutral", 0.0) < 0.80 else net * 0.2


# =====================================================================
# Simulation
# =====================================================================
class Backtest:
    def __init__(self, bot, hist, start, end, news=None, earnings=None, cost_bps=None,
                 two_scan="same-day", engines=None, progress=None):
        """bot: the imported bot module. hist: HistoricalYF with all data loaded.
        earnings: {ticker: [date, ...]} or None. two_scan: 'same-day' treats the
        live 30-minute two-scan check as passed when the daily signal fires;
        'prev-day' demands the signal on two consecutive days (stricter)."""
        self.bot = bot
        self.h = hist
        self.start = pd.Timestamp(start)
        self.end = pd.Timestamp(end)
        self.news = news or NoNews()
        self.earnings = earnings or {}
        self.two_scan = two_scan
        costs = dict(DEFAULT_COST_BPS)
        costs.update(cost_bps or {})
        self.engines = [e for e in (engines or ENGINE_ORDER)]
        self.books = {e: EngineBook(e, costs[e]) for e in self.engines}
        self.cfg = bot.DEFAULT_ENGINE_CONFIG
        self.progress = progress or (lambda msg: None)
        self.notes = []
        self.earnings_missing = set()
        bot.yf = hist   # every yfinance call in bot.py now reads history

    # ---------------- helpers ----------------
    def _ytf(self, sym):
        return self.bot.to_yf_symbol(sym)

    def _bar(self, sym, when, hourly=False):
        src = (self.h.hourly if hourly else self.h.daily).get(self._ytf(sym))
        if src is None:
            return None
        try:
            return src.loc[when]
        except KeyError:
            return None

    def _earnings_near(self, ticker, day):
        b = self.bot
        if "/" in ticker or ticker in b.TAIL_HEDGE_POOL or ticker in b.MEAN_REV_POOL[:12] or ticker in b.COMMODITY_POOL:
            return False
        dates = self.earnings.get(ticker)
        if dates is None:
            self.earnings_missing.add(ticker)
            return False
        d = day.date() if hasattr(day, "date") else day
        return any(abs((e - d).days) <= 2 for e in dates)

    def _hist_entry(self, book, sym, when, days=5):
        hist = [s for t, s in book.score_hist.get(sym, []) if (when - t) <= pd.Timedelta(days=days) and t < when]
        return hist

    def _returns60(self, sym, hourly=False):
        tech = self.bot.get_technicals_and_atr(sym)
        return tech["returns_60d"] if tech else None

    # ---------------- equity engines ----------------
    def _trading_days(self):
        spy = self.h.daily["SPY"]
        days = spy.index[(spy.index.tz_convert(NY).tz_localize(None) >= self.start) &
                         (spy.index.tz_convert(NY).tz_localize(None) <= self.end)]
        return list(days)

    def _macro(self):
        ok, reason, gex, health = self.bot.check_macro_gex_and_circuit_breaker(1.0, 1.0)
        return ok, reason

    def _equity_engine_day(self, name, spec, day, ny_now, next_close, macro_ok, macro_reason, spy5):
        b, book = self.bot, self.books[name]
        pool = getattr(b, spec["pool"])
        risk = self.cfg[name]["risk_bps"]
        cap = self.cfg[name]["cap"]
        equity = book.equity()

        # 1. Broker bracket orders work during the day.
        for sym in list(book.positions):
            bar = self._bar(sym, day)
            if bar is not None:
                _bracket_exit(book, sym, bar, day)

        # 2. The scan near the close, with bot.py's own functions.
        owned = set(book.positions)
        cands = b.screen_top_candidates(pool, spec["top_n"], owned_symbols=owned, mode=spec["mode"], tranche_name=name)
        prices = {}
        pending = 0.0
        held_returns = {s: self._returns60(s) for s in book.positions}
        for t in cands:
            score = self.news.score(t, ny_now)
            tech = b.get_technicals_and_atr(t)
            arb = b.compute_arbiter_matrix(score, tech, obi_score=0.0, base_buy_min=spec["buy_min"],
                                           base_exit_max=spec["exit_max"], strategy_mode=spec["strategy"])
            hist_scores = self._hist_entry(book, t, ny_now)
            book.score_hist.setdefault(t, []).append((ny_now, score))
            if tech:
                prices[t] = tech["price"]

            if t in book.positions:
                p = book.positions[t]
                price = tech["price"] if tech else p.entry_px
                gain = (price - p.entry_px) / p.entry_px
                exit_reason = arb["arbiter_exit_reason"] if (arb["arbiter_exit_reason"] and gain > 0.025) else None
                if score <= spec["exit_max"]:
                    exit_reason = f"Bearish Sentiment ({score:+.3f})"
                if exit_reason:
                    book.close(t, price, day, exit_reason)
                elif tech:
                    atr_val = max(tech["atr14"], price * 0.01)
                    p.stop, _ = _ratchet_stop(p.entry_px, price, p.stop, atr_val, spec["ratchet"])
                continue

            if arb.get("fee_block_reason"):
                book.block("Fee Hurdle")
                continue
            if not arb["buy_signal"]:
                continue
            book.signals += 1
            macro_blocked = (not macro_ok) and not (
                (spec["strategy"] == "mean_rev" and not b.is_hard_block(macro_reason) and "PANIC BLOCK" not in macro_reason)
                or (name in ["COMMODITIES", "DEFENSE"] and not b.is_hard_block(macro_reason)))
            invested = book.invested(prices) + pending
            core_trend_fail = name == "CORE" and tech is not None and tech["ema20"] < tech["sma50"]
            general_trend_fail = (name != "CORE" and spec["strategy"] != "mean_rev" and tech is not None
                                  and tech["ema20"] < tech["sma50"] and arb["regime"] != "NEWS-90/10")
            sma200_blocked = False
            if tech is not None:
                if spec["strategy"] == "mean_rev":
                    sma200_blocked = tech["price"] < tech["sma200"] * 0.92
                elif spec["sma200"]:
                    sma200_blocked = tech["price"] < tech["sma200"]
            last_stop = book.last_stop_exit.get(t)

            if macro_blocked:
                book.block(macro_reason)
            elif invested / equity >= cap:
                book.block("Engine cap reached")
            elif not b.check_correlation_only(t, tech["returns_60d"] if tech else None, held_returns)[0]:
                book.block("High correlation")
            elif last_stop is not None and (day - last_stop) <= pd.Timedelta(days=1):
                book.block("24h Stop Cooldown")
            elif self._earnings_near(t, day):
                book.block("Earnings Shield")
            elif tech is None:
                book.block("No Tech Data")
            elif sma200_blocked:
                book.block("Below 200-SMA")
            elif core_trend_fail or general_trend_fail:
                book.block("20-EMA < 50-SMA")
            elif tech["rsi14"] > arb["rsi_max"]:
                book.block("RSI too high")
            else:
                staged_prev = True if self.two_scan == "same-day" else self._staged_yesterday(book, t, ny_now)
                hist_entry = {
                    "rolling_sent_avg": round(sum(hist_scores) / len(hist_scores), 3) if hist_scores else None,
                    "sent_samples": len(hist_scores),
                    "was_staged_prev": staged_prev,
                }
                ok, status, _ = b.evaluate_multi_timeframe_confirmation(
                    ticker=t, tranche_name=name, strategy_mode=spec["strategy"], score=score, tech=tech,
                    spy_5d_ret=spy5, hist_entry=hist_entry, ny_now=ny_now, regime_tag=arb["regime"],
                    next_close_ny=next_close)
                book.score_hist.setdefault("__staged__" + t, []).append((ny_now, 1.0))
                if not ok:
                    book.block(status)
                    continue
                price = tech["price"]
                atr = max(tech["atr14"], price * 0.01)
                qty = b.compute_atr_risk_parity_qty(equity=equity, price=price, atr=atr, sl_atr_mult=spec["sl"],
                                                    risk_bps=risk, max_notional_pct=0.040, is_crypto=False)
                if (invested + qty * price) / equity > cap + 0.04:
                    book.block("Engine cap reached")
                    continue
                stop = round(min(price - spec["sl"] * atr, price - 0.05), 2)
                target = round(max(price + round(spec["tp"] * arb["tp_adj"], 2) * atr, price + 0.05), 2)
                book.open(t, qty, price, day, stop, target, f"{arb['regime']} entry")
                pending += qty * price
                held_returns[t] = tech["returns_60d"]

    def _staged_yesterday(self, book, sym, now):
        hist = book.score_hist.get("__staged__" + sym, [])
        return any(timedelta(hours=12) <= (now - t) <= timedelta(days=4) for t, _ in hist)

    # ---------------- predator ----------------
    def _predator_day(self, day, macro_ok, bids):
        b, book = self.bot, self.books["PREDATOR"]
        risk = self.cfg["PREDATOR"]["risk_bps"]
        cap = self.cfg["PREDATOR"]["cap"]
        equity = book.equity()

        for sym in list(book.positions):
            bar = self._bar(sym, day)
            if bar is not None:
                _bracket_exit(book, sym, bar, day)
        # Resting limit bids from earlier days fill when the low reaches them.
        for sym, trap in list(bids.items()):
            bar = self._bar(sym, day)
            if bar is None:
                continue
            if float(bar["Low"]) <= trap["Predator Bid"]:
                fill = min(float(bar["Open"]), trap["Predator Bid"])
                book.open(sym, trap["Qty"], fill, day, trap["Hard Stop"], trap["Snapback TP"], f"{trap['Cluster Type']} flush trap")
                del bids[sym]
                if float(bar["Low"]) <= trap["Hard Stop"]:   # stopped the same day (conservative)
                    book.close(sym, min(trap["Hard Stop"], fill), day, "Stop (same day)", is_stop=True)

        # Stop ratchet from the OCO safety net, at the close.
        for sym, p in book.positions.items():
            bar = self._bar(sym, day)
            if bar is not None:
                tech = b.get_technicals_and_atr(sym)
                atr_val = max(tech["atr14"], float(bar["Close"]) * 0.01) if tech else float(bar["Close"]) * 0.02
                p.stop, _ = _ratchet_stop(p.entry_px, float(bar["Close"]), p.stop, atr_val, 0.020)

        if not macro_ok:
            bids.clear()
            return
        pool = b.CORE_POOL + b.MOMENTUM_POOL
        data = b.yf.download([b.to_yf_symbol(t) for t in pool], period="1y", interval="1d", group_by="ticker")
        held_returns = {s: self._returns60(s) for s in book.positions}
        committed = sum(p.qty * p.entry_px for p in book.positions.values()) + sum(t["Capital Req"] for t in bids.values())
        for t in pool:
            if committed / equity >= cap:
                break
            if t in book.positions or t in bids:
                continue
            try:
                df_t = data[b.to_yf_symbol(t)].dropna(subset=["Close"])
            except Exception:
                continue
            trap = b.map_liquidity_clusters_and_bid(t, df_t, equity, risk)
            if not trap:
                continue
            book.signals += 1
            last_stop = book.last_stop_exit.get(t)
            if self._earnings_near(t, day):
                book.block("Earnings Shield")
            elif last_stop is not None and (day - last_stop) <= pd.Timedelta(days=1):
                book.block("24h Stop Cooldown")
            elif not b.check_correlation_only(t, df_t["Close"].pct_change().dropna().tail(60), held_returns)[0]:
                book.block("High correlation")
            else:
                bids[t] = trap
                committed += trap["Capital Req"]

    # ---------------- crypto ----------------
    def _crypto_hours(self):
        btc = self.h.hourly.get("BTC-USD")
        if btc is None:
            return []
        idx = btc.index
        # One month of hourly history first, as the live bot reads period="1mo".
        start = max(pd.Timestamp(self.start, tz="UTC"), idx[0].tz_convert("UTC") + pd.Timedelta(days=35))
        end = pd.Timestamp(self.end, tz="UTC") + pd.Timedelta(days=1)
        return [t for t in idx if start <= t.tz_convert("UTC") < end]

    def _crypto_hour(self, bar_start, staged):
        b, book = self.bot, self.books["CRYPTO"]
        now = bar_start                  # this bar has just completed in the replay
        self.h.now = now + pd.Timedelta(minutes=59)
        risk = self.cfg["CRYPTO"]["risk_bps"]
        cap = self.cfg["CRYPTO"]["cap"]
        equity = book.equity()

        # Resting broker stop-limit orders (v9 T2) work inside the hour.
        for sym in list(book.positions):
            bar = self._bar(sym, bar_start, hourly=True)
            if bar is None:
                continue
            p = book.positions[sym]
            o, l = float(bar["Open"]), float(bar["Low"])
            if o <= p.stop:
                book.close(sym, o, bar_start, "Broker stop (gap)", is_stop=True)
            elif l <= p.stop:
                book.close(sym, p.stop, bar_start, "Broker stop", is_stop=True)

        btc_score = self.news.score("BTC/USD", self.h.now)
        btc_tech = b.get_technicals_and_atr("BTC/USD")
        btc_ok = not (btc_tech is not None and (btc_score <= -0.15 or (btc_tech["price"] < btc_tech["ema20"] and btc_tech["rsi14"] < 42.0)))
        owned = set(book.positions)
        alts = b.screen_top_candidates(b.CRYPTO_ALTS, top_n=4, owned_symbols=owned, mode="crypto", tranche_name="CRYPTO")
        cands = list(dict.fromkeys(b.CRYPTO_MAJORS + alts + list(owned)))
        held_returns = {s: self._returns60(s) for s in book.positions}
        prices = {}
        for pair in cands:
            score = btc_score if pair == "BTC/USD" else self.news.score(pair, self.h.now)
            tech = btc_tech if pair == "BTC/USD" else b.get_technicals_and_atr(pair)
            arb = b.compute_arbiter_matrix(score, tech, obi_score=0.0, base_buy_min=0.15, base_exit_max=-0.30, strategy_mode="crypto")
            if tech:
                prices[pair] = tech["price"]
            # Live rule: the pair's latest scan row, 5-180 minutes old, was "STAGING".
            last = staged.pop(pair, None)
            prev_staged = last is not None and pd.Timedelta(minutes=5) <= (bar_start - last) <= pd.Timedelta(minutes=180)

            if pair in book.positions:
                p = book.positions[pair]
                if tech is None:
                    continue
                price = tech["price"]
                gain = (price - p.entry_px) / p.entry_px
                sl = b.crypto_stop_pct(p.entry_px, tech["atr14"])
                tp = max(0.050, min(0.120, (4.0 * tech["atr14"] * arb["tp_adj"]) / p.entry_px))
                why = None
                if gain >= tp:
                    why = "ATR Take-Profit"
                elif gain <= sl:
                    why = "ATR Stop-Loss"
                elif arb["arbiter_exit_reason"] and gain > 0.015:
                    why = arb["arbiter_exit_reason"]
                elif score <= -0.35 and gain < 0.01:
                    why = "Bearish Crypto Catalyst"
                if why:
                    book.close(pair, price, bar_start, why, is_stop=("Stop" in why))
                continue

            if arb.get("fee_block_reason"):
                book.block("Fee Hurdle")
                continue
            if not (arb["buy_signal"] and tech is not None):
                continue
            book.signals += 1
            invested = book.invested(prices)
            last_exit = book.last_exit.get(pair)
            if not btc_ok:
                book.block("BTC Downtrend Shield")
            elif last_exit is not None and (bar_start - last_exit) <= pd.Timedelta(hours=6):
                book.block("6h Exit Cooldown")
            elif invested / equity >= cap:
                book.block("Engine cap reached")
            elif not b.check_correlation_only(pair, tech["returns_60d"], held_returns)[0]:
                book.block("High correlation")
            elif tech["price"] < tech["ema20"]:
                book.block("Below 1h 20-EMA")
            else:
                ok, status, _ = b.evaluate_multi_timeframe_confirmation(
                    ticker=pair, tranche_name="CRYPTO", strategy_mode="crypto", score=score, tech=tech,
                    spy_5d_ret=0.0, hist_entry={"was_staged_prev": prev_staged, "sent_samples": 0}, ny_now=self.h.now.tz_convert(NY),
                    regime_tag=arb["regime"])
                if not ok:
                    if "STAGING" in status:
                        staged[pair] = bar_start
                    book.block(status)
                    continue
                price = tech["price"]
                atr = max(tech["atr14"], price * 0.015)
                qty = b.compute_atr_risk_parity_qty(equity=equity, price=price, atr=atr, sl_atr_mult=2.0,
                                                    risk_bps=risk, max_notional_pct=0.030, is_crypto=True)
                stop = price * (1.0 + b.crypto_stop_pct(price, tech["atr14"]))
                book.open(pair, qty, price, bar_start, stop, None, f"{arb['regime']} entry", tech["atr14"])
                held_returns[pair] = tech["returns_60d"]

    # ---------------- run ----------------
    def run(self):
        logging.getLogger().setLevel(logging.ERROR)
        eq_engines = [e for e in self.engines if e in EQUITY_ENGINE_SPECS]
        if eq_engines or "PREDATOR" in self.engines:
            days = self._trading_days()
            bids = {}
            for i, day in enumerate(days):
                d_ny = day.tz_convert(NY)
                ny_now = pd.Timestamp(datetime(d_ny.year, d_ny.month, d_ny.day, 15, 45), tz=NY)
                next_close = pd.Timestamp(datetime(d_ny.year, d_ny.month, d_ny.day, 16, 0), tz=NY)
                self.h.now = next_close
                macro_ok, macro_reason = self._macro()
                spy5 = self.bot.get_spy_5d_return()
                for e in eq_engines:
                    self._equity_engine_day(e, EQUITY_ENGINE_SPECS[e], day, ny_now, next_close, macro_ok, macro_reason, spy5)
                if "PREDATOR" in self.engines:
                    self._predator_day(day, macro_ok, bids)
                for e in eq_engines + (["PREDATOR"] if "PREDATOR" in self.engines else []):
                    book = self.books[e]
                    mtm = sum(p.qty * float(self._bar(s, day)["Close"]) if self._bar(s, day) is not None else p.qty * p.entry_px
                              for s, p in book.positions.items())
                    cost_basis = sum(p.qty * p.entry_px for p in book.positions.values())
                    book.curve[d_ny.date()] = book.equity() + mtm - cost_basis
                if i % 20 == 0:
                    self.progress(f"stocks {d_ny.date()} ({i + 1}/{len(days)})")
            self._close_all(days[-1] if days else None, hourly=False)

        if "CRYPTO" in self.engines:
            hours = self._crypto_hours()
            staged = {}
            book = self.books["CRYPTO"]
            for i, h in enumerate(hours):
                self._crypto_hour(h, staged)
                mtm = 0.0
                for s, p in book.positions.items():
                    bar = self._bar(s, h, hourly=True)
                    mtm += p.qty * ((float(bar["Close"]) if bar is not None else p.entry_px) - p.entry_px)
                book.curve[h.tz_convert("UTC").date()] = book.equity() + mtm
                if i % 500 == 0:
                    self.progress(f"crypto {h} ({i + 1}/{len(hours)})")
            if hours:
                self.h.now = hours[-1] + pd.Timedelta(minutes=59)
                self._close_all(hours[-1], hourly=True)
        return self.books

    def _close_all(self, when, hourly):
        if when is None:
            return
        for name, book in self.books.items():
            if (name == "CRYPTO") != hourly:
                continue
            for sym in list(book.positions):
                bar = self._bar(sym, when, hourly=hourly)
                px = float(bar["Close"]) if bar is not None else book.positions[sym].entry_px
                book.close(sym, px, when, "End of test")
