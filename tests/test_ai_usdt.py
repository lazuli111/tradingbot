"""No network, account, local report or data cache is used in these checks."""
import json
from dataclasses import replace

import numpy as np
import pandas as pd
import pytest

from bot.order_limits import MarketLimits
from experiments.ai_usdt import (
    BAR, BLACKOUT, DAY, LEVERS, NORMAL, PORTFOLIOS, SPLIT, START, STEP,
    Case, Market, features, read_bars, run, size_order, stamp,
)
from experiments.band_study import band_direction
from experiments.chop_events import episodes, summary as event_summary
from experiments.chop_policy import schedules
from experiments.equity_sessions import decisions, next_day
from experiments.regime_study import plans, regime, reversion
from experiments.semiconductor_study import rotation
from experiments.target_study import progress


LIMITS = MarketLimits(.01, .01, 100_000, 5)


@pytest.mark.parametrize("offset", [0, STEP])
def test_pause_only_after_the_last_close(offset):
    idx = START + np.arange(25)*DAY
    active = pd.Series(False, index=idx)
    active.iloc[5:20] = True
    half = {int(t)+offset: .5 if i and active.iloc[i-1] else 1.
            for i, t in enumerate(idx)}
    rules = schedules(active, half, actual=bool(offset))
    assert rules["staged"][idx[19]+offset] == .5
    assert rules["staged"][idx[20]+offset] == 0
    assert rules["staged"][idx[21]+offset] == 1
    assert rules["wait"][idx[19]+offset] == 0
    assert rules["half"][idx[20]+offset] == .5
    assert rules["trend"] is None


def test_chop_windows_use_next_open_and_only_twenty_complete_sessions():
    idx = START + np.arange(60)*DAY + 13*3_600_000
    state = pd.Series(False, index=idx)
    state.iloc[1:5] = True
    state.iloc[6:29] = True
    state.iloc[32] = True
    state.iloc[45] = True
    seen = list(episodes(state, START, START+60*DAY, actual=True))
    onset = [x for x in seen if x[0] == "onset"]
    assert [x[2] for x in onset] == [idx[2]+STEP, idx[33]+STEP]
    assert onset[0][3] == START+21*DAY+21*3_600_000
    persistent = [x for x in seen if x[0] == "persistent"]
    assert len(persistent) == 1 and persistent[0][2] == idx[20]+STEP
    # No signal on an incomplete final session and no partial forward window.
    assert not list(episodes(state.iloc[:21], START, START+60*DAY))
    assert not list(episodes(state, START, onset[0][3]-STEP))
    with pytest.raises(ValueError):
        list(episodes(state.iloc[::-1], START, START+60*DAY))


def test_event_summary_pairs_same_name_and_counts_one_date():
    data = []
    for ticker, baseline, change in (("x", 1, 100), ("y", 5, -1), ("z", 10, -2)):
        for policy, r in (("trend", baseline), ("half", baseline+change)):
            data.append(dict(proxy=True, trigger="onset", leverage=2, stock_risk=3, event="2024-01-05",
                             policy=policy, candidate=ticker, ret=r, dd=-3., stock_net=0., goal_pct=5))
    dates, stats = event_summary(pd.DataFrame(data))
    assert len(dates) == 2
    half = stats[stats.policy == "half"].iloc[0]
    assert half.events == 1 and half.net_median == 8
    assert half.ret_delta == -1 and half.improved_return == 0
    with pytest.raises(ValueError, match="missing paired"):
        event_summary(pd.DataFrame(data[1:]))


def prices(n=330, first=10, last=100):
    index = START + np.arange(n) * DAY + 13_500_000
    close = np.linspace(first, last, n)
    return pd.DataFrame(dict(open=close, high=close+1, low=close-1, close=close), index=index)


def flat(n, op=100):
    return Market(LIMITS, {}, {}, [[op]*6 for _ in range(n)], 1e6)


def simulate(m, case=None, start=START, sessions=None, **kwargs):
    case = case or Case("nvda")
    days = sessions or {start: {"NVDA": ("NVDA", 1, .10)}}
    return run({"NVDA": m}, case, start, start+len(m.bars)*STEP, start, sessions=days, **kwargs)


def test_doubling_progress_and_limits():
    assert progress(1300, 365) == 2600
    assert progress(1300, 0) == 1300
    assert progress(1300, 248+1/3) == pytest.approx(2083.309, abs=.01)
    for w in PORTFOLIOS.values():
        assert sum(w.values()) == pytest.approx(1)
    for x in (0, -1, np.inf, np.nan):
        with pytest.raises(ValueError):
            Case("nvda", capital=x)
    with pytest.raises(ValueError):
        Case("crypto", 4)
    with pytest.raises(ValueError):
        Case("nvda", sizing="fixed", stock_risk=2)


def test_closed_four_hour_candles_only():
    h = prices()
    h.index = START + np.arange(len(h)) * BAR // 4
    end = START + 66 * BAR
    first = features(h)
    h.loc[end:, "close"] = 1e5
    pd.testing.assert_frame_equal(first.loc[:end], features(h).loc[:end])
    assert first.index[-1] == START + 82*BAR


def test_daily_signals_and_regime_never_use_todays_close():
    f = prices()
    copy = f.copy()
    copy.iloc[-1] = [15., 20., 10., 16.]
    assert next_day(f).iloc[-1].equals(next_day(copy).iloc[-1])
    assert band_direction(f).iloc[-1] == band_direction(copy).iloc[-1]
    s1, s2 = regime(f.close), regime(copy.close)
    pd.testing.assert_frame_equal(s1.iloc[:-1], s2.iloc[:-1])
    assert s1.threshold.iloc[-1] == s2.threshold.iloc[-1]
    p1, p2 = plans({"NVDA": f}, "nvda", s1, "hybrid"), plans({"NVDA": copy}, "nvda", s2, "hybrid")
    assert p1 == p2
    assert f.index[-1]+STEP in p1[0]


def test_state_measured_using_prior_history_and_flat_sma():
    s = prices(365)
    s["close"] = 100 + np.sin(np.arange(len(s)))
    s.iloc[-20:, 3] = np.resize([80, 120], 20)
    state = regime(s.close)
    assert state.chop.iloc[-1]
    assert state.efficiency.iloc[-1] < .3
    flat_history = regime(pd.Series([100.]*365))
    assert not flat_history.chop.any()
    assert not reversion(s.close, pd.Series(False, index=s.index)).any()


def test_inverse_etfs_are_mutually_exclusive_and_long_only():
    frames = {"SOXX": prices(first=100, last=10), "SOXL": prices(), "SOXS": prices()}
    plan = decisions(frames, "switch")
    assert plan[max(plan)]["SWITCH"][:2] == ("SOXS", 1)
    frames["SOXX"] = prices()
    plan = decisions(frames, "switch")
    assert plan[max(plan)]["SWITCH"][:2] == ("SOXL", 1)
    assert all(len(r) == 1 for r in plan.values())


def test_rotation_never_duplicates_a_pick_or_uses_declining_stocks():
    frames = {"A": prices(last=400), "B": prices(last=300), "C": prices(first=100, last=10)}
    plan = rotation(frames, ("A", "B", "C"))
    assert {x[0] for x in plan[max(plan)].values() if x[1]} == {"A", "B"}
    for choices in plan.values():
        active = [x[0] for x in choices.values() if x[1]]
        assert len(active) == len(set(active)) <= 2


def test_funding_sign_fee_slippage_and_mark_reconciliation():
    m = flat(4)
    m.funding = {START: 50, START+STEP: 1.2}
    for side in (1, -1):
        plan = {START: {"NVDA": ("NVDA", side, .10)}}
        r, trades, v, b = simulate(m, sessions=plan)
        t = trades[0]
        assert not b and len(trades) == 1
        assert t["funding"] == pytest.approx(-side*1.2*t["quantity"])
        assert t["gross"] == pytest.approx(-.2*t["quantity"])
        assert t["fees"] == pytest.approx(.1*t["quantity"])
        assert v[-1] == pytest.approx(r["capital"] + t["net"])
        assert r["net"] == pytest.approx(t["gross"]+t["funding"]-t["fees"])


def test_no_pnl_from_unknown_future_mark():
    m = flat(4)
    p = simulate(m, close_end=False)
    m.bars[-1] = [155]*6
    q = simulate(m, close_end=False)
    assert p[3]["NVDA"].qty == q[3]["NVDA"].qty
    np.testing.assert_array_equal(p[2][:-1], q[2][:-1])


def test_cash_ceiling_and_pre_split_units():
    case = Case("sndk", 3, stock_risk=3, cash_stocks=True)
    for t in (SPLIT-STEP, SPLIT):
        qty = size_order("SNDK", t, 101, LIMITS, .25, 1300, 5000, .001, case)
        assert 0 < qty*101 <= 1300*.25*.95
        step = .08 if t < SPLIT else .01
        assert qty / step == pytest.approx(round(qty / step))
    assert size_order("NVDA", START, 100, LIMITS, 1, 1300, 4, 2, case) == 0
    # Leverage ceilings alone do not increase a small risk-sized trade.
    q = [size_order("BTC", START, 50, LIMITS, .5, 1300, 2000, 4, Case("crypto", z, "cap"))
         for z in LEVERS]
    assert len(set(q)) == 1


def test_split_adjustment_blackout_and_duplicate_detection(tmp_path):
    bars = [[t, p, p, p, p, 1] for t, p in [(SPLIT-STEP, 800), (SPLIT, 100)]]
    file = tmp_path / "test.json"
    file.write_text(json.dumps(bars))
    assert read_bars(tmp_path, "test", STEP, True).close.tolist() == [100, 100]
    file.write_text(json.dumps([bars[0]]*2))
    with pytest.raises(ValueError):
        read_bars(tmp_path, "test", STEP)
    begin = BLACKOUT-STEP
    m = flat((NORMAL-begin)//STEP+2)
    sess = {t: {"SNDK": ("SNDK", 1, .1)} for t in range(begin, NORMAL+STEP, STEP)}
    _, fills, *_ = run({"SNDK": m}, Case("sndk"), begin, NORMAL+STEP, begin, sessions=sess)
    assert len(fills) == 2 and fills[0]["reason"] == "split"
    assert fills[0]["exit"] == stamp(BLACKOUT) and fills[1]["entry"] == stamp(NORMAL)


def test_gap_can_exceed_twenty_percent_and_guard_latches():
    m = flat(6)
    m.bars[1] = [65]*6
    session = {START+i*STEP: {"NVDA": ("NVDA", (-1)**(i//2), .10)} for i in range(6)}
    r, trades, v, b = simulate(m, Case("nvda", sizing="fixed"), sessions=session)
    assert r["halted"] == stamp(START+STEP)
    assert r["dd"] < -20 and not b and len(trades) == 1
    assert trades[0]["exit_price"] < 65
    assert all(v[2:] == v[-1])


def test_zero_scale_allows_exit_and_defers_reversal():
    m = flat(4)
    session = {START+i*STEP: {"NVDA": ("NVDA", 1 if i == 0 else -1, .1)} for i in range(3)}
    scale = {START: 1, START+STEP: 0, START+2*STEP: .5}
    _, tr, *_ = simulate(m, sessions=session, stock_scale=scale)
    assert tr[0]["exit"] == stamp(START+STEP)
    assert tr[1]["entry"] == stamp(START+2*STEP)
    assert tr[1]["direction"] == "short" and tr[1]["quantity"] <= tr[0]["quantity"]*.5


def test_stop_blocks_immediate_reentry_and_trailing_never_loosens():
    m = flat(5)
    m.bars[1] = [125]*6
    m.bars[2] = [120]*6
    m.bars[3] = [116, 112, 116, 117, 110, 112]
    m.bars[4] = [120]*6
    session = {START+i*STEP: {"NVDA": ("NVDA", 1, .1)} for i in range(5)}
    base = Case("nvda")
    _, fixed, *_ = simulate(m, base, sessions=session)
    _, trail, *_ = simulate(m, replace(base, trail_stocks=True), sessions=session)
    assert len(trail) == 1 and trail[0]["reason"] == "stop"
    assert trail[0]["exit_price"] == pytest.approx(112.5*.999)
    assert len(fixed) == 1 and fixed[0]["reason"] == "end"


def test_trim_preserves_cost_basis_and_lot_and_reconciles_funding():
    m = flat(4)
    m.bars[1] = [220]*6
    m.bars[2] = [205]*6
    m.bars[3] = [204]*6
    m.funding = {START+STEP: .5, START+2*STEP: -.2}
    schedule = {START + i*STEP: {"NVDA": ("NVDA", 1, .15)} for i in range(4)}
    case = Case("nvda", 2, sizing="fixed", cash_stocks=True, trim_stocks=True)
    r, tr, _, _ = simulate(m, case, sessions=schedule)
    assert len(tr) == 2
    cut, tail = tr
    assert cut["reason"] == "trim" and tail["reason"] == "end"
    assert cut["quantity"] + tail["quantity"] == pytest.approx(12.35)
    assert cut["entry_price"] == tail["entry_price"]
    assert r["funding"] == pytest.approx(-12.35*.5 + .2*tail["quantity"])
    assert r["fees"] == pytest.approx(sum(f["fees"] for f in tr))
    assert r["net"] == pytest.approx(sum(f["net"] for f in tr))
    with pytest.raises(ValueError):
        Case("nvda", trim_stocks=True)


def test_stop_and_reduced_risk_never_open_in_the_split_blackout():
    begin = BLACKOUT
    m = flat(3)
    sessions = {begin: {"first": ("SNDK", 1, .05)}}
    _, fills, _, book = run({"SNDK": m}, Case("chips"), begin, begin+STEP, begin,
                             sessions=sessions, allocations={"first": 1.})
    assert not fills and not book
