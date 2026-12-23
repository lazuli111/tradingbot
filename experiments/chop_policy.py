"""Study pausing fresh equity entries during chop. No exchange connections.

Compare the unchanged rules with one follow-up hypothesis from chop_events.
Rolling dates and ticker substitutions overlap. No independent holdout is claimed.
"""
from __future__ import annotations

import argparse
import sys
from dataclasses import replace
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from experiments.ai_usdt import CRYPTO, DAY, END, STEP, Case, ms, run  # noqa: E402
from experiments.annual_windows import ORIGIN, long_market  # noqa: E402
from experiments.band_study import sample_definitions  # noqa: E402
from experiments.equity_sessions import adjusted_daily  # noqa: E402
from experiments.mixed_proxy import proxy, windows  # noqa: E402
from experiments.other_chips import policy  # noqa: E402
from experiments.regime_study import regime  # noqa: E402
from experiments.semiconductor_study import PAIR_START, extend  # noqa: E402


def schedules(chop, half, actual):
    offset = STEP if actual else 0
    prior = (chop & (chop.rolling(20).sum() >= 15)).shift(1, fill_value=False)
    decision = {int(t)+offset: v for t, v in prior.items()}
    wait = {t: 0. if v == .5 else 1. for t, v in half.items()}
    staged = {t: 0. if decision[t] else v for t, v in half.items()}
    return {"trend": None, "half": half, "wait": wait, "staged": staged}


def periods(name, case, actual):
    if actual:
        yield from sample_definitions(case)
        yield "severe", PAIR_START, END, replace(case, stock_slip=.005, stop_extra=.01, min_trim=True)
    elif name == "SNDK":
        for label, a, b in windows("equity_tilt"):
            if label in ("trailing", "rolling"):
                yield label, a, b, case
    else:
        for year in range(2021, 2026):
            yield "calendar", ms(str(year)), ms(str(year+1)), case


def analyze(cache, audit, actual):
    names = ("SNDK",) if actual else ("SNDK", "MU", "AMD", "AVGO")
    daily = {s: adjusted_daily(cache, s) for s in ("SOXX", "NVDA", *names)}
    sector = regime(daily["SOXX"].close)
    first = PAIR_START if actual else ORIGIN
    allocation = {"BTC": 1/6, "SOL": 1/6, "NVDA": 1/3, "second": 1/3}
    if actual:
        markets = {s: extend(cache, s, first) for s in (*CRYPTO, "NVDA", "SNDK")}
        severe = {k: replace(v, annual_carry=.15) if k not in CRYPTO else v for k, v in markets.items()}
    else:
        markets = {s: long_market(cache, audit, s) for s in CRYPTO}
        markets.update({s: proxy(cache, daily[s], s) for s in ("NVDA", *names)})
    rows = []
    for n in names:
        signals, half = policy(daily, n, sector, actual)
        for action, scale in schedules(sector.chop, half, actual).items():
            for lev, extra in ((2, 2), (2, 3), (3, 3)):
                base = Case("equity_tilt", lev, stock_risk=extra, cash_stocks=True, trim_stocks=True)
                for period, a, b, case in periods(n, base, actual):
                    universe = severe if period == "severe" else markets
                    stats, fills, *_ = run(universe, case, a, b, first, sessions=signals,
                                            stock_scale=scale, allocations=allocation)
                    eq = [f for f in fills if f["symbol"] not in CRYPTO]
                    rows.append(dict(proxy=not actual, candidate=n, sample=period, policy=action,
                                     stock_net=sum(f["net"] for f in eq),
                                     equity_entries=len({(x["entry"], x["symbol"]) for x in eq}),
                                     pace=100*(2**((b-a)/DAY/365)-1), **stats))
        print("Completed", "perpetuals" if actual else "proxy", n, flush=True)
    return pd.DataFrame(rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--audit", type=Path, required=True)
    parser.add_argument("--proxy", action="store_true")
    args = parser.parse_args()
    df = analyze(args.cache, args.audit, not args.proxy)
    path = args.cache / "results"
    path.mkdir(exist_ok=True, parents=True)
    df.to_csv(path / ("chop_policy_proxy.csv" if args.proxy else "chop_policy.csv"), index=False)
