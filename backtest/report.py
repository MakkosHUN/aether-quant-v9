"""Turns the simulated trades into the backtest report (Markdown + CSV + JSON)."""
import json
import math

import numpy as np
import pandas as pd

from engine import START_EQUITY, ENGINE_ORDER

MIN_TRADES = 30


def trade_frame(books):
    rows = []
    for name in ENGINE_ORDER:
        if name not in books:
            continue
        for t in books[name].trades:
            rows.append({
                "engine": t.engine, "symbol": t.symbol,
                "entry_time": str(t.entry_time), "exit_time": str(t.exit_time),
                "qty": t.qty, "entry_px": round(t.entry_px, 6), "exit_px": round(t.exit_px, 6),
                "pnl_net": round(t.pnl_net, 2), "pnl_gross": round(t.pnl_gross, 2), "cost": round(t.cost, 2),
                "ret_net_pct": round(t.ret_net * 100, 3), "entry_reason": t.entry_reason, "exit_reason": t.exit_reason,
            })
    return pd.DataFrame(rows)


def _max_drawdown(curve):
    if not curve:
        return 0.0
    s = pd.Series(curve).sort_index()
    peak = s.cummax()
    return float((peak - s).max())


def engine_stats(book):
    tr = book.trades
    n = len(tr)
    pnl = np.array([t.pnl_net for t in tr]) if n else np.array([])
    gross = np.array([t.pnl_gross for t in tr]) if n else np.array([])
    rets = np.array([t.ret_net for t in tr]) if n else np.array([])
    wins = pnl[pnl > 0].sum() if n else 0.0
    losses = -pnl[pnl <= 0].sum() if n else 0.0
    t_stat = float(rets.mean() / rets.std(ddof=1) * math.sqrt(n)) if n >= 3 and rets.std(ddof=1) > 0 else float("nan")
    half = n // 2
    first = float(pnl[:half].sum()) if n else 0.0
    second = float(pnl[half:].sum()) if n else 0.0
    days_held = [max((pd.Timestamp(t.exit_time) - pd.Timestamp(t.entry_time)).total_seconds() / 86400, 0) for t in tr]
    s = {
        "engine": book.name,
        "trades": n,
        "signals": book.signals,
        "win_rate_pct": round(float((pnl > 0).mean() * 100), 1) if n else None,
        "avg_trade_pct": round(float(rets.mean() * 100), 3) if n else None,
        "profit_factor": round(float(wins / losses), 2) if losses > 0 else (None if not n else float("inf")),
        "net_pnl": round(float(pnl.sum()), 2),
        "gross_pnl": round(float(gross.sum()), 2),
        "costs": round(float(gross.sum() - pnl.sum()), 2),
        "return_on_100k_pct": round(float(pnl.sum()) / START_EQUITY * 100, 2),
        "max_drawdown": round(_max_drawdown(book.curve), 2),
        "t_stat": round(t_stat, 2) if not math.isnan(t_stat) else None,
        "first_half_pnl": round(first, 2),
        "second_half_pnl": round(second, 2),
        "avg_days_held": round(float(np.mean(days_held)), 1) if n else None,
        "top_blocks": sorted(book.blocks.items(), key=lambda kv: -kv[1])[:5],
    }
    s["verdict"] = verdict(s)
    return s


def verdict(s):
    if s["trades"] < MIN_TRADES:
        return f"Inconclusive: {s['trades']} trades (needs {MIN_TRADES}+)"
    t = s["t_stat"] or 0.0
    if s["net_pnl"] > 0 and t >= 2.0 and s["first_half_pnl"] > 0 and s["second_half_pnl"] > 0:
        return "Possible edge: profitable, statistically strong, both halves positive"
    if s["net_pnl"] > 0:
        return "No proven edge: profitable but could be luck"
    return "No edge: lost money after costs"


def spy_return(hist, start, end):
    spy = hist.daily.get("SPY")
    if spy is None:
        return None
    idx = spy.index.tz_convert("America/New_York").tz_localize(None)
    s = spy["Close"][(idx >= pd.Timestamp(start)) & (idx <= pd.Timestamp(end))]
    if len(s) < 2:
        return None
    return round((float(s.iloc[-1]) / float(s.iloc[0]) - 1) * 100, 2)


def _fmt(v, suffix=""):
    if v is None:
        return "–"
    if isinstance(v, float) and math.isinf(v):
        return "∞"
    if isinstance(v, float):
        return f"{v:,.2f}{suffix}"
    return f"{v}{suffix}"


def write_report(books, meta, hist, out_dir):
    stats = [engine_stats(books[e]) for e in ENGINE_ORDER if e in books]
    trades = trade_frame(books)
    trades.to_csv(f"{out_dir}/trades.csv", index=False)

    curves = pd.DataFrame({e: pd.Series(books[e].curve) for e in books}).sort_index().ffill()
    curves.to_csv(f"{out_dir}/equity_curves.csv")
    with open(f"{out_dir}/summary.json", "w") as f:
        json.dump({"meta": meta, "engines": stats}, f, indent=2, default=str)

    spy = spy_return(hist, meta["stock_start"], meta["end"])
    lines = [
        "# Aether Quant v9 backtest",
        "",
        f"Run {meta['run_at']} on bot.py from this repository. "
        f"Stock engines {meta['stock_start']} to {meta['end']} on daily bars; "
        f"crypto {meta.get('crypto_start', '–')} to {meta['end']} on hourly bars. "
        f"Each engine trades its own simulated $100,000 account within its capital cap.",
        "",
        f"**News:** {meta['news']}. **SPY over the stock period:** {_fmt(spy, '%')}.",
        "",
    ]
    if meta.get("warnings"):
        lines += ["**Warnings:**", ""] + [f"- {w}" for w in meta["warnings"]] + [""]
    lines += [
        "## Results by engine",
        "",
        "| Engine | Trades | Win rate | Avg trade | Profit factor | Net P/L | Costs | Max drawdown | t-stat | 1st / 2nd half | Verdict |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for s in stats:
        lines.append(
            f"| {s['engine']} | {s['trades']} | {_fmt(s['win_rate_pct'], '%')} | {_fmt(s['avg_trade_pct'], '%')} | "
            f"{_fmt(s['profit_factor'])} | ${s['net_pnl']:,.0f} | ${s['costs']:,.0f} | ${s['max_drawdown']:,.0f} | "
            f"{_fmt(s['t_stat'])} | ${s['first_half_pnl']:,.0f} / ${s['second_half_pnl']:,.0f} | {s['verdict']} |")
    total = sum(s["net_pnl"] for s in stats)
    lines += [
        "",
        f"All covered engines together: **${total:,.0f}** net "
        f"({total / START_EQUITY * 100:+.2f}% of $100,000), ignoring the live 65% total-exposure limit.",
        "",
        "## How to read this",
        "",
        "- **t-stat** measures how unlikely the average trade result is to be luck. About 2 or more is the usual bar.",
        "- **1st / 2nd half** splits the trades in time. An engine with a real edge should make money in both.",
        f"- **Verdict** needs at least {MIN_TRADES} trades. \"Possible edge\" is a reason for a frozen forward test, not proof.",
        "",
        "## Main blockers per engine",
        "",
    ]
    for s in stats:
        blk = ", ".join(f"{k} ({v})" for k, v in s["top_blocks"]) or "none"
        lines.append(f"- **{s['engine']}**: {s['signals']} buy signals; most often blocked by {blk}.")
    lines += [
        "",
        "## What this backtest cannot show",
        "",
        "- **Hindsight in the stock lists.** The pools were picked in 2026, partly because those stocks had done well. "
        "This flatters MOMENTUM and SMALL_CAP most.",
        "- **Daily bars for stocks.** The live bot scans every 30 minutes; here each engine decides once a day near "
        "the close and trades at the close price plus costs. Stops and targets are checked against each day's high "
        "and low; when both are touched the stop is assumed first.",
        "- **Two-scan check.** " + ("The live check that a stock signal holds over two 30-minute scans is assumed "
        "passed when the daily signal fires (closer to live, slightly generous)." if meta.get("two_scan", "same-day") == "same-day"
        else "Stock signals must appear on two consecutive days (stricter than live).") + " Crypto uses two hourly scans.",
        "- **No order-book or options data.** Order-book imbalance is 0 and the gamma (GEX) gate is off; only the SPY "
        "and VIX parts of the market gate apply.",
        "- **News** is Alpaca's archive only (Yahoo keeps none), and live Yahoo headlines can change scores.",
        "- **Engines are separate.** Live engines share one account, the 65% exposure limit, cross-engine correlation "
        "checks and the daily loss breaker. DISCOVERY and TAIL_HEDGE are not tested.",
        f"- **Costs per side:** {meta['costs']}.",
    ]
    if meta.get("earnings_missing"):
        lines.append(f"- **Earnings dates** were unavailable for {meta['earnings_missing']}; the earnings block was not applied to them.")
    text = "\n".join(lines) + "\n"
    with open(f"{out_dir}/backtest_report.md", "w") as f:
        f.write(text)
    return text, stats
