"""v10 official profile, daily performance table and the v10 freeze check."""
import hashlib
import importlib.util
import sys
from datetime import datetime
from types import SimpleNamespace as NS

import pandas as pd
import pytest

from conftest import FakeWorksheet, ROOT, bot_module, position

NY = "America/New_York"


def _load_bot(path, monkeypatch, profile):
    monkeypatch.setenv("AQ_PROFILE", profile)
    spec = importlib.util.spec_from_file_location(f"bot_{profile}_{path.parent.name}", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_lab_profile_is_unchanged_v9():
    assert bot_module.AQ_PROFILE == "lab" and bot_module.INSTANCE_TAG == "aether-quant-v9"
    assert all(v["enabled"] for v in bot_module.DEFAULT_ENGINE_CONFIG.values())


@pytest.mark.parametrize("path", [ROOT / "bot.py", ROOT / "v10" / "bot.py"])
def test_v10_profile_runs_only_core_and_commodities(path, monkeypatch):
    v10 = _load_bot(path, monkeypatch, "v10")
    on = {k for k, v in v10.DEFAULT_ENGINE_CONFIG.items() if v["enabled"]}
    assert on == {"CORE", "COMMODITIES"}
    assert v10.INSTANCE_TAG == "aether-quant-v10" and v10.ORDER_PREFIX == "v10"
    assert v10.DEFAULT_ENGINE_CONFIG["CORE"]["cap"] == bot_module.DEFAULT_ENGINE_CONFIG["CORE"]["cap"]
    assert v10.engine_from_client_order_id(v10.make_client_order_id("CORE", "AAPL")) == "CORE"


def test_unknown_profile_refuses_to_start(monkeypatch):
    with pytest.raises(SystemExit):
        _load_bot(ROOT / "bot.py", monkeypatch, "typo")


def test_v10_folder_matches_its_freeze_record():
    """Any edit to the frozen v10 code turns this test red until FREEZE.md is updated (a visible commit)."""
    record = (ROOT / "v10" / "FREEZE.md").read_text()
    for name in ["bot.py", "requirements-bot.txt"]:
        digest = hashlib.sha256((ROOT / "v10" / name).read_bytes()).hexdigest()
        assert f"{name}: {digest}" in record, f"v10/{name} changed after the freeze"


# ---------------------------------------------------------------- daily performance
class SPYTicker:
    def __init__(self, closes):
        self.closes = closes

    def history(self, period="5d", **_):
        idx = pd.DatetimeIndex([pd.Timestamp(d, tz=NY) for d in self.closes])
        return pd.DataFrame({"Close": list(self.closes.values())}, index=idx)


@pytest.fixture
def perf(bot, monkeypatch):
    ws = FakeWorksheet("Daily Performance", [bot.PERF_HEADERS])
    monkeypatch.setattr(bot, "perf_sheet", ws)
    monkeypatch.setattr(bot.api, "get_calendar", lambda start, end: [] if start == "2026-12-25" else [NS(date=start)], raising=False)
    bot.fake.positions = [position("AAPL", 10, 200, 210)]
    state = {"closes": {"2026-12-16": 680.0, "2026-12-17": 686.8}}
    monkeypatch.setattr(bot.yf, "Ticker", lambda s: SPYTicker(state["closes"]), raising=False)
    return NS(ws=ws, state=state)


def _at(y, m, d, hh, mm):
    from zoneinfo import ZoneInfo
    return datetime(y, m, d, hh, mm, tzinfo=ZoneInfo(NY))


def test_first_row_then_same_day_update_then_next_day(bot, perf):
    acct = NS(equity="100500", last_equity="100000")
    row = bot.update_daily_performance(acct, _at(2026, 12, 17, 10, 5))
    assert row[0] == "2026-12-17" and row[2] == "+0.50" and row[3] == "+0.50"
    assert row[5] == "+1.00" and row[6] == "+1.00" and row[7] == "-0.50"
    assert row[11] == "1"
    bot.update_daily_performance(NS(equity="101000", last_equity="100000"), _at(2026, 12, 17, 16, 5))
    assert len(perf.ws.rows) == 2 and perf.ws.rows[1][1] == "101000.00"      # same day: row replaced
    perf.state["closes"]["2026-12-18"] = 680.0
    row = bot.update_daily_performance(NS(equity="99990", last_equity="101000"), _at(2026, 12, 18, 16, 5))
    assert len(perf.ws.rows) == 3
    assert row[2] == "-1.00"                                    # vs yesterday's 101,000
    assert row[6] == f"{((1.01) * (680.0 / 686.8) - 1) * 100:+.2f}"   # SPY return chained
    assert row[8] == "101000.00" and row[9] == "-1.00"          # peak kept, drawdown from it


def test_skips_outside_session_and_on_holidays(bot, perf):
    acct = NS(equity="100500", last_equity="100000")
    assert bot.update_daily_performance(acct, _at(2026, 12, 17, 20, 5)) is None
    assert bot.update_daily_performance(acct, _at(2026, 12, 17, 9, 0)) is None
    assert bot.update_daily_performance(acct, _at(2026, 12, 25, 12, 0)) is None
    assert len(perf.ws.rows) == 1


def test_performance_errors_never_stop_a_run(bot, perf, monkeypatch):
    monkeypatch.setattr(bot.api, "get_calendar", lambda **k: (_ for _ in ()).throw(RuntimeError("down")), raising=False)
    assert bot.update_daily_performance(NS(equity="1", last_equity="1"), _at(2026, 12, 17, 12, 0)) is None
