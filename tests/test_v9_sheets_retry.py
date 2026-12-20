"""v9: a temporary Google Sheets outage is retried; real setup errors are not."""
import pytest

from conftest import FakeAPIError


def _flaky(bot, monkeypatch, errors):
    """Make _setup_spreadsheet_once raise the given errors in turn, then succeed."""
    calls = {"n": 0}
    waits = []

    def once():
        calls["n"] += 1
        if errors:
            raise errors.pop(0)
        return "SHEET"

    monkeypatch.setattr(bot, "_setup_spreadsheet_once", once)
    monkeypatch.setattr(bot.time, "sleep", lambda s: waits.append(s))
    return calls, waits


def test_503_twice_then_success(bot, monkeypatch):
    def wrapped():  # what the real code raises: FatalSetupError from the APIError
        try:
            raise FakeAPIError(503, "The service is currently unavailable.")
        except FakeAPIError as e:
            return bot.FatalSetupError(f"Google Sheets connection failed: {e}")

    errs = []
    for _ in range(2):
        e = wrapped()
        e.__cause__ = FakeAPIError(503)
        errs.append(e)
    calls, waits = _flaky(bot, monkeypatch, errs)
    assert bot.setup_spreadsheet() == "SHEET"
    assert calls["n"] == 3
    assert waits == [20, 60]


def test_unwrapped_429_from_worksheet_call_is_retried(bot, monkeypatch):
    calls, waits = _flaky(bot, monkeypatch, [FakeAPIError(429)])
    assert bot.setup_spreadsheet() == "SHEET"
    assert calls["n"] == 2 and waits == [20]


def test_gives_up_after_three_outages(bot, monkeypatch):
    calls, waits = _flaky(bot, monkeypatch, [FakeAPIError(503) for _ in range(5)])
    with pytest.raises(FakeAPIError):
        bot.setup_spreadsheet()
    assert calls["n"] == 3 and waits == [20, 60]


@pytest.mark.parametrize("err", [
    FakeAPIError(403, "permission denied"),
    FakeAPIError(404, "not found"),
])
def test_permanent_api_errors_stop_at_once(bot, monkeypatch, err):
    calls, waits = _flaky(bot, monkeypatch, [err])
    with pytest.raises(FakeAPIError):
        bot.setup_spreadsheet()
    assert calls["n"] == 1 and waits == []


def test_wrong_spreadsheet_is_never_retried(bot, monkeypatch):
    calls, waits = _flaky(bot, monkeypatch, [bot.FatalSetupError("This is v8.8's spreadsheet")])
    with pytest.raises(bot.FatalSetupError):
        bot.setup_spreadsheet()
    assert calls["n"] == 1 and waits == []


def test_network_drop_is_retried(bot, monkeypatch):
    import requests
    calls, waits = _flaky(bot, monkeypatch, [requests.exceptions.ConnectionError("reset")])
    assert bot.setup_spreadsheet() == "SHEET"
    assert calls["n"] == 2


def test_real_wrapper_chains_the_cause(bot, monkeypatch):
    """open_spreadsheet failing with 503 inside the real setup is seen as temporary."""
    def boom():
        raise FakeAPIError(503)
    monkeypatch.setattr(bot, "open_spreadsheet", boom)
    with pytest.raises(bot.FatalSetupError) as ei:
        bot._setup_spreadsheet_once()
    assert bot._is_transient_sheets_error(ei.value)
