"""Offline tests for backtest/: synthetic prices, fake FinBERT, no network."""
import os
import sys
from datetime import datetime, timedelta
from types import SimpleNamespace as NS

import numpy as np
import pandas as pd
import pytest

from conftest import ROOT

sys.path.insert(0, str(ROOT / "backtest"))
import engine as E  # noqa: E402
import report as R  # noqa: E402


def _walk(n, start_px, drift, vol, seed, index):
    rng = np.random.default_rng(seed)
    rets = rng.normal(drift, vol, n)
    close = start_px * np.exp(np.cumsum(rets))
    open_ = np.concatenate([[start_px], close[:-1]]) * (1 + rng.normal(0, vol / 4, n))
    hi = np.maximum(open_, close) * (1 + np.abs(rng.normal(0, vol / 2, n)))
    lo = np.minimum(open_, close) * (1 - np.abs(rng.normal(0, vol / 2, n)))
    vol_ = rng.integers(1_000_000, 3_000_000, n).astype(float)
    return pd.DataFrame({"Open": open_, "High": hi, "Low": lo, "Close": close, "Volume": vol_}, index=index)


def make_data(bot, n_days=420, crypto_days=45, seed=7):
    days = pd.bdate_range("2025-01-02", periods=n_days, tz="America/New_York")
    daily = {}
    syms = (bot.CORE_POOL + bot.MOMENTUM_POOL + bot.MEAN_REV_POOL + bot.SMALL_CAP_POOL
            + bot.COMMODITY_POOL + bot.DEFENSE_POOL + ["SPY"])
    for i, s in enumerate(syms):
        drift = 0.0012 if i % 3 else -0.0004
        daily[s] = _walk(n_days, 50 + i, drift, 0.018, seed + i, days)
    vix = _walk(n_days, 16, 0.0, 0.03, seed + 999, days)
    daily["^VIX"] = vix.clip(upper=26)
    hours = pd.date_range(days[-1].tz_convert("UTC") - pd.Timedelta(days=crypto_days), periods=24 * crypto_days, freq="h")
    hourly = {bot.to_yf_symbol(p): _walk(len(hours), 100 + 7 * i, 0.0004, 0.008, seed + 500 + i, hours)
              for i, p in enumerate(bot.CRYPTO_POOL)}
    return daily, hourly, days


@pytest.fixture
def sim(bot, monkeypatch):
    monkeypatch.setattr(bot, "yf", bot.yf)          # restored after the test
    daily, hourly, days = make_data(bot)
    return NS(bot=bot, daily=daily, hourly=hourly, days=days)


def _run(sim, daily=None, hourly=None, engines=None, start_offset=300, end=None, news=None):
    hist = E.HistoricalYF(daily or sim.daily, hourly if hourly is not None else sim.hourly)
    start = sim.days[start_offset].tz_localize(None)
    end = end or sim.days[-1].tz_localize(None)
    bt = E.Backtest(sim.bot, hist, start, end, news=news, earnings={}, engines=engines)
    bt.run()
    return bt, hist


# ---------------------------------------------------------------- end to end
def test_full_replay_runs_and_trades(sim, tmp_path):
    bt, hist = _run(sim)
    total = {e: len(b.trades) for e, b in bt.books.items()}
    assert sum(total.values()) > 0, total
    assert total["CRYPTO"] >= 0
    for b in bt.books.values():
        assert not b.positions                       # everything closed at the end
        for t in b.trades:
            assert t.exit_time >= t.entry_time
            assert t.cost >= 0
    meta = {"run_at": "test", "stock_start": str(sim.days[300].date()), "end": str(sim.days[-1].date()),
            "crypto_start": "x", "news": "off", "costs": "test", "warnings": [], "earnings_missing": ""}
    text, stats = R.write_report(bt.books, meta, hist, str(tmp_path))
    assert "Results by engine" in text and (tmp_path / "trades.csv").exists()
    assert {s["engine"] for s in stats} == set(E.ENGINE_ORDER)


def test_no_lookahead(sim):
    """Changing prices after a cut-off date must not change any decision made before it."""
    cut = sim.days[360]
    future = {}
    for s, df in sim.daily.items():
        df2 = df.copy()
        mask = df2.index > cut
        rng = np.random.default_rng(abs(hash(s)) % 2**32)
        df2.loc[mask, ["Open", "High", "Low", "Close"]] *= rng.uniform(0.6, 1.4)
        future[s] = df2
    engines = ["CORE", "MOMENTUM", "MEAN_REV", "PREDATOR"]
    a, _ = _run(sim, engines=engines)
    b, _ = _run(sim, daily=future, hourly={}, engines=engines)

    def before(bt):
        out = []
        for e, book in bt.books.items():
            for t in book.trades:
                out.append(("entry", e, t.symbol, str(t.entry_time), round(t.entry_px, 6)) if t.entry_time <= cut else None)
                if t.exit_time <= cut:
                    out.append(("exit", e, t.symbol, str(t.exit_time), round(t.exit_px, 6)))
        return sorted(x for x in out if x)
    assert before(a) == before(b)
    assert before(a), "expected some activity before the cut-off"


def test_crypto_no_lookahead(sim):
    hours = sim.hourly["BTC-USD"].index
    cut = hours[len(hours) // 2]
    future = {}
    for s, df in sim.hourly.items():
        df2 = df.copy()
        df2.loc[df2.index > cut, ["Open", "High", "Low", "Close"]] *= 1.3
        future[s] = df2
    start_day = sim.days[300]
    a, _ = _run(sim, engines=["CRYPTO"])
    b, _ = _run(sim, hourly=future, engines=["CRYPTO"])
    ea = sorted((t.symbol, str(t.entry_time)) for t in a.books["CRYPTO"].trades if t.entry_time <= cut)
    eb = sorted((t.symbol, str(t.entry_time)) for t in b.books["CRYPTO"].trades if t.entry_time <= cut)
    assert ea == eb


# ---------------------------------------------------------------- pieces
def test_historical_yf_never_serves_future_rows(sim):
    hist = E.HistoricalYF(sim.daily, sim.hourly)
    hist.now = pd.Timestamp(datetime(2025, 6, 2, 16, 0), tz=E.NY)
    df = hist.Ticker("AAPL").history(period="1y", interval="1d")
    assert df.index.max() <= hist.now
    assert df.index.min() > hist.now - pd.Timedelta(days=367)
    h = hist.Ticker("BTC-USD").history(period="1mo", interval="1h")
    assert h.empty or h.index.max() <= hist.now
    with pytest.raises(RuntimeError):
        hist.Ticker("SPY").options


def test_bracket_stop_first_and_gaps():
    book = E.EngineBook("CORE", 0.0)
    when = pd.Timestamp("2025-03-03", tz=E.NY)
    book.open("A", 10, 100.0, when, stop=95.0, target=110.0, reason="t")
    E._bracket_exit(book, "A", {"Open": 100, "High": 111, "Low": 94, "Close": 100}, when)
    assert book.trades[-1].exit_reason == "Stop" and book.trades[-1].exit_px == 95.0
    book.open("B", 10, 100.0, when, stop=95.0, target=110.0, reason="t")
    E._bracket_exit(book, "B", {"Open": 90, "High": 91, "Low": 89, "Close": 90}, when)
    assert book.trades[-1].exit_reason == "Stop (gap)" and book.trades[-1].exit_px == 90.0
    book.open("C", 10, 100.0, when, stop=95.0, target=110.0, reason="t")
    E._bracket_exit(book, "C", {"Open": 112, "High": 113, "Low": 111, "Close": 112}, when)
    assert book.trades[-1].exit_reason == "Target (gap)" and book.trades[-1].exit_px == 112.0


def test_costs_are_charged_both_ways():
    book = E.EngineBook("CRYPTO", 30.0)
    t = pd.Timestamp("2025-03-03", tz="UTC")
    book.open("BTC/USD", 1.0, 100.0, t, 90.0, None, "x")
    book.close("BTC/USD", 100.0, t, "flat")
    tr = book.trades[0]
    assert tr.pnl_gross == pytest.approx(0.0) and tr.pnl_net == pytest.approx(-0.6, abs=0.01)


def test_ratchet_matches_live_stages():
    assert E._ratchet_stop(100, 101, 95, 2, 0.02) == (95, None)
    assert E._ratchet_stop(100, 102.5, 95, 2, 0.02)[0] == 100.2
    assert E._ratchet_stop(100, 104.5, 95, 2, 0.02)[0] == 102.0
    assert E._ratchet_stop(100, 110, 95, 2, 0.02)[0] == round(max(103.5, 110 - 2.4), 2)


def test_news_selection_mirrors_live_rules():
    now = pd.Timestamp("2025-05-05 15:45", tz=E.NY)
    ns = lambda hours: int((now - pd.Timedelta(hours=hours)).tz_convert("UTC").value)
    rows = [(ns(80), "Too old to count at all, more than 72 hours"),
            (ns(30), "Backup headline from yesterday afternoon"),
            (ns(2), "Fresh headline about strong quarterly results"),
            (ns(1), "Fresh headline about strong quarterly results")]
    news = E.HistoricalNews({"AAPL": sorted(rows)}, {})
    assert news.headlines("AAPL", now) == ["Fresh headline about strong quarterly results"]
    news2 = E.HistoricalNews({"AAPL": sorted(rows[:2])}, {})
    assert news2.headlines("AAPL", now) == ["Backup headline from yesterday afternoon"]
    many = sorted((ns(0.1 * i + 0.01), f"Headline number {i:02d} for testing") for i in range(30))
    assert len(E.HistoricalNews({"BTCUSD": many}, {}).headlines("BTC/USD", now)) == 15
    later_only = [(ns(-1), "Published after the decision, must be ignored")]
    assert E.HistoricalNews({"AAPL": later_only}, {}).headlines("AAPL", now) == []


def test_headline_scoring_equals_live_formula(bot, monkeypatch):
    outputs = {
        "Company beats expectations and raises guidance": [{"label": "positive", "score": 0.9}, {"label": "negative", "score": 0.05}, {"label": "neutral", "score": 0.05}],
        "Company files routine quarterly report today": [{"label": "positive", "score": 0.1}, {"label": "negative", "score": 0.05}, {"label": "neutral", "score": 0.85}],
        "Regulator opens probe into accounting practices": [{"label": "positive", "score": 0.02}, {"label": "negative", "score": 0.9}, {"label": "neutral", "score": 0.08}],
    }
    monkeypatch.setattr(bot, "finbert", lambda texts, **k: [outputs[t] for t in texts])
    heads = list(outputs)
    live = bot.get_finbert_sentiment(heads)
    scores = {h: E.weighted_headline_score(outputs[h]) for h in heads}
    now = pd.Timestamp("2025-05-05 15:45", tz=E.NY)
    rows = sorted((int((now - pd.Timedelta(hours=i + 1)).tz_convert("UTC").value), h) for i, h in enumerate(heads))
    assert E.HistoricalNews({"AAPL": rows}, scores).score("AAPL", now) == live


def test_verdicts():
    base = {"trades": 50, "t_stat": 2.5, "net_pnl": 1000, "first_half_pnl": 400, "second_half_pnl": 600}
    assert R.verdict(base).startswith("Possible edge")
    assert R.verdict({**base, "second_half_pnl": -10}).startswith("No proven edge")
    assert R.verdict({**base, "net_pnl": -5}).startswith("No edge")
    assert R.verdict({**base, "trades": 12}).startswith("Inconclusive")


def test_needed_headlines_only_newest_15(monkeypatch):
    import data as D
    rows = [(i, f"Headline number {i:03d} long enough") for i in range(100)]
    need = D.needed_headlines({"AAPL": rows}, [49])
    assert need == {f"Headline number {i:03d} long enough" for i in range(35, 50)}
