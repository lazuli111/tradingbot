"""Read-only replay of Binance USDT equity perps and a crypto control.

Offline by design. Public snapshots only, no .env, exchange clients or order paths.
Signals use completed 4h trade candles. Stop checks and equity use 5m mark prices.
See RESEARCH.md for contract adjustments, costs, sizing and limitations.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from decimal import Decimal
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bot.indicators import atr  # noqa: E402
from bot.order_limits import MarketLimits  # noqa: E402
from bot.strategies.ma_cross import MACross  # noqa: E402

STEP = 300_000
BAR = 48 * STEP
DAY = 288 * STEP
CRYPTO = ("BTC", "SOL")
ETFS = ("SOXL", "SOXS")
# SWITCH is one long-only sleeve. SOXL's negative trend switches it to SOXS.
PORTFOLIOS = {
    "crypto": {"BTC": .5, "SOL": .5},
    "stocks": {"NVDA": .5, "SNDK": .5},
    "long_stocks": {"NVDA": .5, "SNDK": .5},
    "nvda": {"NVDA": 1.},
    "sndk": {"SNDK": 1.},
    "soxl": {"SOXL": 1.},
    "soxs": {"SOXS": 1.},
    "switch": {"SWITCH": 1.},
    "tech": {"NVDA": 1/3, "SNDK": 1/3, "SWITCH": 1/3},
    "mix": {"BTC": .25, "SOL": .25, "NVDA": 1/6, "SNDK": 1/6, "SWITCH": 1/6},
    "mix_stocks": {"BTC": .25, "SOL": .25, "NVDA": .25, "SNDK": .25},
    "core": {"BTC": 1/3, "SOL": 1/3, "NVDA": 1/6, "SNDK": 1/6},
    "equity_tilt": {"BTC": 1/6, "SOL": 1/6, "NVDA": 1/3, "SNDK": 1/3},
    "crypto40": {"BTC": .4, "SOL": .6},
    "balanced40": {"BTC": .2, "SOL": .3, "NVDA": .25, "SNDK": .25},
    "demo_pair": {"NVDA": .5, "MU": .5},
    "demo_mix": {"BTC": .25, "SOL": .25, "NVDA": .25, "MU": .25},
    "chips": {"NVDA": .25, "AMD": .25, "AVGO": .25, "MU": .25},
    "qqq": {"QQQ": 1.},
}
LEVERS = (1., 1.5, 2., 3.)


def ms(date):
    return int(pd.Timestamp(date, tz="UTC").timestamp() * 1000)


def stamp(ts):
    return pd.Timestamp(int(ts), unit="ms").isoformat()


START, END = ms("2026-08-01"), ms("2026-12-12 08:00")
# Binance notice 45119cc3b6ef4eb8b116057df3895279. Stay flat during the adjustment.
BLACKOUT = ms("2026-11-20")
NORMAL = ms("2026-11-20 16:00")
SPLIT = ms("2026-11-20 02:45")  # first adjusted 5m trade candle in the saved feed


def load(cache, name):
    return json.loads((cache / (name + ".json")).read_text(encoding="utf-8"))


def read_bars(cache, name, step, split=False):
    raw = load(cache, name)
    df = pd.DataFrame([r[:6] for r in raw], columns="ts open high low close volume".split())
    if df.empty or (df.ts % step != 0).any() or not df.ts.diff().dropna().eq(step).all():
        raise ValueError(f"{name}: missing or duplicate bars")
    df = df.set_index("ts").astype(float)
    cols = ["open", "high", "low", "close"]
    if (df[cols] <= 0).any().any() or not np.isfinite(df.values).all():
        raise ValueError(f"{name}: bad prices")
    if split:
        # Normalize indicator history. Backtest stays flat over the entire split.
        before = df.index < SPLIT // step * step
        if before.any() and not before.all():
            ratio = df.loc[before, "close"].iloc[-1] / df.loc[~before, "open"].iloc[0]
            if not 7 < ratio < 9:
                raise ValueError("Check SNDK series for an already adjusted split")
        df.loc[before, cols] /= 8
    return df


def features(hourly):
    """A signal indexed at T only uses hourly observations strictly before T."""
    group = hourly.groupby(hourly.index // BAR * BAR)
    bars = group.agg({"open": "first", "high": "max", "low": "min", "close": "last"})
    bars = bars[group.size() == 4].copy()
    bars["signal"] = MACross(fast=20, slow=50, adx_min=20).signals(bars)
    bars["distance"] = atr(bars, 14) * 2
    bars.index += BAR
    return bars


@dataclass
class Market:
    limits: MarketLimits
    signals: dict
    funding: dict
    # Each tuple contains trade open, trade close, mark open, high, low and close.
    bars: list
    median_quote_volume: float
    annual_carry: float = 0.  # daily underlying proxy only, never added to actual perpetual rates


def market(cache, name, start=START, end=END):
    s = name + "USDT"
    info = load(cache, "rules")[s]
    expected = "PERPETUAL" if name in CRYPTO else "TRADIFI_PERPETUAL"
    if (info["status"] != "TRADING" or info["marginAsset"] != "USDT"
            or info["contractType"] != expected):
        raise ValueError(f"{s}: unexpected instrument")
    hourly = read_bars(cache, s+"-klines", 3_600_000, name == "SNDK")
    featured = features(hourly)
    if len(featured.loc[:start]) < 60:
        raise ValueError(f"{s}: insufficient indicator warmup")
    signals = {int(ts): (int(sig), float(dist)) for ts, sig, dist in
               featured[["signal", "distance"]].itertuples(name=None)}
    # Quantities are in post-split units. Pre-split 0.01 shares correspond to 0.08 now.
    trades = read_bars(cache, s+"-5m-klines", STEP, name == "SNDK")
    marks = read_bars(cache, s+"-5m-markPriceKlines", STEP)
    if name == "SNDK":
        # Mark and trade series switch at different instants. No fills during the halt.
        marks.loc[marks.index < BLACKOUT, :] /= 8
        marks.loc[(marks.index >= BLACKOUT) & (marks.index < NORMAL), :] = trades.loc[
            (trades.index >= BLACKOUT) & (trades.index < NORMAL), :]
    index = np.arange(start, end, STEP)
    combined = np.column_stack([trades.loc[index, ["open", "close"]], marks.loc[index, ["open", "high", "low", "close"]]])
    funding, seen = {}, set()
    for r in load(cache, s+"-fundingRate"):
        ts = r["fundingTime"] // STEP * STEP
        if start <= ts < end:
            # Binance publishes Special and Regular cash flows seconds apart.
            key = (r["fundingTime"], r.get("rateType", "Regular"))
            if key in seen:
                raise ValueError("duplicate settlement")
            seen.add(key)
            multiplier = 8 if name == "SNDK" and ts < SPLIT else 1
            funding[ts] = funding.get(ts, 0.) + float(r["fundingRate"]) * float(r["markPrice"]) / multiplier
    if max(np.diff([start, *sorted(funding), end])) > 8 * 3600_000:
        raise ValueError(f"{s}: funding gap")
    notional = trades.volume * trades.close
    if name == "SNDK":
        notional.loc[notional.index < SPLIT] *= 8
    return Market(MarketLimits.from_binance(info), signals, funding, combined.tolist(),
                  float(notional.iloc[-30*288:].median()))


@dataclass(frozen=True)
class Case:
    portfolio: str
    leverage: float = 1
    sizing: str = "scaled"
    cost: float = 1
    delay: int = 0
    capital: float = 1300
    drawdown: float = .20
    cash_stocks: bool = False  # keep the equity-perp legs at or below their unlevered allocations
    brake: bool = False  # halve new allocations halfway to the drawdown guard
    stock_risk: float = 1.  # separate bracket of ATR budgets, never changes the notional caps
    trail_stocks: bool = False  # ratchet at a scheduled stock decision, using only the opening mark
    trim_stocks: bool = False  # reapply the 95%-of-sleeve notional cap when a holding drifts
    min_trim: bool = False  # model a venue that enforces entry notional even for reductions
    stop_extra: float = 0.  # extra adverse slippage on stops/guard exits, beyond regular costs
    stock_slip: float = .001

    def __post_init__(self):
        if (self.portfolio not in PORTFOLIOS or self.leverage not in LEVERS
                or self.sizing not in ("scaled", "cap", "fixed")
                or not all(math.isfinite(n) and n > 0 for n in (self.cost, self.capital))
                or not 0 < self.drawdown < 1
                or self.stock_risk not in (1., 2., 3.)
                or (self.stock_risk != 1. and self.sizing != "scaled")
                or (self.trim_stocks and not self.cash_stocks)
                or not 0 <= self.stop_extra < .1 or not 0 <= self.stock_slip < .1
                or self.delay not in (0, 1, 48)):
            raise ValueError("invalid research case")


@dataclass
class Trade:
    symbol: str
    qty: float
    price: float
    ts: int
    stop: float
    fee: float
    funding: float = 0


def target(key, portfolio, markets, at):
    source = "SOXL" if key == "SWITCH" else key
    side, distance = markets[source].signals[at]
    if key == "SWITCH":
        symbol = "SOXS" if side < 0 else "SOXL"
        return symbol, int(side != 0), markets[symbol].signals[at][1]
    if source in ETFS or portfolio == "long_stocks":
        side = max(0, side)
    return source, side, distance


def size_order(name, at, mark, limits, weight, equity, room, distance, case):
    if not all(math.isfinite(x) and x > 0 for x in (mark, room, distance, weight, equity)):
        return 0.
    ceiling = 1 if case.cash_stocks and name not in CRYPTO else case.leverage
    cap = ceiling * .95 * weight * equity
    risk = .01 * (case.leverage if case.sizing == "scaled" else 1)
    if name not in CRYPTO:
        risk *= case.stock_risk
    budget = math.inf if case.sizing == "fixed" else weight * equity * risk / distance
    qty = min(budget, min(cap, room) / mark)
    factor = 8 if name == "SNDK" and at < SPLIT else 1
    return limits.entry(qty / factor, mark * factor) * factor


def needed(portfolio):
    result = set(PORTFOLIOS[portfolio])
    if "SWITCH" in result:
        result.remove("SWITCH")
        result.update(ETFS)
    return sorted(result)


def run(markets, case, start=START, end=END, origin=START, *, close_end=True, sessions=None,
        allocations=None, stock_scale=None):
    """One independent account and a latched 20% drawdown guard. No new deposits."""
    if not origin <= start < end or start % STEP or end % STEP:
        raise ValueError("invalid window")
    weights = PORTFOLIOS[case.portfolio] if allocations is None else allocations
    if not weights or not all(math.isfinite(w) and 0 < w <= 1 for w in weights.values()):
        raise ValueError("invalid weights")
    if not math.isclose(sum(weights.values()), 1):
        raise ValueError("weights must sum to one")
    book: dict[str, Trade] = {}
    last = {}
    trades, curve = [], []
    wallet = peak = daily = case.capital
    fees = funding = turnover = total_gross = max_gross = 0.
    maximum_risk = max_load = max_adverse = 0.
    fee = .0005 * case.cost
    halted = None
    breaches = 0
    rejected = 0
    reduced = 0

    def slippage(symbol):
        return (.0005 if symbol in CRYPTO else case.stock_slip) * case.cost

    def close(key, reference, ts, why):
        nonlocal wallet, fees, turnover
        p = book.pop(key)
        extra = case.stop_extra if why in ("stop", "guard") else 0.
        fill = reference * (1 - math.copysign(slippage(p.symbol) + extra, p.qty))
        turnover += abs(p.qty) * fill
        commission = abs(p.qty) * fill * fee
        gross = p.qty * (fill - p.price)
        fees += commission
        wallet += gross - commission
        trades.append(dict(symbol=p.symbol, entry=stamp(p.ts), exit=stamp(ts), direction="long" if p.qty > 0 else "short",
                           quantity=abs(p.qty), entry_price=p.price, exit_price=fill, fees=commission + p.fee,
                           gross=gross, funding=p.funding, net=gross + p.funding - commission - p.fee, reason=why))

    def mark(i, field):
        return wallet + sum(p.qty * (markets[p.symbol].bars[i][field] - p.price) for p in book.values())

    def trim(key, ts, i):
        """Cut excess notional only. Never add to a holding or change the residual stop."""
        p = book[key]
        m = markets[p.symbol]
        price = m.bars[i][2]
        cap = .95 * weights[key] * mark(i, 2)
        if abs(p.qty) * price <= cap:
            return
        factor = 8 if p.symbol == "SNDK" and ts < SPLIT else 1
        limits = m.limits
        # A reduction rounds down to whole contract steps. A sub-lot excess waits.
        total = Decimal(str(abs(p.qty)))
        step = Decimal(str(limits.step)) * factor
        units = (total - Decimal(str(cap/price))) // step
        part = units * step
        minimum = Decimal(str(limits.minimum)) * factor
        if part < max(step, minimum) or (case.min_trim and float(part)*price < limits.min_notional):
            return
        if total - part < max(step, minimum):
            close(key, m.bars[i][0], ts, "trim")
            return
        fraction = float(part / total)
        book[key] = Trade(p.symbol, math.copysign(float(part), p.qty), p.price, p.ts,
                          p.stop, p.fee*fraction, p.funding*fraction)
        close(key, m.bars[i][0], ts, "trim")
        book[key] = Trade(p.symbol, math.copysign(float(total-part), p.qty), p.price, p.ts,
                          p.stop, p.fee*(1-fraction), p.funding*(1-fraction))

    def flatten(i, ts, why, field):
        for key in list(book):
            close(key, markets[book[key].symbol].bars[i][field], ts, why)

    for ts in range(start, end, STEP):
        i = (ts - origin) // STEP
        if halted is not None:
            curve.append(wallet)
            continue
        for p in book.values():
            flow = -p.qty * markets[p.symbol].funding.get(ts, 0.)
            if ts % DAY == 0 and markets[p.symbol].annual_carry:
                flow -= abs(p.qty) * markets[p.symbol].bars[i][2] * markets[p.symbol].annual_carry / 365
            wallet += flow
            funding += flow
            p.funding += flow

        if ts % DAY == 0 or ts == start:
            daily = mark(i, 2)
        if ts == BLACKOUT:
            for key, position in list(book.items()):
                if position.symbol == "SNDK":
                    close(key, markets["SNDK"].bars[i][0], ts, "split")
        if BLACKOUT <= ts < NORMAL:
            for key, action in list(last.items()):
                if action and action[0] == "SNDK":
                    last.pop(key)
        if mark(i, 2) <= (1 - case.drawdown) * peak:
            flatten(i, ts, "guard", 0)
            halted = ts
            curve.append(wallet)
            continue

        decision = ts - case.delay * STEP
        today = sessions.get(decision) if sessions is not None else None
        if decision % BAR == 0 or today is not None:
            requests = []
            for key, weight in weights.items():
                if sessions is None and key == "SNDK" and BLACKOUT <= ts < NORMAL:
                    continue
                if key in CRYPTO or sessions is None:
                    if decision % BAR:
                        continue
                    name, side, distance = target(key, case.portfolio, markets, decision)
                else:
                    if today is None:
                        continue
                    name, side, fraction = today[key]
                    if name == "SNDK" and BLACKOUT <= ts < NORMAL:
                        side = 0
                    if stock_scale is not None:
                        scale = stock_scale[decision]
                        if not 0 <= scale <= 1:
                            raise ValueError("invalid stock risk multiplier")
                        weight *= scale
                    distance = fraction * markets[name].bars[i][2]
                if last.get(key) == (name, side):
                    if case.trim_stocks and name not in CRYPTO and key in book:
                        trim(key, ts, i)
                    if case.trail_stocks and name not in CRYPTO and key in book and distance > 0:
                        current = book[key]
                        observed = markets[name].bars[i][2]
                        level = observed - side * distance
                        current.stop = max(current.stop, level) if side > 0 else min(current.stop, level)
                    continue
                if key in book:
                    close(key, markets[book[key].symbol].bars[i][0], ts, "signal")
                last[key] = None
                if side and weight > 0:
                    requests.append((key, name, side, distance, weight))
            for key, name, side, distance, weight in requests:
                equity = mark(i, 2)
                if equity <= daily * .97 or equity <= (1 - case.drawdown) * peak:
                    continue
                trade_open, _, mark_open = markets[name].bars[i][:3]
                used = sum(abs(p.qty) * markets[p.symbol].bars[i][2] for p in book.values())
                room = equity * case.leverage * .95 - used
                if case.brake and equity <= peak * (1 - case.drawdown / 2):
                    weight *= .5
                    reduced += 1
                qty = size_order(name, ts, mark_open, markets[name].limits, weight, equity, room, distance, case)
                if qty <= 0:
                    rejected += 1
                    continue
                execution = trade_open * (1 + side * slippage(name))
                charge = qty * execution * fee
                wallet -= charge
                fees += charge
                turnover += qty * execution
                p = Trade(name, qty * side, execution, ts, execution - side * distance, charge)
                book[key] = p
                last[key] = (name, side)
                maximum_risk = max(maximum_risk, qty * distance / equity)
                volume = markets[name].median_quote_volume
                max_load = max(max_load, qty * execution / volume if volume > 0 else math.inf)

        gross = 0.
        for key, p in list(book.items()):
            trade_open, _, op, high, low, _ = markets[p.symbol].bars[i]
            gross += abs(p.qty) * op
            long = p.qty > 0
            adverse = (p.price - low if long else high - p.price) / p.price
            max_adverse = max(max_adverse, adverse)
            # Flag extreme bars; not a tier-specific liquidation simulator.
            collateral = 1 if case.cash_stocks and p.symbol not in CRYPTO else math.ceil(case.leverage)
            if adverse >= 1 / collateral - .04:
                breaches += 1
            if (long and low <= p.stop) or (not long and high >= p.stop):
                ref = min(p.stop, trade_open) if long and op <= p.stop else (
                    max(p.stop, trade_open) if not long and op >= p.stop else p.stop)
                close(key, ref, ts + STEP, "stop")

        ratio = gross / max(curve[-1] if curve else case.capital, .01)
        max_gross = max(max_gross, ratio)
        total_gross += ratio
        equity = mark(i, 5)
        peak = max(peak, equity)
        if equity <= peak * (1 - case.drawdown):
            halted = ts + STEP
            flatten(i, halted, "guard", 1)
            equity = wallet
        elif ts + STEP == end and close_end:
            flatten(i, end, "end", 1)
            equity = wallet
        curve.append(equity)
    values = np.array([case.capital, *curve])
    net = values[-1] - case.capital
    if close_end and not math.isclose(net, sum(t["net"] for t in trades), abs_tol=1e-6):
        raise ArithmeticError("round trips do not reconcile")
    result = dict(portfolio=case.portfolio, leverage=case.leverage, sizing=case.sizing, cost=case.cost,
                  delay=case.delay, start=stamp(start), end=stamp(end), capital=case.capital,
                  brake=case.brake, reduced_attempts=reduced, cash_stocks=case.cash_stocks,
                  stock_risk=case.stock_risk, trail_stocks=case.trail_stocks, trim_stocks=case.trim_stocks,
                  min_trim=case.min_trim, stop_extra=case.stop_extra, stock_slip=case.stock_slip,
                  net=net, final=values[-1], ret=100 * net / case.capital,
                  dd=100 * min(values / np.maximum.accumulate(values) - 1),
                  fees=fees, funding=funding, trades=len(trades), wins=sum(t["net"] > 0 for t in trades),
                  stopped=sum(t["reason"] == "stop" for t in trades), skipped=rejected, turnover=turnover,
                  gross_mean=total_gross / len(curve), gross_peak=max_gross,
                  max_order_risk_pct=maximum_risk * 100, max_order_vs_median_5m_pct=max_load * 100,
                  max_adverse_pct=100 * max_adverse, margin_flags=breaches,
                  halted=stamp(halted) if halted is not None else "")
    return result, trades, values, book


def load_set(cache, names):
    return {name: market(cache, name) for name in sorted({s for p in names for s in needed(p)})}


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--cache", type=Path, required=True)
    ap.add_argument("--portfolios", default=",".join(PORTFOLIOS))
    ap.add_argument("--capital", type=float, default=1300)
    ap.add_argument("--out", type=Path, default=Path("reports/ai-usdt/results"))
    args = ap.parse_args()
    names = args.portfolios.split(",")
    markets = load_set(args.cache, names)
    args.out.mkdir(parents=True, exist_ok=True)
    full, audit, daily = [], [], []
    for portfolio in names:
        cases = [Case(portfolio, lev, mode, capital=args.capital)
                 for lev in LEVERS for mode in ("scaled", "fixed", "cap")]
        for case in cases:
            row, fills, values, _ = run(markets, case)
            full.append(row)
            audit.extend(dict(portfolio=portfolio, sizing=case.sizing, leverage=case.leverage, **f) for f in fills)
            for i in [*range(0, len(values) - 1, 288), len(values) - 1]:
                daily.append(dict(portfolio=portfolio, sizing=case.sizing, leverage=case.leverage,
                                  ts=stamp(START + i * STEP), equity=values[i]))
    for file, table in [("matrix", full), ("trades", audit), ("daily", daily)]:
        pd.DataFrame(table).to_csv(args.out / (file + ".csv"), index=False, float_format="%.9f")
    print(pd.DataFrame(full).query("sizing == 'scaled'").pivot(index="portfolio", columns="leverage",
                                                              values=["ret", "dd"]).round(2))


if __name__ == "__main__":
    main()
