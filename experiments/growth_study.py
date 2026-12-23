"""Exploratory risk reallocation. No account access. No exchange orders.

Keep the existing crypto strategy, examine whether increasing only the equity
legs' ATR budgets can improve compounded growth under a latched 20% guard.
Leverage is a scenario label, not an order to set account leverage.
"""
from __future__ import annotations

import argparse
import sys
from dataclasses import replace
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from experiments.ai_usdt import DAY, END, LEVERS, START, STEP, Case, run, stamp  # noqa: E402
from experiments.equity_sessions import adjusted_daily, decisions  # noqa: E402
from experiments.semiconductor_study import PAIR_START, extend  # noqa: E402

NAMES = ("mix_stocks", "demo_mix", "equity_tilt", "stocks")


def scenarios(case):
    yield "base", PAIR_START, END, case, (20,)
    yield "cost2", PAIR_START, END, replace(case, cost=2), (20,)
    yield "before", PAIR_START, START, case, (20,)
    yield "recent", START, END, case, (20,)
    yield "lag5m", PAIR_START, END, replace(case, delay=1), (20,)
    yield "lag4h", PAIR_START, END, replace(case, delay=48), (20,)
    yield "trend15", PAIR_START, END, case, (15,)
    yield "trend25", PAIR_START, END, case, (25,)
    yield "trend20_60", PAIR_START, END, case, (20, 60)
    yield "brake", PAIR_START, END, replace(case, brake=True), (20,)


def collect(cache, out, names=NAMES):
    out.mkdir(exist_ok=True, parents=True)
    universe = {s: adjusted_daily(cache, s) for s in ("NVDA", "SNDK", "MU")}
    markets = {s: extend(cache, s, PAIR_START) for s in ("NVDA", "SNDK", "MU", "BTC", "SOL")}
    for portfolio in names:
        results, orders, rolling, curves = [], [], [], []
        signals = {h: decisions(universe, portfolio, h) for h in ((15,), (20,), (25,), (20, 60))}
        for lev in LEVERS:
            for stock_risk in (1, 2, 3):
                case = Case(portfolio, lev, cash_stocks=True, stock_risk=stock_risk)
                key = dict(portfolio=portfolio, leverage=lev, stock_risk=stock_risk)
                for test, a, b, c, h in scenarios(case):
                    stat, fills, v, _ = run(markets, c, a, b, PAIR_START, sessions=signals[h])
                    target = c.capital * 2 ** ((b-a)/DAY/365)
                    pnl = sorted((f["net"] for f in fills), reverse=True)
                    stock_net = sum(f["net"] for f in fills if f["symbol"] not in ("BTC", "SOL"))
                    results.append(dict(scenario=test, target=target, target_gap=stat["final"]-target,
                                        stock_net=stock_net, ex_top2=sum(pnl[2:]), **stat))
                    if test == "base":
                        orders.extend(dict(**key, **f) for f in fills)
                        for j in [*range(0, len(v)-1, 288), len(v)-1]:
                            curves.append(dict(**key, ts=stamp(a + j*STEP), equity=v[j],
                                               target=c.capital * 2 ** (j*STEP/DAY/365)))
                # Two-week stride to avoid pretending overlapping windows are independent.
                for a in range(PAIR_START, END - 90*DAY + 1, 14*DAY):
                    stat, *_ = run(markets, case, a, a+90*DAY, PAIR_START, sessions=signals[(20,)])
                    rolling.append(stat)
            print(portfolio, lev, "done", flush=True)
        for title, rows in [("growth", results), ("growth_trades", orders),
                            ("growth_rolling", rolling), ("growth_daily", curves)]:
            pd.DataFrame(rows).to_csv(out / f"{title}_{portfolio}.csv", index=False)
    for title in ("growth", "growth_trades", "growth_rolling", "growth_daily"):
        frame = pd.concat([pd.read_csv(out / f"{title}_{p}.csv") for p in names], ignore_index=True)
        frame.to_csv(out / f"{title}.csv", index=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--out", type=Path, default=Path("reports/ai-usdt/results"))
    args = parser.parse_args()
    collect(args.cache, args.out)
