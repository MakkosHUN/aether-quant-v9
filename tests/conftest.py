"""Offline test harness for bot.py.

Every outside service (Alpaca, Yahoo Finance, Google Sheets, Discord, FinBERT)
is replaced by a fake, so the tests need no keys, no network and never trade."""
import sys
import types
import importlib.util
import pathlib
from types import SimpleNamespace as NS

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]


class Anything:
    def __init__(self, *a, **k):
        pass

    def __call__(self, *a, **k):
        return Anything()

    def __getattr__(self, name):
        return Anything()


def _fake_module(name, **attrs):
    m = types.ModuleType(name)
    m.__dict__.update(attrs)
    sys.modules[name] = m
    return m


class FakeAPIError(Exception):
    """Stands in for gspread.exceptions.APIError: carries an HTTP status."""
    def __init__(self, status_code, message="error"):
        super().__init__(f"APIError: [{status_code}]: {message}")
        self.response = NS(status_code=status_code)


def _install_fakes():
    _fake_module("alpaca_trade_api", REST=Anything)
    _fake_module("yfinance")
    _fake_module("gspread", authorize=Anything(), exceptions=NS(APIError=FakeAPIError))
    try:  # keep the real "google" namespace if present (Streamlit needs google.protobuf)
        import google  # noqa: F401
    except ImportError:
        _fake_module("google")
    _fake_module("google.oauth2")
    _fake_module("google.oauth2.service_account", Credentials=Anything())
    _fake_module("transformers", pipeline=lambda *a, **k: None)
    _fake_module("torch", cuda=NS(is_available=lambda: False))
    try:  # the bot never posts in tests (no webhook set); real requests is fine if installed
        import requests  # noqa: F401
    except ImportError:
        _fake_module("requests", post=lambda *a, **k: None)


_install_fakes()
_spec = importlib.util.spec_from_file_location("bot", ROOT / "bot.py")
bot_module = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bot_module)


# ---------------------------------------------------------------- fakes
class FakeWorksheet:
    def __init__(self, title, rows=None):
        self.title = title
        self.rows = [list(r) for r in (rows or [])]

    def get_all_values(self):
        return [list(r) for r in self.rows]

    def append_row(self, row):
        self.rows.append([str(c) for c in row])

    def append_rows(self, rows):
        for r in rows:
            self.append_row(r)

    def col_values(self, n):
        return [r[n - 1] if len(r) >= n else "" for r in self.rows]

    def clear(self):
        self.rows = []

    def update(self, range_name=None, values=None, **_):
        import re
        n = int(re.match(r"[A-Z]+(\d+)", range_name).group(1))
        while len(self.rows) < n:
            self.rows.append([])
        self.rows[n - 1] = [str(c) for c in values[0]]


class FakeSpreadsheet:
    def __init__(self, sheets):
        self._sheets = list(sheets)

    def worksheets(self):
        return list(self._sheets)

    def worksheet(self, title):
        for ws in self._sheets:
            if ws.title == title:
                return ws
        raise KeyError(title)

    def add_worksheet(self, title, rows="100", cols="10"):
        ws = FakeWorksheet(title)
        self._sheets.append(ws)
        return ws

    @property
    def sheet1(self):
        return self._sheets[0]


class FakeAPI:
    """Records every order call; serves configured positions, orders and quotes."""

    def __init__(self):
        self.submitted = []
        self.cancelled = []
        self.positions = []
        self.open_orders = []
        self.closed_orders = []
        self.quotes = {}
        self.assets = {}
        self.account = NS(account_number="PA0V9TEST", equity="100000", last_equity="100000",
                          daytrade_count=0, cash="100000")
        self._n = 0

    def submit_order(self, **kw):
        self._n += 1
        self.submitted.append(kw)
        return NS(id=f"ord-{self._n}", client_order_id=kw.get("client_order_id"), **{k: v for k, v in kw.items() if k != "client_order_id"})

    def cancel_order(self, oid):
        self.cancelled.append(oid)
        self.open_orders = [o for o in self.open_orders if o.id != oid]

    def list_positions(self):
        return list(self.positions)

    def get_position(self, symbol):
        for p in self.positions:
            if p.symbol == symbol:
                return p
        raise KeyError(symbol)

    def list_orders(self, status="open", **kw):
        return list(self.open_orders) if status == "open" else list(self.closed_orders)

    def get_asset(self, symbol):
        if symbol in self.assets:
            return self.assets[symbol]
        raise KeyError(symbol)

    def get_latest_quote(self, symbol):
        if symbol not in self.quotes:
            raise RuntimeError("no quote")
        bid, ask = self.quotes[symbol]
        return NS(bp=bid, ap=ask)

    def get_latest_crypto_quotes(self, symbols, loc):
        return {s: NS(bp=self.quotes[s][0], ap=self.quotes[s][1]) for s in symbols if s in self.quotes}

    def get_clock(self):
        return NS(is_open=True, next_close=None)

    def get_account(self):
        return self.account


@pytest.fixture
def bot(monkeypatch):
    """bot.py with a fresh fake broker and cleared per-run state."""
    b = bot_module
    fake = FakeAPI()
    monkeypatch.setattr(b, "api", fake)
    monkeypatch.setattr(b.time, "sleep", lambda *_: None)
    for name in ["spreadsheet", "core_sheet", "momentum_sheet", "crypto_sheet", "discovery_sheet",
                 "mean_rev_sheet", "small_cap_sheet", "commodities_sheet", "defense_sheet",
                 "tail_hedge_sheet", "predator_sheet", "closed_sheet", "slippage_sheet",
                 "intent_sheet", "config_sheet"]:
        monkeypatch.setattr(b, name, None)
    b.POSITION_ENGINE.clear()
    b.INTENT_MAP.clear()
    b.PENDING_INTENT_ROWS.clear()
    b.EXITED_THIS_RUN.clear()
    b.fake = fake
    yield b
    b.POSITION_ENGINE.clear()
    b.INTENT_MAP.clear()
    b.PENDING_INTENT_ROWS.clear()


def position(symbol, qty, entry, live, market_value=None, qty_available=None):
    return NS(symbol=symbol, qty=str(qty), qty_available=str(qty_available if qty_available is not None else qty),
              avg_entry_price=str(entry), current_price=str(live),
              market_value=str(market_value if market_value is not None else float(qty) * float(live)),
              unrealized_pl="0", unrealized_plpc="0")
