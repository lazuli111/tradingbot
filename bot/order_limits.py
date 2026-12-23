"""Checks for linear Binance perp entries. Never round up to satisfy an exchange floor."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_DOWN, ROUND_UP
from math import isfinite, lcm


@dataclass(frozen=True)
class MarketLimits:
    step: float
    minimum: float
    maximum: float
    min_notional: float

    @classmethod
    def from_binance(cls, info: dict) -> MarketLimits:
        filters = {row["filterType"]: row for row in info["filters"]}
        sizes = [filters["LOT_SIZE"], filters["MARKET_LOT_SIZE"]]
        steps = [Decimal(row["stepSize"]) for row in sizes]
        scale = 10 ** max(0, *(-v.as_tuple().exponent for v in steps))
        step = lcm(*(int(v * scale) for v in steps if v > 0)) / scale
        if not any(v > 0 for v in steps):
            raise ValueError("交易所未提供有效数量步长")
        minimum = max(float(row["minQty"]) for row in sizes)
        maximum = min(float(row["maxQty"]) for row in sizes if float(row["maxQty"]) > 0)
        cost = float(filters["MIN_NOTIONAL"]["notional"])
        if not all(map(isfinite, (step, minimum, maximum, cost))) or not (
                0 < step <= maximum and 0 <= minimum <= maximum and cost > 0):
            raise ValueError("无效的市价单交易规则")
        return cls(step, minimum, maximum, cost)

    def _round(self, qty: Decimal, rounding: str) -> float:
        step = Decimal(str(self.step))
        return float((qty / step).to_integral_value(rounding=rounding) * step)

    def smallest(self, mark: float) -> float:
        if not isfinite(mark) or mark <= 0:
            raise ValueError("无效标记价")
        floor = max(Decimal(str(self.minimum)), Decimal(str(self.min_notional)) / Decimal(str(mark)))
        return self._round(floor, ROUND_UP)

    def entry(self, qty: float, mark: float) -> float:
        if not isfinite(qty) or qty <= 0:
            return 0.0
        rounded = self._round(Decimal(str(min(qty, self.maximum))), ROUND_DOWN)
        return rounded if rounded >= self.smallest(mark) else 0.0
