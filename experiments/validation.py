"""Challenge the equity-heavy candidate under specific execution failure modes.

This is an exploratory sensitivity table, not an optimizer. A missing symbol's
allocation stays idle. In the substitution check only, MU takes SNDK's weight.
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
    BLACKOUT, CRYPTO, DAY, END, NORMAL, PORTFOLIOS, Case, run, stamp,
)
from experiments.equity_sessions import adjusted_daily  # noqa: E402
from experiments.regime_study import plans, regime  # noqa: E402
from experiments.semiconductor_study import PAIR_START, extend  # noqa: E402

WEIGHTS = PORTFOLIOS["equity_tilt"]


def modify(sessions, scenario, replacement):
    result = {}
    for t, actions in sessions.items():
        d = actions.copy()
        if scenario == "replace_mu":
            d["SNDK"] = replacement[t]["MU"]
        elif scenario in ("omit_sndk", "omit_nvda", "wider_blackout"):
            symbol = "NVDA" if scenario == "omit_nvda" else "SNDK"
            if scenario != "wider_blackout" or BLACKOUT-2*DAY <= t <= NORMAL+2*DAY:
                d[symbol] = (symbol, 0, d[symbol][2])
        result[t] = d
    return result


def collect(cache):
    daily = {s: adjusted_daily(cache, s) for s in ("NVDA", "SNDK", "MU", "SOXX")}
    markets = {s: extend(cache, s, PAIR_START) for s in ("NVDA", "SNDK", "MU", *CRYPTO)}
    costlier = {s: replace(m, annual_carry=.15 if s not in CRYPTO else 0) for s, m in markets.items()}
    state = regime(daily["SOXX"].close)
    signals, half = plans(daily, "equity_tilt", state, "half")
    substitute, _ = plans(daily, "demo_mix", state, "half")
    alternatives = {s: modify(signals, s, substitute) for s in
                    ("omit_sndk", "omit_nvda", "replace_mu", "wider_blackout")}
    stress, live = [], []
    for lev, mult in [(2, 2), (2, 3), (3, 3)]:
        case = Case("equity_tilt", lev, stock_risk=mult, cash_stocks=True, trim_stocks=True)
        for scale in (1., .5):
            factors = {t: scale if v < 1 else 1. for t, v in half.items()}
            cases = [
                ("base", case), ("reduce_floor", replace(case, min_trim=True)),
                ("stop_gap", replace(case, stop_extra=.01)), ("stock_slip50", replace(case, stock_slip=.005)),
                ("carry", case), ("all_stress", replace(case, stop_extra=.01, stock_slip=.005, min_trim=True)),
                *((x, case) for x in alternatives),
            ]
            for scenario, c in cases:
                schedule = alternatives.get(scenario, signals)
                selected = costlier if scenario in ("carry", "all_stress") else markets
                stat, tr, values, _ = run(selected, c, PAIR_START, END, PAIR_START,
                                           sessions=schedule, stock_scale=factors, allocations=WEIGHTS)
                by_asset = {s: sum(t["net"] for t in tr if t["symbol"] == s) for s in markets}
                stress.append(dict(scenario=scenario, halve=scale < 1, **by_asset, **stat))
                if scenario != "base":
                    continue
                for days in (30, 60, 90):
                    x = values[-(days*288+1):]
                    live.append(dict(leverage=lev, stock_risk=mult, halve=scale < 1,
                                     days=days, start=stamp(END-days*DAY), ret=100*(x[-1]/x[0]-1),
                                     dd=100*min(x/np.maximum.accumulate(x)-1)))
            print(lev, mult, scale, "complete", flush=True)
    return pd.DataFrame(stress), pd.DataFrame(live)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--cache", type=Path, required=True)
    cache = ap.parse_args().cache
    (cache / "results").mkdir(parents=True, exist_ok=True)
    tests, held = collect(cache)
    tests.to_csv(cache / "results" / "validation.csv", index=False)
    held.to_csv(cache / "results" / "trim_held.csv", index=False)
    print(tests.pivot(index=["scenario"], columns=["leverage", "stock_risk", "halve"],
                      values="ret").round(2).to_string())
