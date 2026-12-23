"""Matched windows after a SOXX choppy close. Offline diagnostic, no fitting.

Each experiment starts flat at the next US session and ends after 20 sessions.
Never count the three historical substitute stocks as three independent dates.
Never pool the two event definitions, which can cover the same weeks.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from experiments.ai_usdt import CRYPTO, DAY, STEP, END, Case, ms, run, stamp  # noqa: E402
from experiments.annual_windows import ORIGIN, long_market  # noqa: E402
from experiments.equity_sessions import adjusted_daily  # noqa: E402
from experiments.mixed_proxy import proxy  # noqa: E402
from experiments.other_chips import policy  # noqa: E402
from experiments.regime_study import regime  # noqa: E402
from experiments.semiconductor_study import PAIR_START, extend  # noqa: E402


def episodes(chop, first, last, *, actual=False, horizon=20):
    """Close-to-next-open, excluding unfinished and overlapping same-type windows."""
    if (not chop.index.is_monotonic_increasing or not chop.index.is_unique or
            chop.isna().any() or horizon < 1 or first >= last):
        raise ValueError("invalid event clock")
    persistent = chop & (chop.rolling(20, min_periods=20).sum() >= 15)
    for label, state in (("onset", chop), ("persistent", persistent)):
        turns = state & ~state.shift(1, fill_value=False)
        next_free = first
        for i in range(len(chop) - horizon):
            if not turns.iloc[i]:
                continue
            signal = int(chop.index[i])
            a = int(chop.index[i+1]) + (STEP if actual else 0)
            # 21:00 UTC is after both winter and summer cash closes.
            b = int(chop.index[i+horizon]) // DAY * DAY + 21*3600_000
            if signal < first or a < next_free or b > last:
                continue
            yield label, stamp(signal)[:10], a, b
            next_free = b


def measure(cache, audit, actual):
    others = ("SNDK",) if actual else ("MU", "AMD", "AVGO")
    raw = {n: adjusted_daily(cache, n) for n in (*others, "NVDA", "SOXX")}
    sector = regime(raw["SOXX"].close)
    first, last = (PAIR_START, END) if actual else (ORIGIN, ms("2026-01-01"))
    if actual:
        markets = {n: extend(cache, n, PAIR_START) for n in (*CRYPTO, "NVDA", *others)}
    else:
        markets = {n: long_market(cache, audit, n) for n in CRYPTO}
        markets.update({n: proxy(cache, raw[n], n) for n in ("NVDA", *others)})
    windows = list(episodes(sector.chop, first, last, actual=actual))
    weights = {"BTC": 1/6, "SOL": 1/6, "NVDA": 1/3, "second": 1/3}
    rows = []
    for n in others:
        signals, half = policy(raw, n, sector, actual)
        wait = {t: 0. if v == .5 else 1. for t, v in half.items()}
        for trigger, observation, a, b in windows:
            if half.get(a) != .5 or sum(a <= t < b for t in signals) != 20:
                raise ValueError("misaligned decisions during an event window")
            for risk, stock_risk in ((2, 2), (2, 3), (3, 3)):
                case = Case("equity_tilt", risk, stock_risk=stock_risk,
                            cash_stocks=True, trim_stocks=True)
                for action, scale in (("trend", None), ("half", half), ("wait", wait)):
                    result, fills, *_ = run(markets, case, a, b, first, sessions=signals,
                                              stock_scale=scale, allocations=weights)
                    eq = sum(t["net"] for t in fills if t["symbol"] not in CRYPTO)
                    rows.append(dict(proxy=not actual, trigger=trigger, event=observation,
                                     candidate=n, policy=action, stock_net=eq,
                                     goal_pct=100*(2**((b-a)/DAY/365)-1), **result))
    return pd.DataFrame(rows)


def summary(rows):
    """Within each date, take median levels and matched changes for the same chip."""
    group = ["proxy", "trigger", "leverage", "stock_risk"]
    pairs = group + ["event", "candidate"]
    numeric = ["ret", "dd", "stock_net"]
    reference = rows[rows.policy == "trend"][pairs+numeric]
    matched = rows.merge(reference, on=pairs, how="left", validate="many_to_one", suffixes=("", "_ref"))
    for key in numeric:
        matched[key+"_change"] = matched[key] - matched[key+"_ref"]
    if matched.isna()[[key+"_change" for key in numeric]].any().any():
        raise ValueError("missing paired result")
    dates = matched.groupby(group+["policy", "event"], as_index=False)[
        numeric + [key+"_change" for key in numeric] + ["goal_pct"]].median()
    dates["improved_return"] = dates.ret_change > 1e-8
    dates["improved_drawdown"] = dates.dd_change > 1e-8
    dates["on_pace"] = dates.ret >= dates.goal_pct
    dates["positive"] = dates.ret > 0
    result = dates.groupby(group+["policy"], as_index=False).agg(
        events=("event", "count"), net_median=("ret", "median"), dd_median=("dd", "median"),
        ret_delta=("ret_change", "median"), dd_delta=("dd_change", "median"),
        improved_return=("improved_return", "sum"), improved_drawdown=("improved_drawdown", "sum"),
        positive=("positive", "sum"), on_pace=("on_pace", "sum"),
        worst_return=("ret", "min"), worst_drawdown=("dd", "min"), stock_usdt=("stock_net", "median"))
    return dates, result


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--cache", required=True, type=Path)
    p.add_argument("--audit", required=True, type=Path)
    args = p.parse_args()
    root = args.cache / "results"
    root.mkdir(exist_ok=True, parents=True)
    output = pd.concat([measure(args.cache, args.audit, flag) for flag in (False, True)], ignore_index=True)
    dates, table = summary(output)
    output.to_csv(root / "chop_events.csv", index=False)
    dates.to_csv(root / "chop_dates.csv", index=False)
    table.to_csv(root / "chop_summary.csv", index=False)
    print(table.round(2).to_string(index=False))
