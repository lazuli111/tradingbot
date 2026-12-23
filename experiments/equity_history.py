"""Daily underlying-price cross-check. Not a substitute for actual perpetual data.

Each window starts flat. Signals from the prior close execute on the next
regular open. Fractional shares and adjusted OHLC are used only in this proxy.
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from experiments.equity_sessions import adjusted_daily, next_day  # noqa: E402


def history(universe, names, year, leverage, policy, carry=.05, cost=.0015, horizons=(20, 60)):
    required = set(names) if policy != "switch" else {"SOXX", "SOXL", "SOXS"}
    series = {s: universe[s] for s in required}
    signals = {s: next_day(series[s], horizons) for s in required}
    common = sorted(set.intersection(*(set(x.index) for x in signals.values())))
    dates = [ts for ts in common if pd.Timestamp(ts, unit="ms").year == year]
    if not dates:
        raise ValueError("no common dates")
    book = {}
    last = {}
    cash = peak = 1300.
    curve = [cash]
    stopped = False
    trades = 0

    def close(key, ref):
        nonlocal cash, trades
        name, qty, entry, stop = book.pop(key)
        cash += qty * (ref - entry) - abs(qty) * ref * cost
        trades += 1

    prev = None
    for ts in dates:
        if stopped:
            break
        if prev is not None:
            days = (ts-prev) / 86400000
            cash -= sum(abs(q) * series[s].at[prev, "close"] * carry * days / 365
                        for s, q, _, _ in book.values())
        prev = ts
        equity = cash + sum(q * (series[s].at[ts, "open"] - entry) for s, q, entry, _ in book.values())
        if equity <= .8 * peak:
            for key in list(book):
                close(key, series[book[key][0]].at[ts, "open"])
            curve.append(cash)
            stopped = True
            break
        for key in names:
            direction = int(signals[key].at[ts, "side"])
            if policy == "switch":
                s = "SOXS" if direction < 0 else "SOXL"
                side = int(direction != 0)
            else:
                s = key
                side = max(0, direction) if policy == "long" else direction
            if last.get(key) == (s, side):
                continue
            if key in book:
                close(key, series[book[key][0]].at[ts, "open"])
            if side:
                price = series[s].at[ts, "open"]
                risk = signals[s].at[ts, "distance"]
                notional = equity / len(names) * leverage * min(.95, .01 / risk)
                qty = side * notional / price
                cash -= notional * cost
                book[key] = (s, qty, price, price * (1 - side * risk))
            last[key] = (s, side)
        for k, (s, q, _, stop) in list(book.items()):
            bar = series[s].loc[ts]
            if q > 0 and bar.low <= stop:
                close(k, min(stop, bar.open))
            elif q < 0 and bar.high >= stop:
                close(k, max(stop, bar.open))
        value = cash + sum(q * (series[s].at[ts, "close"] - entry) for s, q, entry, _ in book.values())
        peak = max(peak, value)
        stopped = value <= peak * .8
        if stopped or ts == dates[-1]:
            for k in list(book):
                close(k, series[book[k][0]].at[ts, "close"])
            value = cash
        curve.append(value)
    x = np.array(curve)
    return dict(year=year, assets="+".join(names), policy=policy, lev=leverage,
                start=str(pd.Timestamp(dates[0],unit="ms").date()), end=str(pd.Timestamp(prev,unit="ms").date()),
                return_pct=100 * (cash / curve[0] - 1), dd_pct=100 * min(x / np.maximum.accumulate(x) - 1),
                trades=trades, halted=stopped)


if __name__ == "__main__":
    directory = Path(sys.argv[1])
    symbols = "SOXX SOXL SOXS NVDA SNDK MU AMD AVGO".split()
    universe = {s: adjusted_daily(directory, s) for s in symbols}
    rows = []
    for names, policy in [(["SOXX"], "switch"), (["SOXX"], "long"), (["SOXL"], "long"),
                          (["NVDA"], "both"), (["NVDA"], "long"), (["NVDA", "SNDK"], "both"),
                          (["NVDA", "MU", "AMD", "AVGO"], "both")]:
        for year in range(2025 if "SNDK" in names else 2017, 2027):
            for lev in (1, 1.5, 2, 3):
                rows.append(history(universe, names, year, lev, policy))
    report = pd.DataFrame(rows)
    report.to_csv(directory / "results" / "daily_proxy.csv", index=False)
    print(report[report.lev == 2].pivot(index="year", columns=["assets", "policy"],
                                         values="return_pct").round(2).to_string())
