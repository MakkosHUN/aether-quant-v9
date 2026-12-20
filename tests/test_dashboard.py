"""Runs dashboard.py headless with Streamlit's test runner and fake services."""
import sys
from types import SimpleNamespace as NS

import pandas as pd
import pytest

import conftest  # installs the fake alpaca / gspread / google modules  # noqa: F401
from conftest import ROOT

st_testing = pytest.importorskip("streamlit.testing.v1")
import streamlit as st  # noqa: E402

PASSWORD = "test-only-password"


class DashAPI:
    calls = []

    def __init__(self, *a, **k):
        pass

    def get_account(self):
        return NS(account_number=DashAPI.account_number, equity="100500", last_equity="100000",
                  cash="60000", buying_power="200000", daytrade_count=0)

    def get_clock(self):
        return NS(is_open=False, next_close=None)

    def list_positions(self):
        return [NS(symbol="BTCUSD", qty="0.01", avg_entry_price="90000", current_price="91000",
                   market_value="910", unrealized_pl="10", unrealized_plpc="0.011")]

    def list_orders(self, **k):
        return []

    def get_portfolio_history(self, **k):
        return NS(df=pd.DataFrame())

    def close_position(self, sym):
        DashAPI.calls.append(("close_position", sym))

    def close_all_positions(self):
        DashAPI.calls.append(("close_all_positions",))

    def cancel_all_orders(self):
        DashAPI.calls.append(("cancel_all_orders",))

    def submit_order(self, **k):
        DashAPI.calls.append(("submit_order", k))


class FakeYTicker:
    def __init__(self, sym):
        self.options = []

    def history(self, *a, **k):
        return pd.DataFrame()


@pytest.fixture
def app(monkeypatch):
    import alpaca_trade_api
    import yfinance
    monkeypatch.setattr(alpaca_trade_api, "REST", DashAPI, raising=False)
    monkeypatch.setattr(yfinance, "Ticker", FakeYTicker, raising=False)
    monkeypatch.setattr(yfinance, "download", lambda *a, **k: pd.DataFrame(), raising=False)
    DashAPI.calls = []
    DashAPI.account_number = "PA0V9TEST"
    st.cache_data.clear()
    st.cache_resource.clear()

    def make(secrets=None, query=None):
        at = st_testing.AppTest.from_file(str(ROOT / "dashboard.py"), default_timeout=60)
        for k, v in (secrets or {}).items():
            at.secrets[k] = v
        for k, v in (query or {}).items():
            at.query_params[k] = v
        return at
    return make


BASE_SECRETS = {"APCA_API_KEY_ID": "k", "APCA_API_SECRET_KEY": "s", "ALPACA_ACCOUNT_NUMBER": "PA0V9TEST"}


def _all_text(at):
    parts = []
    for kind in ("markdown", "caption", "error", "info", "warning", "success", "title", "header", "subheader"):
        parts += [str(getattr(e, "value", "")) for e in getattr(at, kind)]
        parts += [str(getattr(e, "value", "")) for e in getattr(at.sidebar, kind)]
    return "\n".join(parts)


def test_renders_without_errors_and_is_labelled_v9(app):
    at = app(BASE_SECRETS).run()
    assert not at.exception, at.exception
    assert "v9 TEST" in _all_text(at)


def test_no_admin_controls_without_password(app):
    at = app(BASE_SECRETS).run()
    assert not at.exception
    text = _all_text(at)
    assert "ADMIN_PASSWORD is not set" in text
    assert not any("Liquidate" in b.label for b in at.sidebar.button)


def test_url_admin_parameter_no_longer_works(app):
    at = app({**BASE_SECRETS, "ADMIN_PASSWORD": PASSWORD}, query={"admin": "any-value"}).run()
    assert not at.exception
    assert not any("Liquidate" in b.label for b in at.sidebar.button)


def test_password_login_shows_admin_controls(app):
    at = app({**BASE_SECRETS, "ADMIN_PASSWORD": PASSWORD}).run()
    at.sidebar.text_input[0].input("wrong")
    at.sidebar.button[0].click().run()
    assert not any("Liquidate" in b.label for b in at.sidebar.button)
    at.sidebar.text_input[0].input(PASSWORD)
    at.sidebar.button[0].click().run()
    assert not at.exception, at.exception
    assert any("Liquidate" in b.label for b in at.sidebar.button)
    assert not any(e.label == "Select Asset:" for e in at.sidebar.selectbox)  # manual order desk removed


def test_discord_liquidate_link_does_nothing(app):
    at = app(BASE_SECRETS, query={"discord_cmd": "liquidate_crypto"}).run()
    assert not at.exception
    assert DashAPI.calls == []


def test_wrong_account_disables_emergency_controls(app):
    DashAPI.account_number = "PA0OLD88"
    at = app({**BASE_SECRETS, "ADMIN_PASSWORD": PASSWORD}).run()
    at.sidebar.text_input[0].input(PASSWORD)
    at.sidebar.button[0].click().run()
    assert not at.exception, at.exception
    assert "not this dashboard's account" in _all_text(at)
    arm = [c for c in at.sidebar.checkbox if "Arm Emergency" in c.label]
    assert arm and arm[0].disabled


def test_v10_dashboard_label_and_marker_check(app):
    at = app({**BASE_SECRETS, "INSTANCE_TAG": "aether-quant-v10"}).run()
    assert not at.exception, at.exception
    assert "v10 OFFICIAL" in _all_text(at)
