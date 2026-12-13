"""Smoke test of backtest/run.py end to end, with fake Yahoo, Alpaca news and FinBERT."""
import sys
import zlib
from types import SimpleNamespace as NS

import numpy as np
import pandas as pd

from conftest import ROOT, bot_module

sys.path.insert(0, str(ROOT / "backtest"))


def _frame(index, seed, start=60.0):
    rng = np.random.default_rng(seed)
    close = start * np.exp(np.cumsum(rng.normal(0.0008, 0.015, len(index))))
    open_ = np.concatenate([[start], close[:-1]])
    return pd.DataFrame({"Open": open_, "High": np.maximum(open_, close) * 1.006, "Low": np.minimum(open_, close) * 0.994,
                         "Close": close, "Volume": rng.integers(1e6, 3e6, len(index)).astype(float)}, index=index)


class FakeYF:
    def download(self, tickers, start=None, end=None, period=None, interval="1d", **_):
        tickers = [tickers] if isinstance(tickers, str) else list(tickers)
        if interval == "1h":
            idx = pd.date_range(pd.Timestamp.now(tz="UTC").floor("h") - pd.Timedelta(days=20), periods=20 * 24, freq="h")
        else:
            idx = pd.bdate_range(start, end, inclusive="left")          # naive dates, like Yahoo daily
        frames = {t: _frame(idx, zlib.crc32(t.encode()), 20 if t == "^VIX" else 60) for t in tickers if t != "XYZ"}
        return pd.concat(frames, axis=1)

    def Ticker(self, t):
        def earnings(limit=40):
            if t == "NVDA":
                raise RuntimeError("no data")
            return pd.DataFrame(index=pd.to_datetime(["2025-11-19", "2026-02-25", "2026-05-27"]))
        return NS(get_earnings_dates=earnings)


class FakeNewsAPI:
    def get_news_iter(self, symbol, start, end, limit, raw=True):
        s, e = pd.Timestamp(start), pd.Timestamp(end)
        t = s
        i = 0
        while t < e:
            yield {"created_at": t.isoformat(), "headline": f"{symbol[0]} headline number {i} about the business"}
            t += pd.Timedelta(hours=9)
            i += 1


def fake_finbert(texts, **_):
    out = []
    for txt in texts:
        p = (zlib.crc32(txt.encode()) % 100) / 100
        out.append([{"label": "positive", "score": p}, {"label": "negative", "score": 1 - p}, {"label": "neutral", "score": 0.1}])
    return out


def test_run_py_end_to_end(monkeypatch, tmp_path):
    import data as D
    import run
    monkeypatch.setitem(sys.modules, "yfinance", FakeYF())
    monkeypatch.setitem(sys.modules, "bot", bot_module)
    monkeypatch.setattr(bot_module, "yf", bot_module.yf)
    monkeypatch.setattr(bot_module, "api", FakeNewsAPI())
    monkeypatch.setattr(bot_module, "finbert", fake_finbert)
    monkeypatch.setattr(D, "CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(D.time, "sleep", lambda *_: None)
    monkeypatch.setenv("APCA_API_KEY_ID", "test")
    monkeypatch.setenv("APCA_API_SECRET_KEY", "test")
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    out = tmp_path / "out"
    monkeypatch.setattr(sys, "argv", ["run.py", "--news", "on", "--news-years", "0.25",
                                      "--engines", "CORE,CRYPTO", "--out", str(out)])
    run.main()

    text = (out / "backtest_report.md").read_text()
    assert "| CORE |" in text and "| CRYPTO |" in text
    assert "on: Alpaca historical headlines" in text
    assert "No price data for XYZ" in text                  # missing symbol is reported, not fatal
    assert "NVDA" in text                                   # missing earnings dates are listed
    assert "INCOMPLETE" not in text
    assert summary.read_text() == text
    assert (out / "trades.csv").exists() and (out / "summary.json").exists()
    assert (tmp_path / "cache" / "finbert_scores.json.gz").exists()

    # A second run reuses the cache and gives the same result.
    out2 = tmp_path / "out2"
    monkeypatch.setattr(sys, "argv", ["run.py", "--news", "on", "--news-years", "0.25",
                                      "--engines", "CORE,CRYPTO", "--out", str(out2)])
    monkeypatch.setattr(bot_module, "finbert", lambda *a, **k: (_ for _ in ()).throw(AssertionError("should be cached")))
    run.main()
    strip = lambda s: s.split("\n", 3)[3]
    assert strip((out2 / "backtest_report.md").read_text()) == strip(text)
