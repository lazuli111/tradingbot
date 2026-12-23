"""A small, explicit comparison of hysteresis and profit protection.

The 20-day trend changes direction only outside a half-ATR band. On entry,
size from 2 ATR as before. An optional trailing stop ratchets once per US
session at the execution mark. There is no intrabar hindsight or grid search.
"""
from __future__ import annotations

import argparse
import sys
from dataclasses import replace
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bot.indicators import atr  # noqa: E402
from experiments.ai_usdt import CRYPTO, DAY, END, START, STEP, Case, run, stamp  # noqa: E402
from experiments.annual_windows import ORIGIN, long_market  # noqa: E402
from experiments.equity_sessions import adjusted_daily  # noqa: E402
from experiments.mixed_proxy import proxy, windows  # noqa: E402
from experiments.regime_study import plans, regime  # noqa: E402
from experiments.semiconductor_study import PAIR_START, extend  # noqa: E402


def band_direction(frame, width=.5):
    if not 0 < width <= 2:
        raise ValueError("invalid band width")
    delta = frame.close - frame.close.rolling(20).mean()
    buffer = atr(frame, 14) * width
    raw = pd.Series(float("nan"), index=frame.index)
    raw.loc[delta > buffer] = 1
    raw.loc[delta < -buffer] = -1
    return raw.ffill().shift(1).fillna(0).astype(int)


def plan(daily, name, state, apply_band, halve, real=True):
    sessions, scales = plans(daily, name, state, "half" if halve else "trend")
    if apply_band:
        names = set(s for m in sessions.values() for s in m)
        signals = {s: band_direction(daily[s]).to_dict() for s in names}
        for t, choices in sessions.items():
            for s, (asset, _, risk) in choices.items():
                choices[s] = (asset, signals[s][t - STEP], risk)
    if real:
        return sessions, scales
    return {t-STEP: v for t, v in sessions.items()}, {t-STEP: v for t, v in scales.items()}


def sample_definitions(case):
    yield "full", PAIR_START, END, case
    yield "cost2", PAIR_START, END, replace(case, cost=2)
    yield "before", PAIR_START, START, case
    yield "recent", START, END, case
    yield "delay", PAIR_START, END, replace(case, delay=1)
    for days in (30, 60, 90):
        yield f"{days}d", END-days*DAY, END, case


def calculate(cache, audit, real=True):
    daily = {s: adjusted_daily(cache, s) for s in ("NVDA", "SNDK", "SOXX")}
    sector = regime(daily["SOXX"].close)
    if real:
        markets = {s: extend(cache, s, PAIR_START) for s in ("NVDA", "SNDK", *CRYPTO)}
    else:
        markets = {s: long_market(cache, audit, s) for s in CRYPTO}
        markets.update({s: proxy(cache, daily[s], s) for s in ("NVDA", "SNDK")})
    rows, orders, series = [], [], []
    for name in ("equity_tilt", "mix_stocks"):
        for band, trail in [(True, False), (False, True), (True, True)]:
            for halve in (True, False):
                sessions, scale = plan(daily, name, sector, band, halve, real)
                for lev, mult in [(2, 2), (2, 3), (3, 3)]:
                    case = Case(name, lev, stock_risk=mult, cash_stocks=True, trail_stocks=trail)
                    tests = (sample_definitions(case) if real else ((label, a, b, case)
                                                                  for label, a, b in windows(name)))
                    for label, a, b, c in tests:
                        res, fills, curve, _ = run(markets, c, a, b, PAIR_START if real else ORIGIN,
                                                   sessions=sessions, stock_scale=scale)
                        stocks = [f for f in fills if f["symbol"] not in CRYPTO]
                        rows.append(dict(sample=label, proxy=not real, band=band, halve=halve,
                                         stock_net=sum(f["net"] for f in stocks), stock_trades=len(stocks),
                                         ex_top2=sum(sorted(f["net"] for f in fills)[:-2]), **res))
                        if label == "full":
                            info = dict(portfolio=name, leverage=lev, stock_risk=mult, band=band,
                                        trail_stocks=trail, halve=halve)
                            orders.extend(dict(**info, **f) for f in fills)
                            for j in [*range(0, len(curve)-1, 288), len(curve)-1]:
                                series.append(dict(**info, ts=stamp(a+j*STEP), equity=curve[j]))
            print(name, band, trail, "finished", flush=True)
    return pd.DataFrame(rows), pd.DataFrame(orders), pd.DataFrame(series)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--cache", type=Path, required=True)
    ap.add_argument("--audit", type=Path, required=True)
    ap.add_argument("--proxy", action="store_true")
    args = ap.parse_args()
    stats, trades, daily = calculate(args.cache, args.audit, not args.proxy)
    out = args.cache / "results"
    out.mkdir(parents=True, exist_ok=True)
    stats.to_csv(out / ("band_proxy.csv" if args.proxy else "band.csv"), index=False)
    if not args.proxy:
        trades.to_csv(out / "band_trades.csv", index=False)
        daily.to_csv(out / "band_daily.csv", index=False)
