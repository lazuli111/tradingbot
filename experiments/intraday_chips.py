"""Intraday falsification test for the volatile-range thesis.

The first 30 or 60 minutes serve as a completed observation. Compare fading
and following a move of at least 0.35 prior daily ATR. Flat by 12:45 New York,
including scheduled half days. Optional SOXX filter uses the previous close.
"""
from __future__ import annotations

import argparse
import sys
from dataclasses import replace
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bot.indicators import atr  # noqa: E402
from experiments.ai_usdt import (  # noqa: E402
    BLACKOUT, DAY, END, NORMAL, START, STEP, Case, market, run,
)
from experiments.equity_sessions import adjusted_daily  # noqa: E402
from experiments.regime_study import regime  # noqa: E402
from experiments.semiconductor_study import PAIR_START, extend  # noqa: E402


def actions(daily, markets, origin, name, minutes, rule, filter_only):
    if minutes not in (30, 60) or rule not in ("fade", "drive"):
        raise ValueError("unsupported study")
    sectors = regime(daily["SOXX"].close).chop.shift(1, fill_value=False)
    ranges = {s: (atr(daily[s], 14) / daily[s].close).shift(1) for s in markets}
    keys = ("NVDA", "SNDK") if name == "stocks" else ("SWITCH",)
    schedule = {}
    for open_time, choppy in sectors.loc[origin:END-1].items():
        if filter_only and not choppy:
            continue
        n = minutes // 5
        i = (int(open_time) - origin) // STEP
        at = open_time + n*STEP
        exit_at = open_time + 39*STEP
        enter, leave = {}, {}
        for key in keys:
            signal = "SOXL" if key == "SWITCH" else key
            fraction = float(ranges[signal].at[open_time])
            bars = markets[signal].bars
            change = bars[i+n-1][1] / bars[i][0] - 1
            direction = 0
            if abs(change) >= .35 * fraction:
                direction = (1 if change > 0 else -1) * (1 if rule == "drive" else -1)
            if key == "SNDK" and BLACKOUT <= at < NORMAL:
                direction = 0
            if key == "SWITCH":
                symbol = "SOXS" if direction < 0 else "SOXL"
                direction = abs(direction)
            else:
                symbol = key
            risk = .75 * float(ranges[symbol].at[open_time])
            enter[key] = (symbol, direction, risk)
            leave[key] = (symbol, 0, risk)
        schedule[at] = enter
        schedule[exit_at] = leave
    return schedule


def evaluate(cache):
    daily = {s: adjusted_daily(cache, s) for s in ("SOXX", "SOXL", "SOXS", "NVDA", "SNDK")}
    results = []
    for name, origin in [("stocks", PAIR_START), ("switch", START)]:
        markets = ({s: extend(cache, s, origin) for s in ("NVDA", "SNDK")} if name == "stocks"
                   else {s: market(cache, s) for s in ("SOXL", "SOXS")})
        for minutes in (30, 60):
            for rule in ("fade", "drive"):
                for choppy in (True, False):
                    schedule = actions(daily, markets, origin, name, minutes, rule, choppy)
                    for lev in (1, 2, 3):
                        case = Case(name, lev, cash_stocks=True)
                        for label, a, c in [("full", origin, case), ("cost2", origin, replace(case, cost=2)),
                                            ("90d", END-90*DAY, case), ("60d", END-60*DAY, case),
                                            ("30d", END-30*DAY, case)]:
                            stat, fills, *_ = run(markets, c, a, END, origin, sessions=schedule)
                            if any(f["entry"][:10] != f["exit"][:10] for f in fills):
                                raise RuntimeError("unintended overnight exposure")
                            results.append(dict(sample=label, minutes=minutes, rule=rule, only_chop=choppy, **stat))
            print(name, minutes, "complete", flush=True)
    return pd.DataFrame(results)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--cache", type=Path, required=True)
    cache = ap.parse_args().cache
    result = evaluate(cache)
    (cache / "results").mkdir(parents=True, exist_ok=True)
    result.to_csv(cache / "results" / "intraday.csv", index=False)
    print(result.query("leverage==2").pivot(index=["portfolio", "rule", "minutes", "only_chop"],
                                           columns="sample", values="ret").round(2).to_string())
