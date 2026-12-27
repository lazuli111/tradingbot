"""Offline only. No private rules, exchange connections or clock dependencies."""

import json
from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

from bot.order_limits import MarketLimits
from experiments import demo_compare as dc
from experiments.ai_usdt import STEP, Market, ms
from growth.signals import market_day, open_ms

SATURDAY = ms("2026-12-26")
MONDAY_OPEN = open_ms(date(2026, 12, 28))


def synthetic_rules():
    return {
        s + "USDT": {
            "symbol": s + "USDT",
            "status": "TRADING",
            "marginAsset": "USDT",
            "contractType": "PERPETUAL" if s in dc.CRYPTO else "TRADIFI_PERPETUAL",
            "filters": [
                {"filterType": f, "stepSize": ".01", "minQty": ".01", "maxQty": "1000"}
                for f in ("LOT_SIZE", "MARKET_LOT_SIZE")
            ]
            + [{"filterType": "MIN_NOTIONAL", "notional": "5"}],
        }
        for s in dc.ASSETS
    }


def markets(n=3):
    return {
        s: Market(
            MarketLimits(0.1, 0.1, 100, 5), {SATURDAY: (1, 10.0)}, {}, [[100.0] * 6 for _ in range(n)], 1e6
        )
        for s in dc.ASSETS
    }


def histories():
    dates = (date(2026, 12, 28) - timedelta(days=n) for n in range(500, -1, -1))
    index = [open_ms(d) for d in dates if (d.weekday() < 5 if d.year < 2026 else market_day(d))]
    close = np.linspace(100, 150, len(index)) + np.sin(np.arange(len(index)))
    df = pd.DataFrame({"open": close, "high": close + 1, "low": close - 1, "close": close}, index=index)
    return {"NVDA": df.copy(), "SOXX": df.copy()}


def actions(at, side=1):
    return {
        policy: ({at: {"NVDA": ("NVDA", side, 0.10)}}, {at: scale})
        for policy, scale in (("trend", 1.0), ("half", 0.5), ("wait", 0.0), ("hybrid", 0.5))
    }


def test_demo_rules_leave_original_market_unchanged():
    public = markets()
    demo = dc.demo_limits(public, synthetic_rules())
    assert set(demo) == set(dc.ASSETS)
    assert demo["BTC"].limits.step == 0.01 and public["BTC"].limits.step == 0.1
    assert demo["SOL"].bars is public["SOL"].bars


@pytest.mark.parametrize(
    "field,value",
    [("status", "CLOSED"), ("symbol", "SNDKUSDT"), ("marginAsset", "USDC"), ("contractType", "PERPETUAL")],
)
def test_reject_mismatched_demo_instruments(field, value):
    data = synthetic_rules()
    data["NVDAUSDT"][field] = value
    with pytest.raises(ValueError, match="invalid Demo instrument"):
        dc.demo_limits(markets(), data)


def test_prior_close_is_required_and_today_cannot_change_the_signal():
    a = MONDAY_OPEN + STEP
    daily = histories()
    original = dc.schedules(daily, a, a + STEP)
    for df in daily.values():
        df.iloc[-1] = [600.0, 601.0, 599.0, 600.0]
    assert dc.schedules(daily, a, a + STEP) == original
    assert list(original["half"][0]) == [a]
    bad = {s: df.drop(df.index[-2]) for s, df in daily.items()}
    with pytest.raises(ValueError, match="missing underlying session"):
        dc.schedules(bad, a, a + STEP)
    missing_old = {s: df.drop(df.index[-50]) for s, df in daily.items()}
    with pytest.raises(ValueError, match="missing underlying session"):
        dc.schedules(missing_old, a, a + STEP)
    with pytest.raises(ValueError, match="sessions disagree"):
        dc.schedules({**daily, "SOXX": bad["SOXX"]}, a, a + STEP)
    with pytest.raises(ValueError, match="daily warmup"):
        dc.schedules({s: df.tail(75) for s, df in daily.items()}, a, a + STEP)


@pytest.mark.parametrize("side", [-1, 1])
def test_zero_cash_signal_and_half_size_keep_the_same_crypto_allocation(side):
    universe = dc.demo_limits(markets(), synthetic_rules())
    # An unused later bar must not leak into the marked result.
    universe["NVDA"].bars[-1] = [999.0] * 6
    r = dc.replay(universe, actions(SATURDAY + STEP, side), SATURDAY, SATURDAY + 2 * STEP, SATURDAY)
    assert r["half"]["open"] == 3
    assert r["wait"] == r["crypto_same"]
    assert r["original"]["open"] == 2
    assert r["original"]["by_asset"]["BTC"] < r["crypto_same"]["by_asset"]["BTC"]
    assert r["half"]["by_asset"]["SOL"] == r["crypto_same"]["by_asset"]["SOL"]
    # With 1,300 capital and a 10% stop, half risk buys 1.29 units after crypto costs.
    fill = 100 * (1 + side * 0.001)
    assert r["half"]["by_asset"]["NVDA"] == pytest.approx(1.29 * (side * (100 - fill) - 0.0005 * fill))
    assert r["trend"]["by_asset"]["NVDA"] < r["half"]["by_asset"]["NVDA"] < 0
    assert r["stress_half"]["by_asset"]["NVDA"] < r["half"]["by_asset"]["NVDA"]
    for x in r.values():
        assert set(x["by_asset"]) == set(dc.ASSETS)
        assert sum(x["by_asset"].values()) == pytest.approx(x["equity"] - 1300)
    json.dumps(r, allow_nan=False)


def test_weekend_no_stocks_and_higher_cost_are_independent(monkeypatch):
    universe = markets()
    monkeypatch.setattr(dc, "market", lambda cache, n, start, end: universe[n])
    monkeypatch.setattr(dc, "adjusted_daily", lambda cache, n: histories()[n])
    result = dc.compare(None, synthetic_rules(), SATURDAY, SATURDAY + 3 * STEP, sensitivity=True)
    assert result["choppy"] == result["stock_sessions"] == 0
    assert result["variants"]["half"] == result["variants"]["crypto_same"]
    base = result["variants"]["half"]
    assert result["sensitivity"]["cost2"]["half"]["fees"] > base["fees"]
    assert result["sensitivity"]["delay5"]["half"]["open"] == 2
    assert result["sensitivity"]["severe"]["half"]["by_asset"]["NVDA"] == 0
    assert universe["NVDA"].annual_carry == 0 and universe["BTC"].limits.step == 0.1
    assert (
        dc.compare(None, synthetic_rules(), SATURDAY, SATURDAY + 3 * STEP)["variants"] == result["variants"]
    )
    json.dumps(result, allow_nan=False)


def test_bad_time_or_capital_never_yields_a_replay():
    with pytest.raises(ValueError, match="five-minute"):
        dc.compare(None, {}, SATURDAY + 1, SATURDAY + STEP)
    with pytest.raises(ValueError, match="invalid replay inputs"):
        dc.replay({}, {}, SATURDAY, SATURDAY + STEP, SATURDAY, float("nan"))
