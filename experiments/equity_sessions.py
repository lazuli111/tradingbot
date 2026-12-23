"""Optional daily trend signals from prior US closes. Research only.

The observation date is a US trading session; its decision runs five minutes
after the NEXT regular open. A sector switch owns at most one of SOXL/SOXS.
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bot.indicators import atr  # noqa: E402
from experiments.ai_usdt import CRYPTO, ETFS, PORTFOLIOS, STEP, load  # noqa: E402


def adjusted_daily(cache, name):
    raw = load(cache, name + "-daily")
    if raw["meta"]["symbol"] != name or raw["meta"]["currency"] != "USD":
        raise ValueError(f"Unexpected daily source for {name}")
    quote = pd.DataFrame(raw["indicators"]["quote"][0])
    prices = quote[["open", "high", "low", "close"]].copy()
    scale = pd.Series(raw["indicators"]["adjclose"][0]["adjclose"]) / quote.close
    prices = prices.mul(scale, axis=0)
    prices.index = pd.Index(raw["timestamp"], dtype="int64") * 1000
    if (not np.isfinite(prices.values).all() or (prices.values <= 0).any()
            or not prices.index.is_monotonic_increasing or not prices.index.is_unique):
        raise ValueError(f"Invalid adjusted data for {name}")
    return prices


def next_day(prices, horizons=(20, 60)):
    """Direction + fractional ATR stop using exclusively prior session data."""
    above, below = [], []
    for period in horizons:
        sma = prices.close.rolling(period).mean()
        above.append(prices.close > sma)
        below.append(prices.close < sma)
    direction = np.logical_and.reduce(above).astype(int) - np.logical_and.reduce(below).astype(int)
    risk = 2 * atr(prices, 14) / prices.close
    return pd.DataFrame({"side": direction, "distance": risk}, index=prices.index).shift(1).dropna()


def decisions(universe, portfolio, horizons=(20, 60)):
    names = set(PORTFOLIOS[portfolio]) - set(CRYPTO)
    if "SWITCH" in names:
        names.remove("SWITCH")
        names.update(("SOXL", "SOXS", "SOXX"))
    if not names:
        return {}
    signals = {name: next_day(universe[name], horizons) for name in sorted(names)}
    common = sorted(set.intersection(*(set(frame.index) for frame in signals.values())))
    result = {}
    for ts in common:
        choices = {}
        for key in PORTFOLIOS[portfolio]:
            if key in CRYPTO:
                continue
            if key == "SWITCH":
                trend = int(signals["SOXX"].at[ts, "side"])
                asset = "SOXS" if trend < 0 else "SOXL"
                side = int(trend != 0)
            else:
                asset = key
                side = int(signals[asset].at[ts, "side"])
                if key in ETFS or portfolio == "long_stocks":
                    side = max(0, side)
            choices[key] = (asset, side, float(signals[asset].at[ts, "distance"]))
        result[int(ts) + STEP] = choices
    return result
