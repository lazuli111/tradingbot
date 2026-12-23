"""Configuration loading and validation."""
from __future__ import annotations

import os
from dataclasses import dataclass, field, fields, is_dataclass
from pathlib import Path

import yaml
from dotenv import load_dotenv

from .halt import HALT_FILE

MARKETS = ("spot", "perp")


@dataclass
class FeeConfig:
    spot: float = 0.001
    perp: float = 0.0005


@dataclass
class StrategyConfig:
    name: str = "ma_cross"
    params: dict = field(default_factory=dict)


@dataclass
class RiskConfig:
    risk_per_trade: float = 0.01
    atr_period: int = 14
    stop_atr_mult: float = 2.0
    take_profit_atr_mult: float | None = None
    leverage: float = 1.0
    max_leverage: float = 3.0
    max_position_pct: float = 1.0
    daily_loss_limit: float = 0.03
    max_drawdown: float = 0.20


@dataclass
class LiveConfig:
    poll_seconds: int = 30
    warmup_bars: int = 300
    db_path: str = "data/trades.db"
    # 多品种并行时，每个进程按“账户权益 × 这个比例”算仓位。1.0 = 独占账户；
    # 两个币各 0.5，就是把账户等分成两份，合起来敞口不超过 100%。
    equity_fraction: float = 1.0
    # 组合层停机标志：tools/portfolio_guard.py 触发时写，存在时不开新仓（见 bot/halt.py）
    halt_file: str = HALT_FILE
    # For an account protected by portfolio_guard, require a fresh successful check before entry.
    guard_state: str | None = None
    guard_max_age_seconds: int = 720
    reconcile_seconds: int = 120


@dataclass
class Config:
    exchange: str = "binance"
    market: str = "spot"
    symbol: str = "BTC/USDT"
    # testnet-multi 在一个进程里跑这些币（每个币按 live.equity_fraction 分权益）；单币入口不看它
    symbols: list[str] = field(default_factory=list)
    timeframe: str = "1h"
    initial_equity: float = 10000.0
    slippage: float = 0.0005
    maintenance_margin_rate: float = 0.004
    fees: FeeConfig = field(default_factory=FeeConfig)
    strategy: StrategyConfig = field(default_factory=StrategyConfig)
    risk: RiskConfig = field(default_factory=RiskConfig)
    live: LiveConfig = field(default_factory=LiveConfig)
    data_dir: str = "data"

    @property
    def is_perp(self) -> bool:
        return self.market == "perp"

    @property
    def fee_rate(self) -> float:
        return self.fees.perp if self.is_perp else self.fees.spot

    @property
    def market_symbol(self) -> str:
        """ccxt symbol: 'BTC/USDT' for spot, 'BTC/USDT:USDT' for a linear perpetual."""
        base_symbol = self.symbol.split(":")[0]
        if not self.is_perp:
            return base_symbol
        quote = base_symbol.split("/")[1]
        return f"{base_symbol}:{quote}"

    def validate(self) -> None:
        r = self.risk
        if self.market not in MARKETS:
            raise ValueError(f"market 必须是 {MARKETS} 之一，当前为 {self.market!r}")
        if "/" not in self.symbol:
            raise ValueError(f"symbol 格式应为 BASE/QUOTE，当前为 {self.symbol!r}")
        if self.initial_equity <= 0:
            raise ValueError("initial_equity 必须大于 0")
        if not 0 < r.risk_per_trade <= 0.1:
            raise ValueError("risk_per_trade 应在 (0, 0.1] 之间")
        if r.stop_atr_mult <= 0:
            raise ValueError("stop_atr_mult 必须大于 0（强制止损）")
        if not 0 < r.max_drawdown < 1 or not 0 < r.daily_loss_limit < 1:
            raise ValueError("max_drawdown / daily_loss_limit 应在 (0, 1) 之间")
        if not 0 < self.live.equity_fraction <= 1:
            raise ValueError("live.equity_fraction 应在 (0, 1] 之间")
        if self.live.guard_state is not None and (
            not isinstance(self.live.guard_state, str) or not self.live.guard_state.strip()
        ):
            raise ValueError("live.guard_state 必须指向组合风控状态文件")
        for name in ("guard_max_age_seconds", "reconcile_seconds", "poll_seconds"):
            value = getattr(self.live, name)
            if type(value) is not int or value <= 0:
                raise ValueError(f"live.{name} 必须为正整数")
        if self.symbols:
            self._validate_symbols()
        if self.is_perp:
            if not 1 <= r.leverage <= r.max_leverage:
                raise ValueError(f"leverage={r.leverage} 超出允许范围 [1, {r.max_leverage}]")
        else:
            if r.leverage != 1:
                raise ValueError("现货不支持杠杆，leverage 必须为 1")
            if not 0 < r.max_position_pct <= 1:
                raise ValueError("现货 max_position_pct 应在 (0, 1] 之间")

    def _validate_symbols(self) -> None:
        bad = [s for s in self.symbols if "/" not in s]
        if bad:
            raise ValueError(f"symbols 格式应为 BASE/QUOTE，有问题的: {bad}")
        bases = [s.split(":")[0] for s in self.symbols]
        if len(set(bases)) != len(bases):
            raise ValueError(f"symbols 有重复: {self.symbols}")
        quotes = {b.split("/")[1] for b in bases}
        if len(quotes) > 1:  # equity_fraction 是同一个保证金资产里的份额
            raise ValueError(f"symbols 的计价币要一致，当前有 {sorted(quotes)}")
        total = self.live.equity_fraction * len(self.symbols)
        if total > 1 + 1e-6:
            raise ValueError(f"{len(self.symbols)} 个币 × equity_fraction {self.live.equity_fraction:g} "
                             f"= {total:.0%}，超过账户权益；N 个币填 1/N 或更小")


def _build(cls, data: dict | None):
    data = data or {}
    known = {f.name: f for f in fields(cls)}
    unknown = set(data) - set(known)
    if unknown:
        raise ValueError(f"{cls.__name__} 中有未知配置项: {sorted(unknown)}")
    kwargs = {}
    for name, value in data.items():
        default = known[name].default_factory() if callable(known[name].default_factory) else None
        kwargs[name] = _build(type(default), value) if is_dataclass(default) else value
    return cls(**kwargs)


def load_config(path: str | os.PathLike | None = None, overrides: dict | None = None) -> Config:
    """Load YAML config (falls back to config.example.yaml), apply top-level overrides, validate."""
    load_dotenv()
    if path is None:
        path = "config.yaml" if Path("config.yaml").exists() else "config.example.yaml"
    with open(path, encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    for key, value in (overrides or {}).items():
        if value is None:
            continue
        if key == "strategy_name":
            data.setdefault("strategy", {})["name"] = value
            data["strategy"]["params"] = {}  # params of the old strategy don't apply
        elif key == "leverage":
            data.setdefault("risk", {})["leverage"] = value
        else:
            data[key] = value
    cfg = _build(Config, data)
    cfg.validate()
    return cfg


def api_credentials(exchange_id: str) -> dict:
    prefix = exchange_id.upper()
    creds = {
        "apiKey": os.getenv(f"{prefix}_API_KEY"),
        "secret": os.getenv(f"{prefix}_API_SECRET"),
        "password": os.getenv(f"{prefix}_API_PASSWORD"),
    }
    return {k: v for k, v in creds.items() if v}
