"""Annual and continuous crypto controls for the 1,300 USDT doubling study.

Offline only. Six years of monthly USD-M 5m trade/mark archives are stitched
to the recent 5m sample. No assumption of restarting after a guard breach
within each window. The overlapping 365-day windows are sensitivity checks.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bot.indicators import atr  # noqa: E402
from bot.strategies.ma_cross import MACross  # noqa: E402
from experiments.ai_usdt import (  # noqa: E402
    BAR, CRYPTO, DAY, END, LEVERS, START, STEP, Case, Market, load, market,
    ms, read_bars, run,
)

ORIGIN = ms("2021-01-01")


def archive_series(cache, symbol, kind):
    path = cache / "archive"
    a = np.load(path / f"{symbol}-{kind}-repaired.npy", allow_pickle=False)
    target = np.arange(ORIGIN, START, STEP)
    if kind == "markPriceKlines" and len(a) != len(target):
        # The 5m API and monthly file both omit 03:40..04:00 UTC on 10 Nov 2023.
        # Roll up the actual 25 one-minute marks. Never interpolate or forward fill.
        minute = read_bars(path, f"{symbol}-missing-1m", 60_000)
        g = minute.groupby(minute.index // STEP * STEP)
        if not g.size().eq(5).all():
            raise ValueError("incomplete 1-minute repair")
        fill = g.agg({"open": "first", "high": "max", "low": "min", "close": "last"})
        a = np.vstack([a, fill.reset_index().to_numpy()])
        a = a[np.argsort(a[:, 0])]
    if (not np.array_equal(a[:, 0], target) or not np.isfinite(a).all() or (a[:, 1:] <= 0).any()
            or (a[:, 2] < a[:, [1, 3, 4]].max(axis=1)).any()
            or (a[:, 3] > a[:, [1, 2, 4]].min(axis=1)).any()):
        raise ValueError(f"{symbol} {kind} invalid five-minute data")
    return a


def long_market(cache, audit, name):
    s = name + "USDT"
    recent = market(cache, name)
    trade = archive_series(cache, s, "klines")
    mark = archive_series(cache, s, "markPriceKlines")
    values = np.column_stack((trade[:, [1, 4]], mark[:, 1:])).tolist()
    values.extend(recent.bars)
    bars = read_bars(audit, s + "-klines", BAR)
    bars["signal"] = MACross(fast=20, slow=50, adx_min=20).signals(bars)
    bars["distance"] = 2 * atr(bars, 14)
    signals = {int(t + BAR): (int(side), float(distance)) for t, side, distance
               in bars[["signal", "distance"]].itertuples(name=None)}
    if not all(t in signals for t in range(ORIGIN, END, BAR)) or len(values) * STEP != END - ORIGIN:
        raise ValueError("insufficient time range")
    cashflows = {}
    for row in load(audit, s + "-fundingRate"):
        t = row["fundingTime"] // STEP * STEP
        if not ORIGIN <= t < END:
            continue
        if t in cashflows:
            raise ValueError("duplicate funding time")
        # The early regular settlements report the rate but no associated mark.
        price = float(row["markPrice"] or values[(t - ORIGIN) // STEP][2])
        cashflows[t] = price * float(row["fundingRate"])
    if max(np.diff([ORIGIN, *sorted(cashflows), END])) > 8 * 3600_000:
        raise ValueError("funding gap")
    return Market(recent.limits, signals, cashflows, values, recent.median_quote_volume)


def windows(rolling):
    for year in range(2021, 2027):
        yield str(year), ms(str(year) + "-01-01"), min(END, ms(str(year+1) + "-01-01"))
    yield "continuous", ORIGIN, END
    yield "trailing", END - 365 * DAY, END
    if rolling:
        for t in pd.date_range("2021-01-01", "2025-10-01", freq="QS"):
            begin = ms(t)
            yield "quarterly", begin, begin + 365 * DAY


def analyze(markets, rolling=True):
    for name in ["crypto", "crypto40"]:
        for lev in LEVERS:
            for brake in [False, True]:
                case = Case(name, lev, brake=brake)
                for period, start, end in windows(rolling):
                    stat, *_ = run(markets, case, start=start, end=end, origin=ORIGIN)
                    yield dict(period=period, **stat)
                print(name, lev, "brake" if brake else "original", "complete", flush=True)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--cache", type=Path, required=True)
    ap.add_argument("--audit", type=Path, required=True)
    ap.add_argument("--quick", action="store_true", help="Omit overlapping 365-day windows")
    opt = ap.parse_args()
    out = opt.cache / "results"
    out.mkdir(parents=True, exist_ok=True)
    universe = {s: long_market(opt.cache, opt.audit, s) for s in CRYPTO}
    result = pd.DataFrame(analyze(universe, not opt.quick))
    result.to_csv(out / ("annual_quick.csv" if opt.quick else "annual.csv"), index=False)
    print(result.query("period != 'quarterly' and brake == False").pivot(
        index="period", columns=["portfolio", "leverage"], values="ret").round(2).to_string())
