"""Prior-close data must be validated without touching an account or reading a live intraday row."""

from datetime import date, timedelta
from math import sin

import pytest

from experiments.ai_usdt import DAY, STEP, ms
from growth import signals
from growth.store import load

TS = ms("2026-12-23 14:35")
START = TS - 10 * DAY
TODAY = date(2026, 12, 23)


def history(name, partial=True):
    # 2025 is before the built-in calendar. Use synthetic weekdays only for indicator warmup.
    dates = [TODAY - timedelta(days=i) for i in range(520, 0, -1)]
    dates = [d for d in dates if (d.weekday() < 5 if d.year < 2026 else signals.market_day(d))]
    close = [100.0 + i * 0.02 + 2 * sin(i / 9) for i in range(len(dates))]
    quotes = dict(open=close[:], close=close[:], high=[p + 1 for p in close], low=[p - 1 for p in close])
    if partial:
        dates.append(TODAY)
        for col in quotes.values():
            col.append(None)
        close.append(None)
    return dict(
        meta=dict(symbol=name, currency="USD"),
        timestamp=[signals.open_ms(d) // 1000 for d in dates],
        indicators=dict(quote=[quotes], adjclose=[dict(adjclose=close)]),
    )


def test_same_day_missing_ohlc_is_ignored_and_previous_close_used(tmp_path, monkeypatch):
    seen = []

    def source(name, **options):
        seen.append(options["period2"])
        return dict(chart=dict(result=[history(name)]))

    monkeypatch.setattr(signals, "public", source)
    actual = signals.stocks(tmp_path, START, TS, ("NVDA", "SNDK"))
    assert seen == [ms("2026-12-23 05:00") // 1000] * 3
    assert actual["NVDA"]["previous"] == "2026-12-22"
    assert actual["NVDA"]["close"] == history("NVDA")["indicators"]["quote"][0]["close"][-2]
    assert actual["NVDA"]["ts"] == TS and actual["NVDA"]["side"] in (-1, 1)
    for ticker in ("SOXX", "NVDA", "SNDK"):
        raw = load(tmp_path / f"{ticker}-daily.json")
        assert raw["timestamp"][-1] * 1000 == TS - STEP - DAY


@pytest.mark.parametrize(
    "defect", ["bad_prior", "unsorted", "missing", "split", "length", "symbol", "currency"]
)
def test_does_not_fill_invalid_completed_sessions(tmp_path, defect):
    raw = history("SOXX")
    if defect == "bad_prior":
        raw["indicators"]["quote"][0]["close"][-2] = None
    elif defect == "unsorted":
        raw["timestamp"][-2:] = raw["timestamp"][-2:][::-1]
    elif defect == "missing":
        raw["timestamp"][-2] -= DAY // 1000
    elif defect == "split":
        raw["events"] = {"splits": {"x": {"date": TS // 1000}}}
    elif defect == "length":
        raw["indicators"]["quote"][0]["low"].pop()
    elif defect == "symbol":
        raw["meta"]["symbol"] = "OTHER"
    else:
        raw["meta"]["currency"] = "EUR"
    with pytest.raises(ValueError):
        signals.validated_frame(tmp_path, "SOXX", START, TODAY, raw)


def test_prepared_session_uses_only_matching_date_and_anchor(tmp_path, monkeypatch):
    seen = []

    def source(name, anchor, day):
        seen.append(name)
        return history(name)

    monkeypatch.setattr(signals, "daily_source", source)
    for ts in (TS - 5 * STEP, TS - STEP, TS):
        signals.prepare_session(tmp_path, START, ts, ("NVDA",))
    assert seen == []
    for ts in (TS - 4 * STEP, TS - 3 * STEP, TS - 2 * STEP):
        signals.prepare_session(tmp_path, START, ts, ("NVDA",))
    assert seen == ["SOXX", "NVDA"]
    assert not list(tmp_path.glob("decision-*.json"))

    def offline(*args):
        raise TimeoutError("feed unavailable")

    monkeypatch.setattr(signals, "daily_source", offline)
    assert signals.stocks(tmp_path, START, TS, ("NVDA",))["NVDA"]["ts"] == TS
    for anchor, ts in [(START, TS + DAY), (START - DAY, TS)]:
        with pytest.raises(TimeoutError):
            signals.stocks(tmp_path, anchor, ts, ("NVDA",))


def test_full_prior_session_removed_from_all_columns_is_rejected(tmp_path):
    raw = history("SOXX", partial=False)
    del raw["timestamp"][-10]
    for values in raw["indicators"]["quote"][0].values():
        del values[-10]
    del raw["indicators"]["adjclose"][0]["adjclose"][-10]
    with pytest.raises(ValueError, match="missing or suspect"):
        signals.validated_frame(tmp_path, "SOXX", START, TODAY, raw)


def test_optional_warmup_failure_cannot_block_processing_or_leak_content(tmp_path, monkeypatch, capsys):
    def offline(*args):
        raise TimeoutError("contents of response")

    monkeypatch.setattr(signals, "daily_source", offline)
    signals.prepare_session(tmp_path, START, TS - 2 * STEP, ("NVDA",))
    out = capsys.readouterr().out
    assert "prior-unavailable" in out and "contents of response" not in out
    assert not list(tmp_path.glob("*-prior.json"))
