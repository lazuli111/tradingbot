"""4h shared-equity stress replay. Offline, uses archived public Binance JSON snapshots.

Inputs in --cache: rules.json keyed by symbol, {SYMBOL}-klines.json (4h) and
{SYMBOL}-fundingRate.json. Rules are held constant across history to answer a
sizing question with today's constraints. Bar opens proxy the mark for minimum
notional. This is not a reproduction of intrabar Demo fills or liquidations.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from collections import Counter
from dataclasses import dataclass, replace
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bot.engine.backtest import funding_per_bar  # noqa: E402
from bot.indicators import atr  # noqa: E402
from bot.order_limits import MarketLimits  # noqa: E402
from bot.strategies.ma_cross import MACross  # noqa: E402

STEP = 14_400_000
DAY = 86_400_000
BASKETS = {"USDT": ["BTC", "SOL"], "USDC": "BTC SOL ETH XRP LTC BCH ADA LINK BNB".split()}


def utc_ms(day):
    return int(pd.Timestamp(day, tz="UTC").timestamp() * 1000)


def history(cache, symbol):
    bars = json.loads((cache / f"{symbol}-klines.json").read_text())
    frame = pd.DataFrame([x[:5] for x in bars], columns="timestamp open high low close".split())
    frame = frame.astype(dict.fromkeys(["open", "high", "low", "close"], float))
    if not (frame.timestamp.diff().dropna() == STEP).all():
        raise ValueError(f"{symbol} 4h K 线不连续")
    raw = json.loads((cache / f"{symbol}-fundingRate.json").read_text())
    funding = pd.DataFrame([(f["fundingTime"], float(f["fundingRate"])) for f in raw],
                           columns=["timestamp", "rate"])
    if (funding.empty or funding.timestamp.iloc[0] > frame.timestamp.iloc[0] + 2 * STEP
            or funding.timestamp.iloc[-1] < frame.timestamp.iloc[-1] - 2 * STEP
            or not funding.timestamp.diff().dropna().between(1, 2 * STEP + 60_000).all()):
        raise ValueError(f"{symbol} 资金费历史不足或不连续")
    frame["funding"] = funding_per_bar(frame, funding, STEP)
    frame["signal"] = MACross(fast=20, slow=50, adx_min=20).signals(frame)
    frame["dist"] = atr(frame, 14) * 2
    return frame.set_index("timestamp")


@dataclass(frozen=True)
class Scenario:
    capital: float
    risk: float
    leverage: int
    cost: float = 0.0005  # per side, both fee and slippage
    delay: int = 0
    confirm: bool = False
    continuous: bool = False
    weights: tuple[float, ...] = ()


@dataclass
class Holding:
    qty: float  # signed
    entry: float
    stop: float


def replay(frames, rules, start, end, cfg):
    if not (cfg.capital > 0 and 0 < cfg.risk <= .03 and 1 <= cfg.leverage <= 3 and cfg.delay in (0, 1)):
        raise ValueError("invalid scenario")
    names = list(frames)
    weights = cfg.weights or (1 / len(names),) * len(names)
    if len(weights) != len(names) or min(weights) < 0 or sum(weights) > 1.000001:
        raise ValueError("invalid weights")
    ts = np.arange(start, end, STEP)
    if not len(ts):
        raise ValueError("empty window")
    columns = ["open", "high", "low", "close", "funding", "signal", "dist"]
    rows = []
    for name in names:
        index = np.arange(start - 2 * STEP, end, STEP)
        subset = frames[name].reindex(index)[columns]
        if not np.isfinite(subset.to_numpy()).all():
            raise ValueError(f"{name} missing data or warmup")
        rows.append(subset.to_numpy().tolist())
    cash = peak = day_start = cfg.capital
    book: dict[int, Holding] = {}
    last = [0] * len(names)
    counts = Counter()
    fees = funding = 0.0
    halted = None
    curve = []
    skipped = set()
    opportunities = set()
    regime = [0] * len(names)

    def exit_position(j, ref):
        nonlocal cash, fees
        p = book.pop(j)
        executed = ref * (1 - math.copysign(cfg.cost, p.qty))
        fee = abs(p.qty) * executed * cfg.cost
        cash += p.qty * (executed - p.entry) - fee
        fees += fee
        counts["closed"] += 1

    for k, stamp in enumerate(ts, 2):
        if halted is not None:
            curve.append(cash)
            continue
        price = [r[k][0] for r in rows]
        for j, p in book.items():
            flow = -p.qty * price[j] * rows[j][k][4]
            cash += flow
            funding += flow
        equity = cash + sum(p.qty * (price[j] - p.entry) for j, p in book.items())
        if stamp % DAY == 0:
            day_start = equity
        for j, bars in enumerate(rows):
            prev = bars[k - 1 - cfg.delay]
            target, distance = int(prev[5]), prev[6]
            earlier = int(bars[k - 2 - cfg.delay][5]) if k >= 2 + cfg.delay else 0
            if earlier != target:
                regime[j] += 1
            if target == last[j]:
                continue  # stay flat after a stop until signal changes
            if j in book:
                exit_position(j, price[j])
            last[j] = 0
            if not target or not weights[j] or (cfg.confirm and target != earlier):
                continue
            if equity <= day_start * .97 or distance <= 0:
                continue
            budget = equity * weights[j]
            qty = min(budget * cfg.risk / distance, budget / (price[j] * (1 + cfg.cost)
                      * (1 / cfg.leverage + cfg.cost)))
            token = (j, regime[j])
            opportunities.add(token)
            if not cfg.continuous:
                qty = rules[names[j]].entry(qty, price[j])
            if not qty:
                skipped.add(token)
                continue
            counts[names[j]] += 1
            executed = price[j] * (1 + target * cfg.cost)
            fee = qty * executed * cfg.cost
            fees += fee
            cash -= fee
            book[j] = Holding(target * qty, executed, executed - target * distance)
            last[j] = target

        for j, p in list(book.items()):
            op, high, low = rows[j][k][:3]
            if p.qty > 0 and low <= p.stop:
                exit_position(j, min(op, p.stop))
            elif p.qty < 0 and high >= p.stop:
                exit_position(j, max(op, p.stop))
        value = cash + sum(p.qty * (rows[j][k][3] - p.entry) for j, p in book.items())
        peak = max(peak, value)
        if value <= .8 * peak or stamp == ts[-1]:
            if value <= .8 * peak:
                halted = int(stamp) + STEP
            for j in list(book):
                exit_position(j, rows[j][k][3])
            value = cash
        curve.append(value)

    gross = np.array([cfg.capital, *curve])
    daily = pd.Series(curve, index=pd.to_datetime(ts, unit="ms")).resample("1D").last()
    returns = np.diff([cfg.capital, *daily]) / np.array([cfg.capital, *daily[:-1]])
    return dict(net_pct=(cash / cfg.capital - 1) * 100, dd_pct=min(gross / np.maximum.accumulate(gross) - 1) * 100,
                daily_sharpe=returns.mean() * math.sqrt(365) / returns.std() if returns.std() else 0,
                closed=counts["closed"], btc=counts[names[0]], regimes=len(opportunities),
                limited=len(skipped), btc_signals=sum(j == 0 for j, _ in opportunities),
                btc_limited=sum(j == 0 for j, _ in skipped), fees=fees, funding=funding,
                halted=str(pd.Timestamp(halted, unit="ms")) if halted else "")


def scenarios(asset):
    base = Scenario(500, .01, 1) if asset == "USDT" else Scenario(5000, .03, 3)
    variants = {"base": base, "continuous": replace(base, continuous=True),
                "confirm": replace(base, confirm=True)}
    if asset == "USDT":
        variants.update(btc60=replace(base, weights=(.6, .4)), btc40=replace(base, weights=(.4, .6)))
    else:
        variants.update(risk1=Scenario(5000, .01, 1), risk2=Scenario(5000, .02, 2),
                        small=Scenario(500, .03, 3))
    return variants


def run(cache):
    market = json.loads((cache / "rules.json").read_text())
    results = []
    for asset, coins in BASKETS.items():
        frames = {c + asset: history(cache, c + asset) for c in coins}
        rules = {s: MarketLimits.from_binance(market[s]) for s in frames}
        end = min(frame.index[-1] + STEP for frame in frames.values())
        windows = ([("2021-01-01", "2024-01-01"), ("2024-01-01", "2026-10-21"),
                    ("2026-10-21 12:00", None)] if asset == "USDT" else
                   [("2025-05-01", "2026-01-01"), ("2026-01-01", "2026-11-02"),
                    ("2026-11-02 16:00", None)])
        for first, until in windows:
            for label, case in scenarios(asset).items():
                for mode, cfg in [("normal", case), ("2x_cost", replace(case, cost=.001)),
                                  ("delay", replace(case, delay=1))]:
                    stats = replay(frames, rules, utc_ms(first), utc_ms(until) if until else end, cfg)
                    results.append(dict(asset=asset, start=first, until=until or str(pd.Timestamp(end, unit="ms")),
                                        model=label, stress=mode, **stats))
    return pd.DataFrame(results)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, required=True)
    args = parser.parse_args()
    out = run(args.cache)
    out.to_csv(args.cache / "replay.csv", index=False, float_format="%.6f")
    print(out.loc[out.stress == "normal", ["asset", "start", "model", "net_pct", "dd_pct", "closed",
                                         "btc", "btc_signals", "btc_limited", "halted"]].round(2).to_string(index=False))
