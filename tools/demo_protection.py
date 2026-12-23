"""Read-only Binance USD-M Demo stop audit. Prints draft parameters, never submits them.

Run from the bot directory. Only GETs the fixed demo-fapi host. Offline ledger reads
do not initialize, update or repair the bot's SQLite files.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import http.client
import json
import math
import sqlite3
import sys
import time
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from pathlib import Path
from urllib.parse import urlencode

from dotenv import dotenv_values

DEMO = "demo-fapi.binance.com"
LEDGERS = {"USDT": "portfolio.db", "USDC": "usdc_basket.db"}
SIGNED = {"/fapi/v3/positionRisk", "/fapi/v1/openAlgoOrders", "/fapi/v1/positionSide/dual"}
PUBLIC = {"/fapi/v1/exchangeInfo", "/fapi/v1/time"}


def get(path: str, env: dict, offset: int = 0):
    if path not in SIGNED | PUBLIC:
        raise ValueError("Unsupported audit endpoint")
    headers = {}
    if path in SIGNED:
        query = urlencode({"timestamp": int(time.time() * 1000) + offset, "recvWindow": 5000})
        signature = hmac.new(env["BINANCE_API_SECRET"].encode(), query.encode(), hashlib.sha256).hexdigest()
        path += "?" + query + "&signature=" + signature
        headers["X-MBX-APIKEY"] = env["BINANCE_API_KEY"]
    conn = http.client.HTTPSConnection(DEMO, timeout=15)
    try:
        conn.request("GET", path, headers=headers)
        response = conn.getresponse()
        if response.status != 200:
            raise RuntimeError(f"Demo audit GET failed (HTTP {response.status})")
        return json.load(response)
    finally:
        conn.close()


def ledger(path: Path, asset: str):
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
    positions = {}
    try:
        for run, data in db.execute("SELECT run, data FROM state"):
            if not run.startswith("testnet:binance:perp:") or not run.endswith(f":{asset}:4h:ma_cross"):
                continue
            symbol = run.split(":")[3].replace("/", "")
            if not symbol.endswith(asset) or symbol in positions:
                raise ValueError("Ambiguous ledger symbol")
            broker = json.loads(data)["trader"]["broker"]
            if broker.get("unresolved"):
                raise ValueError(f"{symbol} 未决订单，需先对账")
            positions[symbol] = broker["position"]
    finally:
        db.close()
    if not positions:
        raise ValueError(f"未找到 {asset} Demo 账本")
    return positions


def draft(position, local, rule):
    """One-way long stops round up and short stops round down, towards the mark."""
    qty = Decimal(position["positionAmt"])
    mark = Decimal(position["markPrice"])
    if not local or qty == 0 or position.get("positionSide") != "BOTH":
        raise ValueError("仓位缺失或双向持仓")
    if not math.isclose(float(qty), local["qty"] * local["side"], abs_tol=1e-10):
        raise ValueError("方向或持仓数量不符")
    if not math.isclose(float(position["entryPrice"]), local["entry"], rel_tol=1e-6):
        raise ValueError("入场价不符")
    if not local.get("stop") or not math.isfinite(local["stop"]) or local["stop"] <= 0:
        raise ValueError("本地止损价无效")
    if rule["status"] != "TRADING" or rule["contractType"] != "PERPETUAL":
        raise ValueError("合约不可交易")
    price_filter = next(r for r in rule["filters"] if r["filterType"] == "PRICE_FILTER")
    tick = Decimal(price_filter["tickSize"])
    raw = Decimal(str(local["stop"]))
    trigger = (raw / tick).to_integral_value(rounding=ROUND_CEILING if qty > 0 else ROUND_FLOOR) * tick
    if not Decimal(price_filter["minPrice"]) <= trigger <= Decimal(price_filter["maxPrice"]):
        raise ValueError("触发价超出交易所范围")
    if (mark - trigger) * qty <= 0:
        raise ValueError("标记价已触及止损，需立即核对")
    return {"symbol": position["symbol"], "algoType": "CONDITIONAL", "type": "STOP_MARKET",
            "workingType": "MARK_PRICE", "closePosition": "true", "side": "SELL" if qty > 0 else "BUY",
            "triggerPrice": format(trigger, "f")}


def audit(local, remote, rules, orders):
    active = {}
    for p in remote:
        if not float(p["positionAmt"]):
            continue
        symbol = p["symbol"]
        if symbol in active:
            raise ValueError(f"{symbol} 双向持仓，不能生成单向草案")
        active[symbol] = p
    rows = []
    for symbol in sorted(set(local) | set(active) | {o["symbol"] for o in orders}):
        existing = [o for o in orders if o["symbol"] == symbol]
        if symbol not in active and not local.get(symbol) and not existing:
            continue
        row = {"symbol": symbol, "algo_count": len(existing)}
        rows.append(row)
        if symbol not in active or not local.get(symbol):
            row["status"] = "position_mismatch_or_orphan"
            continue
        try:
            payload = draft(active[symbol], local[symbol], rules[symbol])
        except (KeyError, ValueError, StopIteration, ArithmeticError) as e:
            row.update(status="invalid", reason=str(e))
            continue
        row["draft"] = payload
        if not existing:
            row["status"] = "missing"
            continue
        # Only an exact, active close-all stop is a match. Extra algos need review.
        order = existing[0]
        ok = (len(existing) == 1 and order.get("algoStatus") == "NEW" and order.get("orderType") == "STOP_MARKET"
              and order.get("side") == payload["side"] and order.get("workingType") == "MARK_PRICE"
              and order.get("positionSide") == "BOTH" and str(order.get("closePosition")).lower() == "true"
              and str(order.get("priceProtect")).lower() == "false"
              and Decimal(str(order.get("triggerPrice") or 0)) == Decimal(payload["triggerPrice"]))
        row["status"] = "matches" if ok else "review"
    return rows


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--asset", choices=LEDGERS, required=True)
    args = ap.parse_args(argv)
    asset = args.asset
    env = dotenv_values(".env", interpolate=False)
    offset = get("/fapi/v1/time", env)["serverTime"] - int(time.time() * 1000)
    if get("/fapi/v1/positionSide/dual", env, offset)["dualSidePosition"] is not False:
        raise ValueError("需要单向持仓")
    rules = {x["symbol"]: x for x in get("/fapi/v1/exchangeInfo", env)["symbols"]}
    remote = [x for x in get("/fapi/v3/positionRisk", env, offset) if x["marginAsset"] == asset]
    orders = [x for x in get("/fapi/v1/openAlgoOrders", env, offset)
              if rules[x["symbol"]]["marginAsset"] == asset]
    rows = audit(ledger(Path("data") / LEDGERS[asset], asset), remote, rules, orders)
    print(json.dumps({"demo_read_only": True, "asset": asset, "positions": rows}, ensure_ascii=False, indent=2))
    return 2 if any(row["status"] != "matches" for row in rows) else 0


if __name__ == "__main__":
    sys.exit(main())
