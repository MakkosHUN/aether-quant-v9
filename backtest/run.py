"""Runs the Aether Quant v9 backtest. Started by .github/workflows/backtest.yml.

    python backtest/run.py --years 5 --news off
    python backtest/run.py --news on --news-years 1

It reads prices from Yahoo Finance and, with --news on, headlines from Alpaca's
news archive. It never places orders.
"""
import argparse
import os
import sys
import time
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path[:0] = [HERE, ROOT]

import pandas as pd  # noqa: E402

import data as D  # noqa: E402
from engine import (Backtest, HistoricalNews, HistoricalYF, NoNews,  # noqa: E402
                    DEFAULT_COST_BPS, ENGINE_ORDER, NY)
from report import write_report  # noqa: E402


def log(msg):
    print(f"[{datetime.now(timezone.utc):%H:%M:%S}] {msg}", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--years", type=float, default=5.0, help="stock test length without news")
    ap.add_argument("--news", choices=["off", "on"], default="off")
    ap.add_argument("--news-years", type=float, default=1.0, help="test length when news is on")
    ap.add_argument("--engines", default=",".join(ENGINE_ORDER))
    ap.add_argument("--two-scan", choices=["same-day", "prev-day"], default="same-day")
    ap.add_argument("--out", default="backtest_output")
    ap.add_argument("--news-time-budget-min", type=float, default=200.0)
    args = ap.parse_args()
    os.makedirs(args.out, exist_ok=True)
    engines = [e.strip().upper() for e in args.engines.split(",") if e.strip()]
    warnings = []

    import yfinance as yf
    log("Loading bot.py (this also loads FinBERT)")
    import bot

    end = (pd.Timestamp.now(tz=NY) - pd.Timedelta(days=1)).tz_localize(None).normalize()
    years = args.news_years if args.news == "on" else args.years
    stock_start = end - pd.Timedelta(days=int(365.25 * years))
    crypto_start = max(stock_start, end - pd.Timedelta(days=729 - 35))

    stock_pools = (bot.CORE_POOL + bot.MOMENTUM_POOL + bot.MEAN_REV_POOL + bot.SMALL_CAP_POOL
                   + bot.COMMODITY_POOL + bot.DEFENSE_POOL)
    log(f"Downloading daily prices for {len(stock_pools) + 2} symbols")
    daily = D.download_daily(yf, stock_pools + ["SPY", "^VIX"], stock_start, end)
    missing = [s for s in stock_pools if s not in daily]
    if missing:
        warnings.append(f"No price data for {', '.join(missing)}; they were skipped.")
    for s in ["SPY", "^VIX"]:
        if s not in daily:
            raise SystemExit(f"No data for {s}; cannot run the market gate.")

    hourly = {}
    if "CRYPTO" in engines:
        crypto_syms = [bot.to_yf_symbol(p) for p in bot.CRYPTO_POOL]
        log("Downloading hourly crypto prices (last 729 days)")
        hourly = D.download_hourly(yf, crypto_syms)
        lost = [s for s in crypto_syms if s not in hourly]
        if lost:
            warnings.append(f"No hourly data for {', '.join(lost)}.")

    stocks_with_earnings = [t for t in bot.CORE_POOL + bot.MOMENTUM_POOL + bot.SMALL_CAP_POOL
                            + bot.DEFENSE_POOL + bot.MEAN_REV_POOL[12:] if t in daily]
    log(f"Reading past earnings dates for {len(stocks_with_earnings)} stocks")
    earnings = D.download_earnings(yf, stocks_with_earnings)

    news = NoNews()
    news_label = "off: every FinBERT score is 0.000, so only the technical rules can trigger trades"
    if args.news == "on":
        if not (os.environ.get("APCA_API_KEY_ID") and os.environ.get("APCA_API_SECRET_KEY")):
            warnings.append("News was requested but the Alpaca keys are missing; ran without news.")
        else:
            news_syms = [s for s in stock_pools if s in daily] + [p.replace("/", "") for p in bot.CRYPTO_POOL]
            log(f"Fetching Alpaca headlines for {len(news_syms)} symbols")
            items = D.fetch_news(bot.api, news_syms, stock_start, end, log=log)
            spy_days = daily["SPY"].index[daily["SPY"].index.tz_localize(None) >= stock_start]
            times = [pd.Timestamp(datetime(d.year, d.month, d.day, 15, 45), tz=NY).tz_convert("UTC").value for d in spy_days]
            if hourly:
                h = hourly.get("BTC-USD")
                times += [t.value + int(59 * 60e9) for t in h.index if t.tz_convert("UTC") >= pd.Timestamp(crypto_start, tz="UTC")]
            need = D.needed_headlines(items, sorted(times))
            scores = D.score_headlines(bot.finbert, sorted(need), log=log, time_budget_s=args.news_time_budget_min * 60)
            scored = sum(1 for x in need if x in scores)
            if scored < len(need):
                warnings.append(f"INCOMPLETE: only {scored} of {len(need)} headlines are scored. "
                                f"Run the backtest again with the same settings to finish; the results below are not final.")
            news = HistoricalNews(items, scores)
            news_label = f"on: {news.label}, {sum(len(v) for v in items.values())} headlines read"

    hist = HistoricalYF(daily, hourly)
    bt = Backtest(bot, hist, stock_start, end, news=news, earnings=earnings, two_scan=args.two_scan,
                  engines=engines, progress=log)
    t0 = time.time()
    log(f"Replaying {', '.join(engines)} from {stock_start.date()} to {end.date()}")
    bt.run()
    log(f"Replay finished in {(time.time() - t0) / 60:.1f} min")

    meta = {
        "run_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "stock_start": str(stock_start.date()), "end": str(end.date()),
        "crypto_start": str(crypto_start.date()) if "CRYPTO" in engines else None,
        "news": news_label, "two_scan": args.two_scan, "engines": engines,
        "costs": ", ".join(f"{k} {v:g} bps" for k, v in DEFAULT_COST_BPS.items() if k in engines),
        "earnings_missing": ", ".join(sorted(set(stocks_with_earnings) - set(earnings))),
        "warnings": warnings,
    }
    text, _ = write_report(bt.books, meta, hist, args.out)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as f:
            f.write(text)
    print(text)


if __name__ == "__main__":
    main()
