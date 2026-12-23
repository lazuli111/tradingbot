"""Read public Binance USD-M data and check sizing. No credentials or order endpoints."""
from __future__ import annotations

import argparse
import json
import math
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

import pandas as pd
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bot.config import Config, _build  # noqa: E402
from bot.indicators import atr  # noqa: E402
from bot.order_limits import MarketLimits  # noqa: E402
from bot.risk import RiskManager  # noqa: E402


def public(path, **params):
    if path not in {"exchangeInfo", "premiumIndex", "klines", "fundingRate", "time"}:
        raise ValueError("只允许公开市场数据")
    url = "https://fapi.binance.com/fapi/v1/" + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    with urllib.request.urlopen(url, timeout=20) as result:
        return json.load(result)


def assess(cfg: Config, capital: float, info: dict, mark: float, bars: list, asof: int) -> dict:
    if not math.isfinite(capital) or capital <= 0:
        raise ValueError("资金必须为正数")
    equity = info["contractType"] == "TRADIFI_PERPETUAL" and info.get("underlyingType") == "EQUITY"
    if info["status"] != "TRADING" or (info["contractType"] != "PERPETUAL" and not equity):
        raise ValueError(f"{info['symbol']} 合约状态异常")
    if equity and info.get("marginAsset") != "USDT":
        raise ValueError("仅支持 USDT 保证金股票永续的公开容量估算")
    rules = MarketLimits.from_binance(info)
    closed = [r for r in bars if r[6] < asof]
    if len(closed) < max(cfg.risk.atr_period * 3, 50) or asof - closed[-1][6] > 14_400_000:
        raise ValueError("缺少近期已收盘的 4h K 线")
    if any(b[0] - a[0] != 14_400_000 for a, b in zip(closed, closed[1:])):
        raise ValueError("K 线不连续")
    frame = pd.DataFrame([r[2:5] for r in closed], columns=["high", "low", "close"], dtype=float)
    volatility = float(atr(frame, cfg.risk.atr_period).iloc[-1])
    allocation = capital * cfg.live.equity_fraction
    plan = RiskManager(cfg.risk, True, allocation).plan(1, allocation, mark, volatility)
    if plan is None:
        raise ValueError("无法计算风险预算")
    units = rules.entry(plan.qty, mark)
    minimum = rules.smallest(mark)
    return dict(symbol=info["symbol"], contract_type=info["contractType"], mark=mark,
                bar_end=closed[-1][6], budget=allocation * cfg.risk.risk_per_trade,
                stop_distance=plan.stop_distance, planned_qty=plan.qty, step=rules.step,
                min_cost=rules.min_notional, smallest_qty=minimum, smallest_cost=minimum * mark,
                smallest_stop_risk=minimum * plan.stop_distance, rounded_qty=units,
                notional=units * mark, fits=units > 0)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config", type=Path, default=Path("config.portfolio.example.yaml"))
    ap.add_argument("--symbols", help="BTC/USDT,SOL/USDT")
    ap.add_argument("--capital", type=float, required=True, help="Hypothetical total balance in the settlement asset")
    args = ap.parse_args()
    # Do not load .env or exchange clients, including on a host with real credentials.
    cfg = _build(Config, yaml.safe_load(args.config.read_text(encoding="utf-8")))
    if args.symbols:
        cfg.symbols = [s.strip() for s in args.symbols.split(",")]
    cfg.validate()
    if cfg.exchange != "binance" or not cfg.is_perp or cfg.timeframe != "4h":
        ap.error("仅支持 Binance 4h U 本位永续")
    if not cfg.symbols and cfg.live.equity_fraction < 1:
        ap.error("组合配置需要 --symbols 或 YAML symbols")
    symbols = [s.split(":")[0].replace("/", "") for s in cfg.symbols or [cfg.symbol]]
    info = {s["symbol"]: s for s in public("exchangeInfo")["symbols"]}
    rows = []
    for s in symbols:
        candles = public("klines", symbol=s, interval="4h", limit=302)
        ticker = public("premiumIndex", symbol=s)
        if not 0 <= time.time() * 1000 - ticker["time"] <= 60_000:
            raise ValueError("标记价时间戳异常，请检查时钟或数据源")
        rows.append(assess(cfg, args.capital, info[s], float(ticker["markPrice"]), candles, ticker["time"]))
    print(json.dumps({"scope": "sizing_only", "capital": args.capital, "rows": rows}, indent=2, allow_nan=False))
    return 0 if all(row["fits"] for row in rows) else 2


if __name__ == "__main__":
    sys.exit(main())
