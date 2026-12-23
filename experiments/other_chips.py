"""Negative-control check for concentration in SNDK.

Preserve NVDA, BTC and SOL and replace the second equity with one existing
semiconductor company. Run every year with the very same risk and guard rules.
The older stocks also have selection bias. These are counterexamples, not
a search for a preferred live ticker.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from experiments.ai_usdt import CRYPTO, DAY, END, STEP, Case, ms, run  # noqa: E402
from experiments.annual_windows import ORIGIN, long_market  # noqa: E402
from experiments.equity_sessions import adjusted_daily  # noqa: E402
from experiments.mixed_proxy import proxy  # noqa: E402
from experiments.regime_study import plans, regime  # noqa: E402
from experiments.semiconductor_study import LEADER_START, PAIR_START, extend  # noqa: E402


def policy(daily, candidate, state, actual):
    local = dict(NVDA=daily["NVDA"], SNDK=daily[candidate])
    sessions, sizes = plans(local, "equity_tilt", state, "half")
    offset = 0 if actual else STEP
    schedule = {}
    for t, choices in sessions.items():
        _, side, frac = choices["SNDK"]
        schedule[t-offset] = {"NVDA": choices["NVDA"], "second": (candidate, side, frac)}
    return schedule, {t-offset: v for t, v in sizes.items()}


def samples(actual):
    if actual:
        yield "common", LEADER_START, END
        yield "90d", END-90*DAY, END
        return
    for y in range(2021, 2026):
        yield "calendar", ms(str(y)), ms(str(y+1))
    yield "trailing", END-365*DAY, END
    yield "continuous", ORIGIN, END


def collect(cache, audit, actual):
    names = ("MU", "AVGO", "AMD")
    daily = {s: adjusted_daily(cache, s) for s in (*names, "NVDA", "SOXX", "SNDK")}
    sector = regime(daily["SOXX"].close)
    allocation = {"BTC": 1/6, "SOL": 1/6, "NVDA": 1/3, "second": 1/3}
    if actual:
        origin = PAIR_START
        markets = {s: extend(cache, s, LEADER_START) for s in (*names, "SNDK", "NVDA", *CRYPTO)}
    else:
        origin = ORIGIN
        markets = {s: long_market(cache, audit, s) for s in CRYPTO}
        markets.update({s: proxy(cache, daily[s], s) for s in (*names, "NVDA")})
    records = []
    for candidate in (("SNDK", *names) if actual else names):
        schedule, sizes = policy(daily, candidate, sector, actual)
        for lev, mult in ((2, 2), (2, 3), (3, 3)):
            case = Case("equity_tilt", lev, stock_risk=mult, cash_stocks=True, trim_stocks=True)
            for halve in (False, True):
                for sample, a, b in samples(actual):
                    rows, tr, *_ = run(markets, case, a, b, origin, sessions=schedule,
                                        stock_scale=sizes if halve else None, allocations=allocation)
                    stock = sum(f["net"] for f in tr if f["symbol"] not in CRYPTO)
                    records.append(dict(proxy=not actual, sample=sample, candidate=candidate,
                                        halve=halve, equity_net=stock, **rows))
            print(candidate, lev, mult, "done", flush=True)
    return pd.DataFrame(records)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--cache", type=Path, required=True)
    ap.add_argument("--audit", type=Path, required=True)
    ap.add_argument("--proxy", action="store_true")
    args = ap.parse_args()
    df = collect(args.cache, args.audit, not args.proxy)
    folder = args.cache / "results"
    folder.mkdir(parents=True, exist_ok=True)
    df.to_csv(folder / ("other_chips_proxy.csv" if args.proxy else "other_chips.csv"), index=False)
