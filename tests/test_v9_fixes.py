"""One test group per known issue (IDs as in the known-issues document)."""
import runpy
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import numpy as np
import pandas as pd
import pytest

from conftest import FakeSpreadsheet, FakeWorksheet, position, ROOT


def _raise(*a, **k):
    raise RuntimeError("Yahoo rate limit")


# ---------------------------------------------------------------- isolation
class TestIsolation:
    def test_refuses_v88_spreadsheet(self, bot):
        sh = FakeSpreadsheet([FakeWorksheet("Sheet1", [["Timestamp"]]), FakeWorksheet("Closed Trades")])
        with pytest.raises(bot.FatalSetupError, match="v8.8 records"):
            bot.verify_sheet_instance(sh)
        assert [w.title for w in sh.worksheets()] == ["Sheet1", "Closed Trades"]  # nothing written

    def test_refuses_sheet_with_data_but_no_marker(self, bot):
        sh = FakeSpreadsheet([FakeWorksheet("Munkalap1", [["2026-11-30", "AAPL"]])])
        with pytest.raises(bot.FatalSetupError):
            bot.verify_sheet_instance(sh)

    def test_marks_new_empty_sheet_then_accepts_it(self, bot):
        sh = FakeSpreadsheet([FakeWorksheet("Munkalap1")])
        assert bot.verify_sheet_instance(sh)
        assert sh.worksheet("Instance").rows[0] == ["Instance", bot.INSTANCE_TAG]
        assert bot.verify_sheet_instance(sh)  # second run recognises it

    def test_refuses_wrong_marker(self, bot):
        sh = FakeSpreadsheet([FakeWorksheet("Instance", [["Instance", "something-else"]])])
        with pytest.raises(bot.FatalSetupError):
            bot.verify_sheet_instance(sh)

    def test_account_must_match(self, bot, monkeypatch):
        monkeypatch.setattr(bot, "EXPECTED_ALPACA_ACCOUNT", "PA0V9TEST")
        assert bot.verify_alpaca_account(NS(account_number="PA0V9TEST"))
        with pytest.raises(bot.FatalSetupError, match="v9 paper account"):
            bot.verify_alpaca_account(NS(account_number="PA0OLD88"))

    def test_account_number_required(self, bot, monkeypatch):
        monkeypatch.setattr(bot, "EXPECTED_ALPACA_ACCOUNT", "")
        with pytest.raises(bot.FatalSetupError, match="not set"):
            bot.verify_alpaca_account(NS(account_number="PA0V9TEST"))

    def test_wrong_account_stops_before_any_order(self, bot, monkeypatch):
        monkeypatch.setattr(bot, "EXPECTED_ALPACA_ACCOUNT", "PA0V9TEST")
        bot.fake.account.account_number = "PA0OLD88"
        with pytest.raises(bot.FatalSetupError):
            bot.run_bot(mode="auto")
        assert bot.fake.submitted == []

    def test_broker_outage_is_a_failed_run(self, bot, monkeypatch):
        monkeypatch.setattr(bot.api, "get_clock", _raise)
        with pytest.raises(bot.FatalSetupError, match="Alpaca API unavailable"):
            bot.run_bot(mode="auto")

    def test_script_exits_with_error_code(self, bot, monkeypatch):
        """Run bot.py as a script: a setup failure must end with exit code 1 (a red run)."""
        import alpaca_trade_api

        class DownREST:
            def __init__(self, *a, **k):
                pass

            def get_clock(self):
                raise RuntimeError("down")

        monkeypatch.setattr(alpaca_trade_api, "REST", DownREST)
        monkeypatch.setattr(sys, "argv", ["bot.py", "--mode", "auto"])
        monkeypatch.setattr("time.sleep", lambda *_: None)
        with pytest.raises(SystemExit) as exc:
            runpy.run_path(str(ROOT / "bot.py"), run_name="__main__")
        assert exc.value.code == 1


# ---------------------------------------------------------------- T1
class TestT1MissingData:
    def test_gate_blocks_when_market_data_missing(self, bot, monkeypatch):
        monkeypatch.setattr(bot.yf, "Ticker", _raise, raising=False)
        ok, reason, gex, health = bot.check_macro_gex_and_circuit_breaker(100000, 100000)
        assert ok is False
        assert "DATA OUTAGE" in reason
        assert health == {"spy": False, "vix": False, "gex": False}
        assert bot.is_hard_block(reason)

    def test_hedge_not_sold_while_blind(self, bot, monkeypatch):
        monkeypatch.setattr(bot, "get_technicals_and_atr", lambda t: {"price": 30.0, "atr14": 0.5})
        health = {"spy": False, "vix": False, "gex": False}
        sh = position("SH", 300, 30.0, 30.0)
        bot.run_tail_hedge_engine([sh], {"SH": sh}, [], 100000, True, False,
                                  "DATA OUTAGE (SPY/VIX unavailable)", 0.0, 0.005, data_health=health)
        assert bot.fake.submitted == []

    def test_hedge_not_bought_while_blind(self, bot, monkeypatch):
        monkeypatch.setattr(bot, "get_technicals_and_atr", lambda t: {"price": 30.0, "atr14": 0.5})
        health = {"spy": False, "vix": False, "gex": False}
        bot.run_tail_hedge_engine([], {}, [], 100000, True, False,
                                  "DATA OUTAGE (SPY/VIX unavailable)", 0.0, 0.005, data_health=health)
        assert bot.fake.submitted == []

    def test_hedge_still_unwinds_on_real_calm_data(self, bot, monkeypatch):
        """Regression: the normal unwind path keeps working."""
        monkeypatch.setattr(bot, "get_technicals_and_atr", lambda t: {"price": 30.0, "atr14": 0.5})
        monkeypatch.setattr(bot, "cancel_existing_orders_for_ticker", lambda *a: None)
        sh = position("SH", 300, 30.0, 30.0)
        bot.run_tail_hedge_engine([sh], {"SH": sh}, [], 100000, True, True, "Normal", 0.10, 0.005,
                                  data_health={"spy": True, "vix": True, "gex": True})
        assert [(o["side"], o["symbol"]) for o in bot.fake.submitted] == [("sell", "SH")]
        assert bot.fake.submitted[0]["client_order_id"].startswith("v9-TAIL_HEDGE-EXIT-SH-")

    def test_earnings_lookup_failure_blocks(self, bot, monkeypatch):
        monkeypatch.setattr(bot.yf, "Ticker", _raise, raising=False)
        assert bot.earnings_status("NVDA") == "unknown"
        assert bot.earnings_status("QQQ") == "clear"  # ETFs have no earnings

    def test_crypto_without_quote_is_blocked(self, bot, monkeypatch):
        tech = {"price": 100.0, "ema20": 95.0, "ema9": 98.0, "rsi14": 55.0, "atr14": 2.0,
                "returns_60d": pd.Series(np.zeros(30)), "rel_vol": 1.2, "vwap5": 99.0}
        monkeypatch.setattr(bot, "load_sheet_signal_history", lambda *a, **k: {})
        monkeypatch.setattr(bot, "get_fresh_dual_news", lambda t: [])
        monkeypatch.setattr(bot, "get_finbert_sentiment", lambda h: 0.2)
        monkeypatch.setattr(bot, "get_technicals_and_atr", lambda t: dict(tech))
        monkeypatch.setattr(bot, "get_orderbook_imbalance", lambda t: 0.1)
        monkeypatch.setattr(bot, "compute_arbiter_matrix", lambda *a, **k: {
            "regime": "CRYPTO-TREND", "buy_signal": True, "fee_block_reason": None,
            "arbiter_exit_reason": None, "composite": 0.4, "tp_adj": 1.0})
        monkeypatch.setattr(bot, "get_crypto_quote_and_spread", lambda p: (0.0, 0.0, 0.0, 0.0))
        monkeypatch.setattr(bot, "was_crypto_sold_recently", lambda *a, **k: False)
        monkeypatch.setattr(bot, "evaluate_multi_timeframe_confirmation", lambda **k: (True, "CONFIRMED 2/2", ""))
        sheet = FakeWorksheet("Crypto Log")
        monkeypatch.setattr(bot, "crypto_sheet", sheet)
        bot.run_crypto_tranche(["ETH/USD"], [], {}, {}, {"CRYPTO": 0.15}, [], [], 100000, True, "Normal", 0.0045)
        assert bot.fake.submitted == []
        assert any("No Live Quote" in r[3] for r in sheet.rows)

    def test_mean_rev_exemption_does_not_cover_data_outage(self, bot):
        assert bot.is_hard_block("DATA OUTAGE (VIX unavailable) - new entries paused")
        assert bot.is_hard_block("PORTFOLIO CIRCUIT BREAKER (-2.10% Drawdown)")
        assert not bot.is_hard_block("SPY -0.4% | VIX 29.0 | GEX -0.20 (NEG-GEX/VIX BLOCK)")


# ---------------------------------------------------------------- T2
class TestT2CryptoBrokerStop:
    def _setup(self, bot, monkeypatch, live=91000.0):
        bot.fake.positions = [position("BTCUSD", "0.0123456789", 90000.0, live)]
        bot.fake.assets["BTC/USD"] = NS(price_increment="1", min_trade_increment="0.000000001", min_order_size="0.0001")
        monkeypatch.setattr(bot, "get_technicals_and_atr", lambda t: {"atr14": 900.0})

    def test_places_gtc_stop_limit(self, bot, monkeypatch):
        self._setup(bot, monkeypatch)
        alerts = bot.enforce_crypto_stop_protection(fresh_orders=[])
        assert len(bot.fake.submitted) == 1
        o = bot.fake.submitted[0]
        assert (o["symbol"], o["side"], o["type"], o["time_in_force"]) == ("BTC/USD", "sell", "stop_limit", "gtc")
        assert o["qty"] == "0.012345678"
        # 2 x ATR 900 = 2% of entry -> clamped to the 2.5% minimum -> stop 87,750
        assert o["stop_price"] == "87750"
        assert float(o["limit_price"]) < float(o["stop_price"])
        assert o["client_order_id"].startswith("v9-CRYPTO-STOP-BTCUSD-")
        assert "BROKER STOP" in alerts[0]

    def test_existing_stop_is_left_alone(self, bot, monkeypatch):
        self._setup(bot, monkeypatch)
        existing = NS(id="s1", symbol="BTC/USD", side="sell", type="stop_limit", status="new",
                      qty="0.012345678", filled_qty="0", stop_price="87750")
        bot.enforce_crypto_stop_protection(fresh_orders=[existing])
        assert bot.fake.submitted == [] and bot.fake.cancelled == []

    def test_no_stop_above_market(self, bot, monkeypatch):
        self._setup(bot, monkeypatch, live=86000.0)
        alerts = bot.enforce_crypto_stop_protection(fresh_orders=[])
        assert bot.fake.submitted == []
        assert "already below its stop" in alerts[0]

    def test_software_and_broker_stop_use_same_rule(self, bot):
        assert bot.crypto_stop_pct(100.0, 0.5) == -0.025
        assert bot.crypto_stop_pct(100.0, 2.0) == -0.04
        assert bot.crypto_stop_pct(100.0, 9.0) == -0.06


# ---------------------------------------------------------------- T3
class TestT3PredatorAndExposure:
    def test_open_bids_count_toward_65_percent(self, bot):
        held = [position("LMT", 100, 400.0, 400.0)]  # $40k invested in DEFENSE, so CORE's own cap is free
        bids = [NS(id=f"b{i}", symbol=s, side="buy", type="limit", status="new", qty="100", filled_qty="0",
                   limit_price="300", client_order_id=f"v9-PREDATOR-{s}-x") for i, s in enumerate(["AAPL", "NVDA", "JPM"])]
        ok, reason = bot.check_correlation_and_exposure_guard("KO", "CORE", held, 100000, None, {}, {"CORE": 0.35},
                                                             active_orders=bids)
        assert not ok and "open bids" in reason
        ok2, _ = bot.check_correlation_and_exposure_guard("KO", "CORE", held, 100000, None, {}, {"CORE": 0.35},
                                                          active_orders=[])
        assert ok2

    def _predator_data(self, bot, monkeypatch):
        idx = pd.date_range("2025-12-01", periods=260, freq="B", tz="America/New_York")
        close = pd.Series(np.linspace(80, 101, 260), index=idx)
        df = pd.DataFrame({"Open": close, "High": close * 1.01, "Low": close * 0.99, "Close": close, "Volume": 1e6})
        frames = {t: df for t in bot.CORE_POOL + bot.MOMENTUM_POOL}
        monkeypatch.setattr(bot.yf, "download", lambda *a, **k: pd.concat(frames, axis=1), raising=False)

    def test_predator_respects_earnings_unknown(self, bot, monkeypatch):
        self._predator_data(bot, monkeypatch)
        monkeypatch.setattr(bot, "earnings_status", lambda t: "unknown")
        sheet = FakeWorksheet("Predator Log")
        bot.run_predator_tranche(100000, [], {}, sheet, 0.005, raw_positions=[], dynamic_caps={"PREDATOR": 0.15},
                                 macro_ok=True, closed_orders_24h=[], held_returns_map={})
        assert bot.fake.submitted == []
        assert any("Earnings Data Unavailable" in r[3] for r in sheet.rows)

    def test_predator_respects_stop_cooldown(self, bot, monkeypatch):
        self._predator_data(bot, monkeypatch)
        monkeypatch.setattr(bot, "earnings_status", lambda t: "clear")
        stopped = [NS(symbol=t, side="sell", type="stop", status="filled") for t in bot.CORE_POOL + bot.MOMENTUM_POOL]
        bot.run_predator_tranche(100000, [], {}, FakeWorksheet("P"), 0.005, raw_positions=[], dynamic_caps={"PREDATOR": 0.15},
                                 macro_ok=True, closed_orders_24h=stopped, held_returns_map={})
        assert bot.fake.submitted == []

    def test_predator_orders_are_tagged(self, bot, monkeypatch):
        self._predator_data(bot, monkeypatch)
        monkeypatch.setattr(bot, "earnings_status", lambda t: "clear")
        bot.run_predator_tranche(100000, [], {}, FakeWorksheet("P"), 0.005, raw_positions=[], dynamic_caps={"PREDATOR": 0.15},
                                 macro_ok=True, closed_orders_24h=[], held_returns_map={})
        assert bot.fake.submitted, "expected at least one trap with clean data"
        assert all(o["client_order_id"].startswith("v9-PREDATOR-") for o in bot.fake.submitted)
        committed = sum(float(o["qty"]) * float(o["limit_price"]) for o in bot.fake.submitted)
        assert committed <= 0.15 * 100000 + max(float(o["qty"]) * float(o["limit_price"]) for o in bot.fake.submitted)


# ---------------------------------------------------------------- T4
class TestT4Correlation:
    def test_crypto_vs_stock_is_compared(self, bot):
        days = pd.date_range("2026-09-01", periods=60, freq="D")
        r = np.random.default_rng(1).normal(0, 0.02, 60)
        crypto = pd.Series(r, index=days.tz_localize("UTC"))
        stock = pd.Series(r, index=days.tz_localize("America/New_York"))
        ok, reason = bot.check_correlation_and_exposure_guard("BTC/USD", "CRYPTO", [], 100000, crypto,
                                                             {"COIN": stock}, {"CRYPTO": 0.15})
        assert not ok and "High Corr" in reason

    def test_unrelated_series_pass(self, bot):
        days = pd.date_range("2026-09-01", periods=60, freq="D")
        rng = np.random.default_rng(2)
        a = pd.Series(rng.normal(0, 0.02, 60), index=days.tz_localize("UTC"))
        b = pd.Series(rng.normal(0, 0.02, 60), index=days.tz_localize("America/New_York"))
        assert bot.check_correlation_only("BTC/USD", a, {"COIN": b}) == (True, "OK")


# ---------------------------------------------------------------- T5
class TestT5HeadlineAge:
    def _yahoo(self, bot, monkeypatch, items):
        monkeypatch.setattr(bot.api, "get_news", lambda *a, **k: [], raising=False)
        monkeypatch.setattr(bot.yf, "Ticker", lambda s: NS(news=items), raising=False)

    def test_old_yahoo_headline_rejected(self, bot, monkeypatch):
        self._yahoo(bot, monkeypatch, [{"content": {"title": "Company beats estimates, raises guidance",
                                                    "pubDate": "2024-01-01T00:00:00Z"}}])
        assert bot.get_fresh_dual_news("AAPL") == []

    def test_fresh_yahoo_headline_kept(self, bot, monkeypatch):
        fresh = (datetime.now(timezone.utc) - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self._yahoo(bot, monkeypatch, [{"content": {"title": "Company beats estimates today", "pubDate": fresh}}])
        assert bot.get_fresh_dual_news("AAPL") == ["Company beats estimates today"]

    def test_old_format_epoch_and_missing_time(self, bot, monkeypatch):
        fresh_epoch = int((datetime.now(timezone.utc) - timedelta(hours=3)).timestamp())
        self._yahoo(bot, monkeypatch, [
            {"title": "Old-format fresh headline here", "providerPublishTime": fresh_epoch},
            {"title": "Headline with no publish time at all"},
        ])
        assert bot.get_fresh_dual_news("AAPL") == ["Old-format fresh headline here"]

    def test_72h_backup_still_used_when_nothing_fresh(self, bot, monkeypatch):
        older = (datetime.now(timezone.utc) - timedelta(hours=40)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self._yahoo(bot, monkeypatch, [{"content": {"title": "Yesterday's guidance raise", "pubDate": older}}])
        assert bot.get_fresh_dual_news("AAPL") == ["Yesterday's guidance raise"]


# ---------------------------------------------------------------- R1
class TestR1Slippage:
    def test_market_order_vs_arrival_mid(self, bot):
        bot.INTENT_MAP["v9-CORE-AAPL-1"] = {"mid": 100.0, "engine": "CORE", "reason": "entry"}
        o = NS(filled_avg_price="100.05", side="buy", type="market", client_order_id="v9-CORE-AAPL-1")
        slip, ref, method = bot.compute_live_fill_slippage_bps(o, bot.INTENT_MAP)
        assert (slip, ref, method) == (5.0, 100.0, "vs arrival mid")

    def test_stop_fill_vs_stop_price(self, bot):
        o = NS(filled_avg_price="98.90", side="sell", type="stop", stop_price="99.00", client_order_id="leg")
        slip, ref, method = bot.compute_live_fill_slippage_bps(o, {})
        assert method == "vs stop price" and slip == pytest.approx(10.1, abs=0.01)

    def test_take_profit_limit_is_not_called_slippage(self, bot):
        o = NS(filled_avg_price="110.20", side="sell", type="limit", limit_price="110.00", client_order_id="leg")
        assert bot.compute_live_fill_slippage_bps(o, {})[0] is None

    def test_submit_records_intent_with_arrival_quote(self, bot):
        bot.fake.quotes["AAPL"] = (99.98, 100.02)
        bot.submit_tracked_order("CORE", "TECH-10/90 entry", decision_price=99.5, symbol="AAPL", qty=10,
                                 side="buy", type="market", time_in_force="gtc")
        row = bot.PENDING_INTENT_ROWS[0]
        assert row[3:8] == ["AAPL", "BUY", "MARKET", "CORE", "TECH-10/90 entry"]
        assert row[11] == "100.00"


# ---------------------------------------------------------------- R2 + R3
class TestR2R3Ledger:
    def _sheets(self, bot, monkeypatch):
        closed = FakeWorksheet("Closed Trades", [bot.CLOSED_HEADERS])
        slip = FakeWorksheet("Slippage Audit", [bot.SLIPPAGE_HEADERS])
        monkeypatch.setattr(bot, "closed_sheet", closed)
        monkeypatch.setattr(bot, "slippage_sheet", slip)
        return closed, slip

    def test_crypto_exit_gives_exactly_one_row_at_fill_price(self, bot, monkeypatch):
        closed, slip = self._sheets(bot, monkeypatch)
        bot.INTENT_MAP["v9-CRYPTO-EXIT-BTCUSD-1"] = {"mid": 90050.0, "engine": "CRYPTO", "reason": "ATR Take-Profit Hit"}
        buy = NS(id="b1", symbol="BTCUSD", side="buy", status="filled", type="limit", filled_qty="0.12344",
                 filled_avg_price="85000", filled_at="2026-12-01 09:00:00+00:00", client_order_id="v9-CRYPTO-BTCUSD-0")
        sell = NS(id="s1", symbol="BTCUSD", side="sell", status="filled", type="market", filled_qty="0.12344",
                  filled_avg_price="90000", filled_at="2026-12-01 10:00:00+00:00", client_order_id="v9-CRYPTO-EXIT-BTCUSD-1")
        bot.sync_recent_closed_sells([sell], buy_lookup_orders=[buy, sell])
        bot.sync_recent_closed_sells([sell], buy_lookup_orders=[buy, sell])  # next run: no duplicate
        rows = closed.rows[1:]
        assert len(rows) == 1
        assert rows[0][2] == "0.12344" and rows[0][3] == "ATR Take-Profit Hit" and rows[0][4] == "$90000.00"
        assert rows[0][6] == "CRYPTO" and rows[0][8] == "$+617.20"
        assert slip.rows[1][-1] == "vs arrival mid"

    def test_predator_fill_credited_to_predator(self, bot, monkeypatch):
        closed, _ = self._sheets(bot, monkeypatch)
        buy = NS(id="b1", symbol="AAPL", side="buy", status="filled", type="limit", filled_qty="10",
                 filled_avg_price="200", filled_at="2026-12-01 15:00:00+00:00", client_order_id="v9-PREDATOR-AAPL-abc")
        stop_leg = NS(id="s1", symbol="AAPL", side="sell", status="filled", type="stop", stop_price="197",
                      filled_qty="10", filled_avg_price="196.8", filled_at="2026-12-02 15:00:00+00:00", client_order_id="leg-xyz")
        bot.sync_recent_closed_sells([stop_leg], buy_lookup_orders=[buy, stop_leg])
        assert closed.rows[1][6] == "PREDATOR"
        bot.build_position_engine_map([position("AAPL", 10, 200, 201)], [buy])
        assert bot.engine_of("AAPL") == "PREDATOR"
        assert bot.engine_of("MSFT") == "CORE"  # unknown origin falls back to its pool

    def test_client_order_id_round_trip(self, bot):
        cid = bot.make_client_order_id("MEAN_REV", "QQQ")
        assert bot.engine_from_client_order_id(cid) == "MEAN_REV"
        assert bot.engine_from_client_order_id("v8-something") is None
        assert len(bot.make_client_order_id("SMALL_CAP", "ABCDE", "EXIT")) <= 128


# ---------------------------------------------------------------- A1
class TestA1ConfigInCode:
    def test_sheet_edits_are_ignored_and_overwritten(self, bot, monkeypatch):
        rows = [bot.CONFIG_HEADERS] + [[k, "FALSE", "0.45", "0.01", "edited"] for k in bot.DEFAULT_ENGINE_CONFIG]
        ws = FakeWorksheet("Engine Config", rows)
        monkeypatch.setattr(bot, "config_sheet", ws)
        cfg = bot.load_or_init_engine_config()
        assert cfg == {k: dict(v) for k, v in bot.DEFAULT_ENGINE_CONFIG.items()}
        assert ws.rows[1][1] == "TRUE" and ws.rows[1][2] == str(bot.DEFAULT_ENGINE_CONFIG["CORE"]["cap"])


class TestBreakerAndSheetErrors:
    def test_loss_breaker_still_wins_and_reports_real_data_health(self, bot, monkeypatch):
        monkeypatch.setattr(bot.yf, "Ticker", _raise, raising=False)
        ok, reason, gex, health = bot.check_macro_gex_and_circuit_breaker(97000, 100000)
        assert not ok and "CIRCUIT BREAKER" in reason and health["spy"] is False

    def test_google_error_during_check_is_a_clean_stop(self, bot, monkeypatch):
        class Broken:
            def worksheets(self):
                raise RuntimeError("quota exceeded")
        monkeypatch.setattr(bot, "open_spreadsheet", lambda: Broken())
        with pytest.raises(bot.FatalSetupError, match="Could not check"):
            bot.setup_spreadsheet()
