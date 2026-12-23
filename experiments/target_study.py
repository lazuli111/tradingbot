"""Run the fixed capital, delay and transaction cost sensitivities offline.

The same account starts with 1,300 USDT in every independent replay. No capital
is added after the drawdown guard. Percentage returns are net of ending exits.
"""
from __future__ import annotations

import argparse
import sys
from dataclasses import replace
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from experiments.ai_usdt import (  # noqa: E402
    DAY, END, LEVERS, START, STEP, Case, load_set, ms, run, stamp,
)
from experiments.equity_sessions import adjusted_daily, decisions  # noqa: E402

NAMES = ("crypto", "crypto40", "core", "mix_stocks", "balanced40", "equity_tilt",
         "stocks", "mix", "switch", "tech", "demo_mix", "long_stocks")
PIVOT = ms("2026-10-01")


def scenarios(case):
    yield "base", case, START, END
    yield "cost2", replace(case, cost=2), START, END
    yield "delay5", replace(case, delay=1), START, END
    yield "delay4h", replace(case, delay=48), START, END
    yield "early", case, START, PIVOT
    yield "late", case, PIVOT, END
    yield "demoDates", case, ms("2026-10-21 12:00"), END
    yield "brake", replace(case, brake=True), START, END
    yield "brakeCost2", replace(case, brake=True, cost=2), START, END


def progress(capital, days):
    return capital * 2 ** (days / 365)


def replay(cache, out, capital=1300, names=NAMES):
    universe = {s: adjusted_daily(cache, s) for s in "NVDA SNDK SOXX SOXL SOXS MU".split()}
    markets = load_set(cache, names)
    rows, fills, curves, rolling = [], [], [], []
    for p in names:
        sessions = decisions(universe, p)
        for lev in LEVERS:
            case = Case(p, lev, cash_stocks=True, capital=capital)
            for name, c, start, end in scenarios(case):
                stat, tr, curve, _ = run(markets, c, start, end, sessions=sessions)
                days = (end - start) / DAY
                goal = progress(capital, days)
                rows.append(dict(scenario=name, days=days, target=goal, gap=stat["final"] - goal,
                                 on_pace=(stat["final"] >= goal and not stat["halted"]), **stat))
                if name == "base":
                    fills.extend(dict(portfolio=p, leverage=lev, **t) for t in tr)
                    for i in [*range(0, len(curve) - 1, 288), len(curve) - 1]:
                        curves.append(dict(portfolio=p, leverage=lev, time=stamp(start + i * STEP),
                                           equity=curve[i], target=progress(capital, i * STEP / DAY)))
            for st in range(START, END - 30 * DAY + 1, 7 * DAY):
                stat, *_ = run(markets, case, st, st + 30 * DAY, sessions=sessions)
                rolling.append(stat)
        print(p, "done", flush=True)
    out.mkdir(exist_ok=True, parents=True)
    for label, table in [("target", rows), ("target_trades", fills), ("target_curves", curves),
                         ("target_rolling", rolling)]:
        pd.DataFrame(table).to_csv(out / (label + ".csv"), index=False)
    return pd.DataFrame(rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--out", type=Path, default=Path("reports/ai-usdt/results"))
    parser.add_argument("--capital", type=float, default=1300)
    args = parser.parse_args()
    results = replay(args.cache, args.out, args.capital)
    print(results.query("scenario == 'base'").pivot(index="portfolio", columns="leverage",
                                                   values=["ret", "dd"]).round(2).to_string())
