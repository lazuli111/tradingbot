"""Sensitivity of combined trend / choppy-market sizing to changing 365-day starts.

Equity data are proxies. See experiments.mixed_proxy for timing and carry.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from experiments.ai_usdt import CRYPTO, STEP, Case, run  # noqa: E402
from experiments.annual_windows import ORIGIN, long_market  # noqa: E402
from experiments.equity_sessions import adjusted_daily  # noqa: E402
from experiments.mixed_proxy import proxy, windows  # noqa: E402
from experiments.regime_study import plans, regime  # noqa: E402


def analyze(cache, audit):
    daily = {s: adjusted_daily(cache, s) for s in ("NVDA", "MU", "SNDK", "SOXX")}
    markets = {s: long_market(cache, audit, s) for s in CRYPTO}
    markets.update({s: proxy(cache, daily[s], s) for s in ("NVDA", "MU", "SNDK")})
    state = regime(daily["SOXX"].close)
    data = []
    for name in ("equity_tilt", "mix_stocks", "demo_mix"):
        for policy in ("half", "wait"):
            sessions, sizes = plans(daily, name, state, policy)
            sessions = {t-STEP: v for t, v in sessions.items()}
            sizes = {t-STEP: v for t, v in sizes.items()}
            for lev, multiplier in ((2, 2), (2, 3), (3, 2), (3, 3)):
                case = Case(name, lev, stock_risk=multiplier, cash_stocks=True)
                for label, a, b in windows(name):
                    stat, _, _, _ = run(markets, case, a, b, ORIGIN, sessions=sessions, stock_scale=sizes)
                    data.append(dict(policy=policy, period=label, proxy=True, **stat))
            print(name, policy, "done", flush=True)
    return pd.DataFrame(data)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--cache", type=Path, required=True)
    ap.add_argument("--audit", type=Path, required=True)
    args = ap.parse_args()
    analysis = analyze(args.cache, args.audit)
    (args.cache / "results").mkdir(parents=True, exist_ok=True)
    analysis.to_csv(args.cache / "results" / "regime_proxy.csv", index=False)
