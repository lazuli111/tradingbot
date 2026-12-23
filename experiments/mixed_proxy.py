"""Check longer regimes without passing off pre-listing prices as perpetuals.

Crypto uses the actual 5-minute market and historical funding. Equity prices
come from daily adjusted OHLC. The open is observed at the US regular open and
the range and close only at 21:00 UTC. There is no fabricated intraday path.
Between these events the last observable proxy value is held. A daily gross
financing assumption substitutes for perpetual funding and short borrow.
Do not concatenate these results with actual equity-perpetual backtests.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from experiments.ai_usdt import (  # noqa: E402
    CRYPTO, DAY, END, STEP, Case, Market, MarketLimits, load, ms, run,
)
from experiments.annual_windows import ORIGIN, long_market  # noqa: E402
from experiments.equity_sessions import adjusted_daily, decisions  # noqa: E402


def proxy(cache, frame, name, carry=.05, start=ORIGIN, end=END):
    # A missing pre-IPO quote can never be used as a fill.
    series = [None] * ((end - start) // STEP)
    previous = frame[frame.index < start]
    last = float(previous.close.iloc[-1]) if len(previous) else None
    tick = (last,) * 6 if last else None
    cursor = 0
    for ts, op, hi, lo, close in frame.loc[start:end-1].itertuples(name=None):
        i = (ts - start) // STEP
        stop = ((ts // DAY) * DAY + 21*3600_000 - start) // STEP - 1
        if not (ts % STEP == 0 and cursor <= i < stop < len(series)):
            raise ValueError("incomplete proxy session")
        series[cursor:i] = [tick] * (i - cursor)
        series[i:stop] = [(op,) * 6] * (stop - i)
        series[stop] = (op, close, op, hi, lo, close)
        cursor = stop + 1
        tick = (close,) * 6
    series[cursor:] = [tick] * (len(series) - cursor)
    limits = MarketLimits.from_binance(load(cache, "rules")[name + "USDT"])
    return Market(limits, {}, {}, series, float("inf"), annual_carry=carry)


def windows(name):
    if name == "demo_mix":
        for year in range(2021, 2026):
            yield "year", ms(str(year)), ms(str(year+1))
        yield "continuous", ORIGIN, END
    else:
        # SNDK independently listed in 2025. Leave at least 60 observations before use.
        yield "since_warmup", ms("2025-06-01"), END
        for date in pd.date_range("2025-06-01", "2025-12-01", freq="MS"):
            yield "rolling", ms(date), ms(date) + 365 * DAY
    yield "trailing", END - 365 * DAY, END


def analyze(cache, audit):
    daily = {s: adjusted_daily(cache, s) for s in ("NVDA", "MU", "SNDK")}
    markets = {s: long_market(cache, audit, s) for s in CRYPTO}
    markets.update({s: proxy(cache, bars, s) for s, bars in daily.items()})
    data = []
    for name in ("mix_stocks", "equity_tilt", "demo_mix", "stocks"):
        signals = {ts - STEP: act for ts, act in decisions(daily, name, (20,)).items()}
        for lev, multiplier in ((2, 1), (2, 2), (2, 3), (3, 2), (3, 3)):
            case = Case(name, lev, stock_risk=multiplier, cash_stocks=True)
            for label, a, b in windows(name):
                stat, fills, *_ = run(markets, case, a, b, ORIGIN, sessions=signals)
                equity_net = sum(f["net"] for f in fills if f["symbol"] not in CRYPTO)
                data.append(dict(period=label, proxy=True, equity_net=equity_net, **stat))
            print(name, lev, multiplier, "done", flush=True)
    return pd.DataFrame(data)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--cache", type=Path, required=True)
    ap.add_argument("--audit", type=Path, required=True)
    args = ap.parse_args()
    results = analyze(args.cache, args.audit)
    (args.cache / "results").mkdir(parents=True, exist_ok=True)
    results.to_csv(args.cache / "results" / "mixed_proxy.csv", index=False)
    print(results.query("period == 'trailing'")[["portfolio", "leverage", "stock_risk", "ret",
                                                 "dd", "halted"]].round(2).to_string(index=False))
