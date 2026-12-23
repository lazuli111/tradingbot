"""A high-volatility, low-efficiency check for US semiconductor equity perps.

No network I/O. The state is measured on SOXX at the most recent completed
regular close. The following open, plus five minutes, is the earliest execution.
Signals that cross sign are charged for exit AND entry. Use independent starts
as well as the marked performance of an already invested portfolio.
"""
from __future__ import annotations

import argparse
import sys
from dataclasses import replace
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from experiments.ai_usdt import (  # noqa: E402
    CRYPTO, DAY, END, PORTFOLIOS, START, STEP, Case, load, run, stamp,
)
from experiments.equity_sessions import adjusted_daily, decisions  # noqa: E402
from experiments.semiconductor_study import PAIR_START, extend  # noqa: E402

POLICIES = ("trend", "half", "flat", "revert", "hybrid", "wait")
POLICY_CASES = tuple((p, lev, m) for p in ("equity_tilt", "mix_stocks", "stocks")
                     for lev, m in ((2, 2), (2, 3), (3, 2), (3, 3)))


def regime(close, period=20, limit=.30, quantile=.75):
    """Close-time information. Quantile excludes today's observation."""
    log = np.log(close)
    d = log.diff()
    vol = d.rolling(period).std() * np.sqrt(252)
    threshold = vol.shift(1).rolling(252, min_periods=126).quantile(quantile)
    path = d.abs().rolling(period).sum()
    efficiency = log.diff(period).abs() / path.replace(0, np.nan)
    return pd.DataFrame(dict(close=close, ret=close.pct_change(period, fill_method=None), path=path,
                             efficiency=efficiency, rv=vol, threshold=threshold,
                             chop=(vol >= threshold) & (efficiency < limit)))


def reversion(close, active, z_entry=1.5, max_sessions=5):
    """At each close, enter at 1.5 std, exit at the mean or after five sessions."""
    prices = np.log(close)
    z = (prices - prices.rolling(20).mean()) / prices.rolling(20).std()
    side = age = 0
    signal = []
    for choppy, distance in zip(active.reindex(close.index, fill_value=False), z):
        if not choppy or not np.isfinite(distance):
            side = age = 0
        elif side:
            age += 1
            if age >= max_sessions or side * distance >= 0:
                side = age = 0
        elif abs(distance) >= z_entry:
            side = -1 if distance > 0 else 1
            age = 0
        signal.append(side)
    return pd.Series(signal, index=close.index)


def plans(daily, name, state, policy):
    if policy not in POLICIES:
        raise ValueError("unknown regime rule")
    base = decisions(daily, name, (20,))
    stocks = set(PORTFOLIOS[name]) - set(CRYPTO)
    # Use each asset's session clock for the prior close, not calendar-day offsets.
    choppy = state.chop.shift(1, fill_value=False).to_dict()
    fades = {s: reversion(daily[s].close, state.chop).shift(1, fill_value=0).to_dict()
             for s in stocks}
    result, sizes = {}, {}
    for timestamp, choices in base.items():
        previous = timestamp - STEP
        if previous not in choppy:
            raise ValueError("underlying session dates disagree")
        active = bool(choppy[previous])
        sizes[timestamp] = .5 if active and policy in ("half", "revert", "hybrid") else 1.
        if active and policy == "wait":
            sizes[timestamp] = 0.  # Exit an opposite signal but defer its replacement.
        day = {}
        for key, (symbol, side, risk) in choices.items():
            if policy == "flat" and active:
                side = 0
            elif policy == "revert" or (policy == "hybrid" and active):
                side = int(fades[symbol][previous]) if active else 0
            day[key] = (symbol, side, risk)
        result[timestamp] = day
    return result, sizes


def summary_table(daily, cache):
    rows = []
    feed = load(cache, "independent_daily")
    for name, frame in daily.items():
        close = frame.close
        stats = regime(close)
        recent = stats.iloc[-1]
        for days in (20, 40, 60):
            window = close.iloc[-(1+days):]
            z = np.log(window).diff()
            row = dict(symbol=name, sessions=days, last=stamp(close.index[-1]), close=recent.close,
                       ret=100*(window.iloc[-1]/window.iloc[0]-1), path=100*z.abs().sum(),
                       er=abs(z.sum())/z.abs().sum(), realized_vol=100*z.std()*np.sqrt(252),
                       dd=100*(window/window.cummax()-1).min(), rv75=100*recent.threshold,
                       high_chop_days=int(stats.chop.iloc[-days:].sum()), last_chop=recent.chop)
            rows.append(row)
    # An independent Binance plugin snapshot of 95 completed UTC daily closes.
    # Ensure no differences vs the fine series used for the replay.
    for symbol, records in feed.items():
        prices = {r[0] + STEP: float(r[4]) for r in load(cache, symbol+"-5m-klines")}
        if any(abs(prices[ts+DAY]-px) > 1e-6 for ts, px in records):
            raise ValueError(f"{symbol}: daily feed discrepancy")
    return pd.DataFrame(rows)


def simulate(cache, out):
    out.mkdir(parents=True, exist_ok=True)
    daily = {s: adjusted_daily(cache, s) for s in ("SOXX", "QQQ", "SNDK", "NVDA", "SOXL", "SOXS", "MU")}
    state = regime(daily["SOXX"].close)
    state.assign(date=pd.to_datetime(state.index, unit="ms").strftime("%Y-%m-%d")).to_csv(
        out / "regime_daily.csv", index=False)
    summary_table(daily, cache).to_csv(out / "regime_assets.csv", index=False)
    markets = {s: extend(cache, s, PAIR_START) for s in ("NVDA", "SNDK", "BTC", "SOL")}
    rows, live, fills = [], [], []
    for name, lev, stock in POLICY_CASES:
        for policy in POLICIES:
            sessions, sizes = plans(daily, name, state, policy)
            case = Case(name, lev, stock_risk=stock, cash_stocks=True)
            for label, a, b, c in [("full", PAIR_START, END, case), ("cost2", PAIR_START, END, replace(case, cost=2)),
                                   ("recent", START, END, case), ("90d", END-90*DAY, END, case),
                                   ("60d", END-60*DAY, END, case), ("30d", END-30*DAY, END, case)]:
                stat, trades, values, _ = run(markets, c, a, b, PAIR_START, sessions=sessions, stock_scale=sizes)
                eq = [f for f in trades if f["symbol"] not in CRYPTO]
                rows.append(dict(policy=policy, sample=label, stock_net=sum(t["net"] for t in eq),
                                 stock_trades=len(eq), **stat))
                if label == "full":
                    fills.extend(dict(policy=policy, portfolio=name, leverage=lev, stock_risk=stock, **f)
                                 for f in trades)
                    for days in (30, 60, 90):
                        x = values[-(days*288+1):]
                        live.append(dict(policy=policy, portfolio=name, leverage=lev, stock_risk=stock, days=days,
                                         ret=100*(x[-1]/x[0]-1), dd=100*min(x/np.maximum.accumulate(x)-1),
                                         halted=stat["halted"]))
        print(name, lev, stock, "done", flush=True)
    for label, records in (("regime", rows), ("regime_held", live), ("regime_trades", fills)):
        pd.DataFrame(records).to_csv(out / f"{label}.csv", index=False)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--cache", required=True, type=Path)
    ap.add_argument("--out", type=Path, default=Path("reports/ai-usdt/results"))
    args = ap.parse_args()
    simulate(args.cache, args.out)
