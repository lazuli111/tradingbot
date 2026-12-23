import pandas as pd
import pytest

from bot.order_limits import MarketLimits
from experiments.capacity_replay import STEP, Scenario, replay


def run(rows, *, risk=.01, capital=500, cost=0, delay=0, confirm=False):
    # Two warmup bars followed by bars [0, end). No exposure before the first open.
    warmup = [(100, 100, 100, 100, 0, 0, 2)] * 2
    frame = pd.DataFrame(warmup + rows, index=range(-2*STEP, len(rows)*STEP, STEP),
                         columns="open high low close funding signal dist".split())
    return replay({"BTCUSDT": frame}, {"BTCUSDT": MarketLimits(.01, .01, 10000, 5)},
                  0, len(rows)*STEP, Scenario(capital, risk, 1, cost=cost, delay=delay, confirm=confirm))


def test_next_open_settlements_and_close_costs():
    bars = [(100, 150, 100, 150, 0, 1, 2), (150, 160, 150, 160, .1, 1, 2), (160, 165, 160, 165, .01, 1, 2)]
    # Entry size 2.5, today's new entry does not pay the settlement at its own open.
    stats = run(bars)
    assert stats["net_pct"] == pytest.approx((2.5 * 15 - 2.5 * 160 * .01) / 5)
    assert stats["funding"] == -4
    assert run(bars, cost=.001)["net_pct"] < stats["net_pct"]
    assert run(bars, delay=1)["net_pct"] == pytest.approx(2.5)
    assert run(bars, confirm=True)["net_pct"] == pytest.approx(2.5)


def test_stop_not_reentered_and_subminimum_signal_skipped():
    bars = [(100, 100, 100, 100, 0, 1, 2), (100, 100, 95, 100, 0, 1, 2), (100, 120, 99, 120, 0, 1, 2)]
    normal = run(bars)
    assert normal["net_pct"] == pytest.approx(-1)
    assert normal["closed"] == 1
    tiny = run(bars, capital=5)
    assert tiny["btc_limited"] == tiny["btc_signals"] == 1
    assert tiny["closed"] == tiny["net_pct"] == 0


def test_drawdown_halts_future_trades():
    bars = [(100, 100, 100, 100, 0, 1, 1), (100, 100, 100, 100, 0, 1, 1),
            (65, 65, 60, 60, 0, -1, 1), (60, 110, 60, 110, 0, 1, 1)]
    result = run(bars)
    assert result["halted"]
    assert result["closed"] == 1
    assert result["dd_pct"] == pytest.approx(-35)
