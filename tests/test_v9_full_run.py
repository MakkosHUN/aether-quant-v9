"""End-to-end runs of run_bot() against fake broker, market data and sheets."""
from types import SimpleNamespace as NS

import numpy as np
import pandas as pd
import pytest

from conftest import FakeSpreadsheet, FakeWorksheet, position


def _history(n=260, start=80.0, end=101.0, tz="America/New_York", freq="B"):
    idx = pd.date_range("2025-12-01", periods=n, freq=freq, tz=tz)
    close = pd.Series(np.linspace(start, end, n), index=idx)
    return pd.DataFrame({"Open": close, "High": close * 1.01, "Low": close * 0.99, "Close": close, "Volume": 1e6})


class FakeTicker:
    def __init__(self, sym, data_ok=True):
        self.sym = sym
        self.data_ok = data_ok
        self.news = []
        self.calendar = {}
        self.options = []

    def history(self, period="1y", interval="1d"):
        if not self.data_ok:
            raise RuntimeError("Yahoo down")
        if self.sym == "^VIX":
            return _history(n=5, start=15, end=16)
        if "-USD" in self.sym:
            return _history(n=24 * 30, start=90, end=100, tz="UTC", freq="h")
        return _history()


@pytest.fixture
def world(bot, monkeypatch):
    monkeypatch.setattr(bot, "EXPECTED_ALPACA_ACCOUNT", "PA0V9TEST")
    sheet = FakeSpreadsheet([FakeWorksheet("Munkalap1")])
    monkeypatch.setattr(bot, "open_spreadsheet", lambda: sheet)
    monkeypatch.setattr(bot.yf, "Ticker", lambda s: FakeTicker(s), raising=False)
    monkeypatch.setattr(bot.yf, "screen", lambda name: {"quotes": []}, raising=False)
    frames = lambda tickers, **k: pd.concat({t: _history() for t in (tickers if isinstance(tickers, list) else [tickers])}, axis=1)
    monkeypatch.setattr(bot.yf, "download", frames, raising=False)
    monkeypatch.setattr(bot.api, "get_news", lambda *a, **k: [], raising=False)
    monkeypatch.setattr(bot.api, "get_latest_quote", lambda s: NS(bp=100.0, ap=100.02, bs=5, **{"as": 5}))
    monkeypatch.setattr(bot.api, "get_latest_crypto_quotes", lambda syms, loc: {s: NS(bp=100.0, ap=100.02, bs=5, **{"as": 5}) for s in syms})
    monkeypatch.setattr(bot.api, "get_asset", lambda s: NS(tradable=True, status="active", price_increment="0.01",
                                                           min_trade_increment="0.0001", min_order_size="0.0001"))
    sent = []
    monkeypatch.setattr(bot, "send_discord_alert", lambda m: sent.append(m))
    return NS(sheet=sheet, discord=sent)


def test_full_run_writes_only_to_v9_sheet(bot, world):
    bot.run_bot(mode="auto")
    titles = [w.title for w in world.sheet.worksheets()]
    assert titles[0] == "Munkalap1" and "Instance" in titles and "Order Intents" in titles
    assert world.sheet.worksheet("Munkalap1").rows == []        # untouched default tab
    assert world.sheet.worksheet("Core Log").rows[0] == bot.LOG_HEADERS
    # every order v9 sent carries the v9 prefix and an engine
    for o in bot.fake.submitted:
        cid = o.get("client_order_id", "")
        assert cid.startswith("v9-") and bot.engine_from_client_order_id(cid), o
    # each sent order has its intent saved
    intents = world.sheet.worksheet("Order Intents").rows[1:]
    tracked = [o for o in bot.fake.submitted if "-STOP-" not in o["client_order_id"]]
    assert len(intents) == len(tracked)
    assert any("Telemetry" in m for m in world.discord)


def test_full_run_with_market_data_down_places_no_entries(bot, world, monkeypatch):
    monkeypatch.setattr(bot.yf, "Ticker", lambda s: FakeTicker(s, data_ok=False), raising=False)
    monkeypatch.setattr(bot.yf, "download", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down")), raising=False)
    sh = position("SH", 300, 30.0, 30.0)
    bot.fake.positions = [sh]
    bot.run_bot(mode="auto")
    buys = [o for o in bot.fake.submitted if o["side"] == "buy"]
    sells_sh = [o for o in bot.fake.submitted if o["side"] == "sell" and o["symbol"] == "SH" and o["type"] == "market"]
    assert buys == [] and sells_sh == []
    telemetry = [m for m in world.discord if "Telemetry" in m][0]
    assert "SPY MISSING" in telemetry and "DATA OUTAGE" in telemetry


def test_full_run_refuses_old_sheet(bot, world, monkeypatch):
    old = FakeSpreadsheet([FakeWorksheet("Sheet1", [["2026-11-30 UTC", "AAPL"]]), FakeWorksheet("Closed Trades")])
    monkeypatch.setattr(bot, "open_spreadsheet", lambda: old)
    with pytest.raises(bot.FatalSetupError):
        bot.run_bot(mode="auto")
    assert bot.fake.submitted == []
    assert [w.title for w in old.worksheets()] == ["Sheet1", "Closed Trades"]


def test_full_run_with_positions_labels_every_order(bot, world):
    bot.fake.positions = [position("AAPL", 10, 95.0, 101.0), position("ETHUSD", "0.05", 99.0, 100.0)]
    bot.fake.closed_orders = [
        NS(id="b1", symbol="AAPL", side="buy", status="filled", type="market", filled_qty="10", filled_avg_price="95",
           filled_at="2026-12-01 15:00:00+00:00", submitted_at="2026-12-01 15:00:00+00:00", client_order_id="v9-MOMENTUM-AAPL-1"),
        NS(id="b2", symbol="ETHUSD", side="buy", status="filled", type="limit", filled_qty="0.05", filled_avg_price="99",
           filled_at="2026-12-08 15:00:00+00:00", submitted_at="2026-12-08 15:00:00+00:00", client_order_id="v9-CRYPTO-ETHUSD-1"),
    ]
    bot.run_bot(mode="auto")
    assert bot.engine_of("AAPL") == "MOMENTUM"          # credited to the engine that bought it, not its pool (CORE)
    kinds = {(o["symbol"], o["type"]) for o in bot.fake.submitted}
    assert ("AAPL", "limit") in kinds                    # missing stop/target repaired with an OCO
    assert ("ETH/USD", "stop_limit") in kinds            # crypto broker stop placed
    assert all(o.get("client_order_id", "").startswith("v9-") for o in bot.fake.submitted)


def test_position_being_sold_gets_no_new_broker_stop(bot, world):
    """A crypto exit sent this run must not be followed by a stop order on the same coins."""
    bot.fake.positions = [position("BTCUSD", "0.05", 95.0, 100.0)]  # +5.3% -> take-profit exit in the fake data
    bot.fake.closed_orders = [
        NS(id="b2", symbol="BTCUSD", side="buy", status="filled", type="limit", filled_qty="0.05", filled_avg_price="95",
           filled_at="2026-12-08 15:00:00+00:00", submitted_at="2026-12-08 15:00:00+00:00", client_order_id="v9-CRYPTO-BTCUSD-1"),
    ]
    bot.run_bot(mode="auto")
    btc = [(o["side"], o["type"]) for o in bot.fake.submitted if o["symbol"] == "BTC/USD"]
    assert btc == [("sell", "market")]
