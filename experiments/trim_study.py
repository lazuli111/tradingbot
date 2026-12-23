"""Test trimming drifted equity notionals at the regular session decision."""
from __future__ import annotations

import argparse
import sys
from dataclasses import replace
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from experiments.ai_usdt import CRYPTO, DAY, END, STEP, Case, run, stamp  # noqa: E402
from experiments.annual_windows import ORIGIN, long_market  # noqa: E402
from experiments.band_study import plan, sample_definitions  # noqa: E402
from experiments.equity_sessions import adjusted_daily  # noqa: E402
from experiments.mixed_proxy import proxy, windows  # noqa: E402
from experiments.regime_study import regime  # noqa: E402
from experiments.semiconductor_study import PAIR_START, extend  # noqa: E402


def collect(cache, audit, real):
    daily = {s: adjusted_daily(cache, s) for s in ("NVDA", "SNDK", "SOXX")}
    state = regime(daily["SOXX"].close)
    if real:
        markets = {s: extend(cache, s, PAIR_START) for s in ("NVDA", "SNDK", *CRYPTO)}
    else:
        markets = {s: long_market(cache, audit, s) for s in CRYPTO}
        markets.update({s: proxy(cache, daily[s], s) for s in ("NVDA", "SNDK")})
    rows, orders, series = [], [], []
    for name in ("equity_tilt", "mix_stocks"):
        for halve in [False, True]:
            sessions, sizes = plan(daily, name, state, False, halve, real)
            for lev, mult in [(2, 2), (2, 3), (3, 2), (3, 3)]:
                case = Case(name, lev, stock_risk=mult, cash_stocks=True, trim_stocks=True)
                if real:
                    tests = list(sample_definitions(case))
                    tests.extend(("rolling90", t, t+90*DAY, case)
                                 for t in range(PAIR_START, END-90*DAY+1, 14*DAY))
                else:
                    tests = [(label, a, b, case) for label, a, b in windows(name)]
                    tests.append(("cost2", END-365*DAY, END, replace(case, cost=2)))
                for label, a, b, c in tests:
                    stat, tr, curve, _ = run(markets, c, a, b, PAIR_START if real else ORIGIN,
                                             sessions=sessions, stock_scale=sizes)
                    entry_pnl = {}
                    for t in tr:
                        key = (t["symbol"], t["entry"])
                        entry_pnl[key] = entry_pnl.get(key, 0) + t["net"]
                    rows.append(dict(sample=label, proxy=not real, halve=halve, entries=len(entry_pnl),
                                     trims=sum(t["reason"] == "trim" for t in tr),
                                     stock_net=sum(t["net"] for t in tr if t["symbol"] not in CRYPTO),
                                     ex_top2=sum(sorted(entry_pnl.values())[:-2]), **stat))
                    if label == "full":
                        info = dict(portfolio=name, leverage=lev, stock_risk=mult, halve=halve)
                        orders.extend(dict(**info, **t) for t in tr)
                        for j in [*range(0, len(curve)-1, 288), len(curve)-1]:
                            series.append(dict(**info, ts=stamp(a+j*STEP), equity=curve[j]))
            print(name, halve, "done", flush=True)
    return pd.DataFrame(rows), pd.DataFrame(orders), pd.DataFrame(series)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--cache", type=Path, required=True)
    ap.add_argument("--audit", type=Path, required=True)
    ap.add_argument("--proxy", action="store_true")
    args = ap.parse_args()
    stats, trades, daily = collect(args.cache, args.audit, not args.proxy)
    out = args.cache / "results"
    out.mkdir(parents=True, exist_ok=True)
    stats.to_csv(out / ("trim_proxy.csv" if args.proxy else "trim.csv"), index=False)
    if not args.proxy:
        trades.to_csv(out / "trim_trades.csv", index=False)
        daily.to_csv(out / "trim_daily.csv", index=False)
