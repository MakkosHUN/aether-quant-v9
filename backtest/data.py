"""Downloads for the backtest: prices (Yahoo Finance), earnings dates (Yahoo
Finance) and historical headlines (Alpaca news API, scored with FinBERT).

Runs on GitHub Actions. Nothing here places orders: the Alpaca keys are used
only to read the news archive. Results are cached in backtest_cache/ so a
rerun can skip work that is already done.
"""
import gzip
import json
import logging
import os
import time
from datetime import timedelta

import pandas as pd

from engine import weighted_headline_score

CACHE_DIR = os.environ.get("BACKTEST_CACHE", "backtest_cache")
FIELDS = ["Open", "High", "Low", "Close", "Volume"]


def _tidy(df, tz):
    if df is None or df.empty or "Close" not in df.columns:
        return None
    df = df[[c for c in FIELDS if c in df.columns]].dropna(subset=["Close"])
    if df.empty:
        return None
    idx = pd.DatetimeIndex(df.index)
    df.index = idx.tz_localize(tz) if idx.tz is None else idx.tz_convert(tz)
    return df[~df.index.duplicated(keep="last")].sort_index()


def download_daily(yf, symbols, start, end, chunk=40):
    """Daily bars from 450 days before `start` (indicator warm-up) to `end`."""
    first = (pd.Timestamp(start) - timedelta(days=450)).strftime("%Y-%m-%d")
    last = (pd.Timestamp(end) + timedelta(days=2)).strftime("%Y-%m-%d")
    out = {}
    symbols = list(dict.fromkeys(symbols))
    for i in range(0, len(symbols), chunk):
        part = symbols[i:i + chunk]
        data = yf.download(part, start=first, end=last, interval="1d", group_by="ticker",
                           auto_adjust=True, threads=True, progress=False)
        for s in part:
            try:
                df = data[s] if len(part) > 1 else data
            except KeyError:
                continue
            df = _tidy(df, "America/New_York")
            if df is not None:
                df.index = df.index.normalize()
                out[s] = df
        time.sleep(1)
    return out


def download_hourly(yf, symbols, days=729):
    """Hourly bars; Yahoo serves at most the last 730 days."""
    out = {}
    data = yf.download(list(symbols), period=f"{days}d", interval="1h", group_by="ticker",
                       auto_adjust=True, threads=True, progress=False)
    for s in symbols:
        try:
            df = data[s] if len(symbols) > 1 else data
        except KeyError:
            continue
        df = _tidy(df, "UTC")
        if df is not None:
            out[s] = df
    return out


def download_earnings(yf, tickers):
    """Past earnings dates per ticker. Tickers whose dates cannot be read are left out."""
    out = {}
    for t in tickers:
        try:
            df = yf.Ticker(t).get_earnings_dates(limit=40)
            if df is not None and len(df):
                out[t] = sorted({pd.Timestamp(x).date() for x in df.index})
        except Exception as e:
            logging.warning(f"Earnings dates unavailable for {t}: {e}")
        time.sleep(0.4)
    return out


# ---------------------------------------------------------------- news
def _cache_path(name):
    os.makedirs(CACHE_DIR, exist_ok=True)
    return os.path.join(CACHE_DIR, name)


def _load_json(name, default):
    p = _cache_path(name)
    if os.path.exists(p):
        with gzip.open(p, "rt", encoding="utf-8") as f:
            return json.load(f)
    return default


def _save_json(name, obj):
    with gzip.open(_cache_path(name), "wt", encoding="utf-8") as f:
        json.dump(obj, f)


def fetch_news(api, symbols, start, end, log=print):
    """{alpaca_symbol: sorted [(utc_ns, headline)]} for [start - 4 days, end]."""
    first = (pd.Timestamp(start) - timedelta(days=4)).strftime("%Y-%m-%dT00:00:00Z")
    last = (pd.Timestamp(end) + timedelta(days=1)).strftime("%Y-%m-%dT00:00:00Z")
    cache = _load_json("news_items.json.gz", {})
    key = f"{first}|{last}"
    out = {}
    for n, sym in enumerate(symbols):
        ck = f"{sym}|{key}"
        if ck in cache:
            out[sym] = [tuple(x) for x in cache[ck]]
            continue
        items = []
        for attempt in range(4):
            try:
                items = []
                for raw in api.get_news_iter(symbol=[sym], start=first, end=last, limit=10_000_000, raw=True):
                    ts = pd.Timestamp(raw.get("created_at")).tz_convert("UTC").value
                    items.append((int(ts), str(raw.get("headline") or "")))
                break
            except Exception as e:
                log(f"news {sym}: {type(e).__name__}, retrying")
                time.sleep(10 * (attempt + 1))
        items.sort()
        out[sym] = items
        cache[ck] = items
        if n % 10 == 9:
            _save_json("news_items.json.gz", cache)
            log(f"news fetched for {n + 1}/{len(symbols)} symbols")
    _save_json("news_items.json.gz", cache)
    return out


def needed_headlines(items, decision_times):
    """Only headlines that can be among the 15 newest at some decision time need scoring."""
    import bisect
    need = set()
    for sym, rows in items.items():
        times = [t for t, _ in rows]
        for t in decision_times:
            pos = bisect.bisect_right(times, t)
            for _, h in rows[max(0, pos - 15):pos]:
                h = (h or "").strip()
                if len(h) > 10:
                    need.add(h[:512])
    return need


def score_headlines(finbert, headlines, log=print, batch=64, time_budget_s=None):
    """Per-headline weighted FinBERT scores, cached across runs."""
    cache = _load_json("finbert_scores.json.gz", {})
    todo = [h for h in headlines if h not in cache]
    log(f"FinBERT: {len(headlines)} headlines needed, {len(todo)} not yet scored")
    t0 = time.time()
    for i in range(0, len(todo), batch):
        part = todo[i:i + batch]
        for h, res in zip(part, finbert(part, batch_size=batch, truncation=True)):
            cache[h] = round(weighted_headline_score(res), 4)
        if (i // batch) % 50 == 49:
            _save_json("finbert_scores.json.gz", cache)
            rate = (i + len(part)) / max(1.0, time.time() - t0)
            log(f"FinBERT: {i + len(part)}/{len(todo)} scored ({rate:.0f}/s)")
        if time_budget_s and time.time() - t0 > time_budget_s:
            log("FinBERT: time budget used up; the rest is scored on the next run")
            break
    _save_json("finbert_scores.json.gz", cache)
    return cache
