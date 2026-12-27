"""Matched, offline three-instrument comparisons using saved Demo quantity rules.

No exchange client, key, network calls or writes. Signals and fills use the
existing public-market replay, not a reconstruction of exchange executions.
"""

from __future__ import annotations

import argparse
import json
import math
from dataclasses import asdict, replace
from datetime import date
from pathlib import Path

from bot.order_limits import MarketLimits
from experiments.ai_usdt import CRYPTO, DAY, STEP, Case, market, ms, run
from experiments.equity_sessions import adjusted_daily
from experiments.regime_study import plans, regime
from growth.signals import HOLIDAYS, local_day, open_ms, previous_day, stock_times

ASSETS = (*CRYPTO, "NVDA")
ALLOCATION = {"BTC": 1 / 6, "SOL": 1 / 6, "NVDA": 1 / 3, "reserve": 1 / 3}
POLICIES = ("trend", "half", "wait", "hybrid")


def demo_limits(markets, rules):
    """Apply the saved quantity limits without modifying the public control."""
    result = {}
    for asset in ASSETS:
        symbol = asset + "USDT"
        info = rules.get(symbol)
        kind = "PERPETUAL" if asset in CRYPTO else "TRADIFI_PERPETUAL"
        if (
            not info
            or info.get("symbol") != symbol
            or info.get("status") != "TRADING"
            or info.get("contractType") != kind
            or info.get("marginAsset") != "USDT"
        ):
            raise ValueError(f"invalid Demo instrument: {symbol}")
        result[asset] = replace(markets[asset], limits=MarketLimits.from_binance(info))
    return result


def schedules(daily, start, end):
    """Only the previous close is actionable. Reject a missing trading session."""
    nvda, soxx = daily["NVDA"], daily["SOXX"]
    if (
        not nvda.index.equals(soxx.index)
        or not nvda.index.is_unique
        or not nvda.index.is_monotonic_increasing
    ):
        raise ValueError("underlying sessions disagree")
    expected = list(stock_times(start, end))
    state = regime(soxx.close)
    if expected:
        first = expected[0] - STEP
        history = nvda.index[nvda.index < first]
        if len(history) < 280:
            raise ValueError("insufficient daily warmup")
        earliest = max(history[-280], open_ms(date(min(HOLIDAYS), 1, 1)))
        required = [t - STEP for t in stock_times(earliest, end)]
        observed = nvda.index[(nvda.index >= earliest) & (nvda.index + STEP < end)]
        if list(observed) != required:
            raise ValueError("missing underlying session or unexpected trading day")
        # Check every prior close that will schedule an action, including the
        # one just before the start of the requested period.
        for t in expected:
            opening = t - STEP
            i = nvda.index.searchsorted(opening)
            if nvda.index[i - 1] != open_ms(previous_day(local_day(t))):
                raise ValueError("missing underlying session or prior close")
            previous = state.iloc[i - 1]
            if not all(map(math.isfinite, (previous.rv, previous.threshold, previous.efficiency))):
                raise ValueError("invalid volatility or trend efficiency")
    result = {}
    for policy in POLICIES:
        raw, scale = plans(daily, "nvda", state, policy)
        times = [t for t in raw if start <= t < end]
        if times != expected:
            raise ValueError("unexpected NVDA session clock")
        result[policy] = ({t: raw[t] for t in times}, {t: scale[t] for t in times})
    return result


def reserve_cash(actions):
    # The replay engine requires weights summing to 1. The spare allocation
    # always receives a zero signal, so it needs neither a fourth feed nor a fill.
    return {t: {"NVDA": row["NVDA"], "reserve": ("NVDA", 0, 0.0)} for t, row in actions.items()}


def replay(
    markets,
    schedules_by_name,
    start,
    end,
    origin,
    capital=1300.0,
    *,
    close_end=False,
    cost=1.0,
    delay=0,
    severe=False,
):
    if not all(math.isfinite(x) and x > 0 for x in (capital, cost)):
        raise ValueError("invalid replay inputs")
    active = {key: markets[key] for key in ASSETS}
    case = Case(
        "equity_tilt",
        2,
        stock_risk=3,
        cash_stocks=True,
        trim_stocks=True,
        capital=capital,
        cost=cost,
        delay=delay,
    )
    if severe:
        case = replace(case, stock_slip=0.005, stop_extra=0.01, min_trim=True)
        active["NVDA"] = replace(active["NVDA"], annual_carry=0.15)
    rows = {}
    for variant in ("original", "crypto_same", *POLICIES, "stress_half"):
        original = variant == "original"
        policy = "half" if variant == "stress_half" else variant
        current = case
        if original:
            current = Case("crypto", 1, capital=capital, cost=cost, delay=delay, stop_extra=case.stop_extra)
        elif variant == "stress_half":
            current = replace(case, leverage=3)
        signals, sizes = ({}, {}) if policy in ("original", "crypto_same") else schedules_by_name[policy]
        out, closed, _, opened = run(
            active,
            current,
            start,
            end,
            origin,
            close_end=close_end,
            allocations=None if original else ALLOCATION,
            sessions=reserve_cash(signals),
            stock_scale=sizes,
        )
        by_asset = dict.fromkeys(ASSETS, 0.0)
        for trade in closed:
            by_asset[trade["symbol"]] += trade["net"]
        # A subwindow may end before the last cached candle.
        last = (end - origin) // STEP - 1
        for key, p in opened.items():
            if key != p.symbol:
                raise ArithmeticError("unexpected position in cash reserve")
            by_asset[key] += p.qty * (active[key].bars[last][5] - p.price) + p.funding - p.fee
        if not math.isclose(sum(by_asset.values()), out["net"], rel_tol=0, abs_tol=1e-6):
            raise ArithmeticError("positions do not reconcile to equity")
        rows[variant] = {
            "net": out["net"],
            "equity": out["final"],
            "return_pct": out["ret"],
            "drawdown_pct": out["dd"],
            "by_asset": by_asset,
            "fees": out["fees"],
            "funding": out["funding"],
            "skipped": out["skipped"],
            "halt": out["halted"],
            "closed": len(closed),
            "open": len(opened),
            "gross_peak": out["gross_peak"],
        }
    return rows


def compare(cache, rules, start, end, capital=1300.0, *, sensitivity=False):
    if start % STEP or end % STEP or start >= end:
        raise ValueError("expected increasing, five-minute UTC boundaries")
    daily = {s: adjusted_daily(cache, s) for s in ("NVDA", "SOXX")}
    book = schedules(daily, start, end)
    public = {s: market(cache, s, start, end) for s in ASSETS}
    markets = demo_limits(public, rules)
    sizes = book["half"][1]
    report = {
        "mode": "offline_public_replay",
        "start_ms": start,
        "through_ms": end,
        "capital": capital,
        "stock_sessions": len(sizes),
        "choppy": sum(x == 0.5 for x in sizes.values()),
        "goal_equity": capital * 2 ** ((end - start) / DAY / 365),
        "quantity_rules": {s: asdict(m.limits) for s, m in markets.items()},
        "variants": replay(markets, book, start, end, start, capital),
    }
    if sensitivity:
        report["sensitivity"] = {
            name: replay(markets, book, start, end, start, capital, **settings)
            for name, settings in (
                ("cost2", {"cost": 2}),
                ("delay5", {"delay": 1}),
                ("severe", {"severe": True}),
            )
        }
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--demo-rules", type=Path, required=True)
    parser.add_argument("--start-utc", type=ms, required=True)
    parser.add_argument("--end-utc", type=ms, required=True)
    parser.add_argument("--capital", type=float, default=1300.0)
    parser.add_argument(
        "--sensitivity", action="store_true", help="also run cost, delay and slippage stress cases"
    )
    args = parser.parse_args()
    filters = json.loads(args.demo_rules.read_text(encoding="utf-8"))
    print(
        json.dumps(
            compare(
                args.cache, filters, args.start_utc, args.end_utc, args.capital, sensitivity=args.sensitivity
            ),
            indent=2,
            allow_nan=False,
        )
    )
