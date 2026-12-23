"""Out-of-period checks and a simple long-only semiconductor rotation.

Public, offline research. Signal rankings use previous US closes. A membership
change is executed five minutes after the first regular open of each week.
The universe was selected today, so historical simulations have selection bias.
"""
from __future__ import annotations

import argparse
import sys
from dataclasses import replace
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bot.indicators import atr  # noqa: E402
from experiments.ai_usdt import (  # noqa: E402
    CRYPTO, DAY, END, LEVERS, START, STEP, Case, Market, load, market, ms, run,
)
from experiments.annual_windows import archive_series  # noqa: E402
from experiments.equity_sessions import adjusted_daily, decisions  # noqa: E402

LEADERS = ("NVDA", "SNDK", "AMD", "MU", "AVGO")
SLOTS = {"first": .5, "second": .5}
PAIR_START = ms("2026-04-08")
LEADER_START = ms("2026-05-07")


def extend(cache, name, origin):
    """Append the common sample after older archive candles and funding."""
    s = name + "USDT"
    m = market(cache, name)
    old = []
    for kind in ("klines", "markPriceKlines"):
        if name in CRYPTO:
            a = archive_series(cache, s, kind)
        else:
            a = np.load(cache / "archive" / f"{s}-{kind}-extended.npy", allow_pickle=False)
        a = a[a[:, 0] >= origin].copy()
        if not np.array_equal(a[:, 0], np.arange(origin, START, STEP)):
            raise ValueError(f"{s}: dates do not align")
        if not np.isfinite(a).all() or (a[:, 1:] <= 0).any():
            raise ValueError(f"{s}: invalid price")
        if name == "SNDK":
            a[:, 1:] /= 8
        old.append(a)
    earlier = np.column_stack((old[0][:, [1, 4]], old[1][:, 1:])).tolist()
    pad = [None] * ((origin - PAIR_START) // STEP)
    funding = m.funding.copy()
    seen = set()
    for r in load(cache, s + "-fundingRate"):
        ts = r["fundingTime"] // STEP * STEP
        if origin <= ts < START:
            key = (r["fundingTime"], r.get("rateType", "Regular"))
            if key in seen:
                raise ValueError("repeated settlement")
            seen.add(key)
            price = float(r["markPrice"]) / (8 if name == "SNDK" else 1)
            funding[ts] = funding.get(ts, 0.) + float(r["fundingRate"]) * price
    if max(np.diff([origin, *sorted(funding), END])) > 8 * 3600_000:
        raise ValueError(f"{s}: funding is incomplete")
    return Market(m.limits, m.signals, funding, pad + earlier + m.bars, m.median_quote_volume)


def rotation(universe, names=LEADERS, horizon=63, trend=200):
    """Only top two positive performers above their 200d averages. No inverse ETFs."""
    closes = pd.concat({k: universe[k].close for k in names}, axis=1)
    lag = closes.shift(1)
    strength = lag.pct_change(horizon, fill_method=None)
    eligible = strength.where((strength > 0) & (lag > lag.rolling(trend).mean()))
    ranges = pd.concat({k: 2 * atr(universe[k], 14) / universe[k].close
                        for k in names}, axis=1).shift(1)
    holding = dict.fromkeys(SLOTS, None)
    prev_week = None
    result = {}
    for t in closes.index:
        week = pd.Timestamp(t, unit="ms").isocalendar()[:2]
        if week != prev_week:
            picks = list(eligible.loc[t].dropna().sort_values(ascending=False, kind="stable").index[:2])
            # Preserve the original slot when ranks swap, avoiding artificial round trips.
            holding = {k: v if v in picks else None for k, v in holding.items()}
            additions = iter(s for s in picks if s not in holding.values())
            for k, v in holding.items():
                if v is None:
                    holding[k] = next(additions, None)
            prev_week = week
            result[int(t) + STEP] = {
                k: (s, 1, float(ranges.at[t, s])) if s else (names[0], 0, 0.)
                for k, s in holding.items()
            }
    return result


def cases(daily):
    for p in ["stocks", "long_stocks", "mix_stocks", "equity_tilt", "demo_mix"]:
        for h in [(20, 60), (20,), (60,)]:
            label = "sma" + "_".join(str(n) for n in h)
            yield label, p, PAIR_START, decisions(daily, p, h), None
    yield "crypto", "crypto", PAIR_START, {}, None
    for h in (63, 126):
        yield f"leaders{h}", "chips", LEADER_START, rotation(daily, horizon=h), SLOTS


def backtests(cache):
    universe = {n: adjusted_daily(cache, n) for n in LEADERS}
    markets = {n: extend(cache, n, LEADER_START if n in ("AMD", "AVGO") else PAIR_START)
               for n in (*LEADERS, *CRYPTO)}
    totals, trades = [], []
    for label, p, first, sessions, alloc in cases(universe):
        for mult in LEVERS:
            for sizing in (["scaled", "fixed"] if p in ("stocks", "long_stocks", "chips") else ["scaled"]):
                case = Case(p, mult, sizing, cash_stocks=(sizing == "scaled"))
                for stage, a, b, c in [("before", first, START, case), ("recent", START, END, case),
                                      ("full", first, END, case), ("cost2", first, END, replace(case, cost=2))]:
                    stat, fills, _, _ = run(markets, c, a, b, PAIR_START, sessions=sessions, allocations=alloc)
                    target = 100 * (2 ** ((b-a)/DAY/365) - 1)
                    totals.append(dict(model=label, stage=stage, target_pct=target, **stat))
                    if stage == "full":
                        trades.extend(dict(model=label, portfolio=p, leverage=mult, sizing=sizing, **f)
                                      for f in fills)
        print(p, label, "done", flush=True)
    return pd.DataFrame(totals), pd.DataFrame(trades)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, required=True)
    cache = parser.parse_args().cache
    results, trades = backtests(cache)
    (cache / "results").mkdir(exist_ok=True, parents=True)
    results.to_csv(cache / "results" / "extended.csv", index=False)
    trades.to_csv(cache / "results" / "extended_trades.csv", index=False)
    print(results.query("sizing=='scaled' and leverage==2").pivot(
        index=["portfolio", "model"], columns="stage", values=["ret", "dd"]).round(2).to_string())
