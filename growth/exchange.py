"""Narrow USD-M Demo transport. No selectable host, proxy, redirect or credential logging."""

from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import math
import time
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlencode

from dotenv import dotenv_values

from bot.order_limits import MarketLimits

HOST = "demo-fapi.binance.com"
LEVERAGE = {"BTCUSDT": 2, "SOLUSDT": 2, "NVDAUSDT": 1}
PREFIX = "gh2-"
PUBLIC = {"v1/time", "v1/exchangeInfo", "v1/premiumIndex", "v1/ticker/bookTicker"}
READ = {
    "v3/account",
    "v3/positionRisk",
    "v1/positionSide/dual",
    "v1/multiAssetsMargin",
    "v1/symbolConfig",
    "v1/openOrders",
    "v1/openAlgoOrders",
    "v1/order",
    "v1/userTrades",
}


def clock():
    return time.time_ns() // 1_000_000


def dec(value):
    return format(Decimal(str(value)), "f")


class DemoError(RuntimeError):
    def __init__(self, route, status, code):
        self.code = code
        self.status = status
        super().__init__(f"Demo {route} HTTP {status} code {code}")


def positive(v):
    x = float(v)
    if not math.isfinite(x) or x <= 0:
        raise ValueError("expected finite positive number")
    return x


def allowed(method, route, args):
    s = args.get("symbol")
    if s is not None and s not in LEVERAGE:
        return False
    if method == "GET":
        return route in READ | PUBLIC
    if s not in LEVERAGE or not str(args.get("clientAlgoId", PREFIX)).startswith(PREFIX):
        return False
    if method == "DELETE":
        return (
            route == "v1/algoOrder"
            and set(args) == {"symbol", "clientAlgoId"}
            and str(args["clientAlgoId"]).startswith(f"{PREFIX}{s}-")
        )
    if method != "POST":
        return False
    if route == "v1/leverage":
        return args == {"symbol": s, "leverage": LEVERAGE[s]}
    if route == "v1/marginType":
        return args == {"symbol": s, "marginType": "ISOLATED"}
    if args.get("side") not in {"BUY", "SELL"}:
        return False
    if route in ("v1/order", "v1/order/test"):
        keys = {"symbol", "type", "side", "quantity", "newClientOrderId", "newOrderRespType"}
        return (
            set(args) in (keys, keys | {"reduceOnly"})
            and args["type"] == "MARKET"
            and args["newOrderRespType"] == "RESULT"
            and args.get("reduceOnly", "true") == "true"
            and args["newClientOrderId"].startswith(PREFIX)
            and positive(args["quantity"]) > 0
        )
    if route == "v1/algoOrder":
        return (
            set(args)
            == {
                "symbol",
                "type",
                "side",
                "algoType",
                "triggerPrice",
                "clientAlgoId",
                "workingType",
                "closePosition",
            }
            and args["type"] == "STOP_MARKET"
            and args["algoType"] == "CONDITIONAL"
            and args["workingType"] == "MARK_PRICE"
            and args["closePosition"] == "true"
            and positive(args["triggerPrice"]) > 0
        )
    return False


class Demo:
    def __init__(self, env: Path, *, access="read"):
        self.access = access
        values = dotenv_values(env, interpolate=False)
        self.key = values["BINANCE_API_KEY"]
        self.secret = values["BINANCE_API_SECRET"].encode()
        if not self.key or not self.secret:
            raise ValueError("Demo credentials unavailable")

    def call(self, method, route, **args):
        if not allowed(method, route, args):
            raise ValueError("outside USDT Demo scope")
        if method != "GET":
            role = {"v1/order/test": "test", "v1/marginType": "setup", "v1/leverage": "setup"}.get(
                route, "trade"
            )
            if self.access != role and not (
                self.access == "guard" and route == "v1/order" and args.get("reduceOnly") == "true"
            ):
                raise PermissionError(f"disabled endpoint for {self.access}")
        headers = {}
        path = "/fapi/" + route
        if method == "DELETE":
            # The symbol above restricts our scope locally. Cancel Algo Order takes an ID only.
            args = {"clientAlgoId": args["clientAlgoId"]}
        if route in PUBLIC:
            query = urlencode(args)
        else:
            query = urlencode({**args, "timestamp": clock(), "recvWindow": 5000})
            sig = hmac.new(self.secret, query.encode(), hashlib.sha256).hexdigest()
            query += "&signature=" + sig
            headers["X-MBX-APIKEY"] = self.key
        body = None
        if method == "POST":
            body = query
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        elif query:
            path += "?" + query
        conn = http.client.HTTPSConnection(HOST, timeout=6)
        try:
            conn.request(method, path, body=body, headers=headers)
            response = conn.getresponse()
            try:
                result = json.load(response)
            except (json.JSONDecodeError, UnicodeError):
                raise DemoError(route, response.status, None) from None
            if response.status != 200 or (isinstance(result, dict) and int(result.get("code", 200)) < 0):
                code = result.get("code") if isinstance(result, dict) else None
                raise DemoError(route, response.status, code)
            return result
        finally:
            conn.close()

    def get(self, route, **args):
        return self.call("GET", route, **args)

    def now(self):
        ts = int(self.get("v1/time")["serverTime"])
        if abs(clock() - ts) > 2500:
            raise RuntimeError("Demo clock drift")
        return ts

    def settings(self):
        if self.get("v1/positionSide/dual")["dualSidePosition"] is not False:
            raise ValueError("one-way position mode required")
        if self.get("v1/multiAssetsMargin")["multiAssetsMargin"] is not False:
            raise ValueError("single-asset margin required")
        config = {r["symbol"]: r for r in self.get("v1/symbolConfig") if r["symbol"] in LEVERAGE}
        if set(config) != LEVERAGE.keys():
            raise ValueError("missing symbol settings")
        return config

    def rules(self):
        data = {r["symbol"]: r for r in self.get("v1/exchangeInfo")["symbols"] if r["symbol"] in LEVERAGE}
        for s in LEVERAGE:
            r = data[s]
            kind = "TRADIFI_PERPETUAL" if s == "NVDAUSDT" else "PERPETUAL"
            if (
                r["status"] != "TRADING"
                or r["contractType"] != kind
                or r["marginAsset"] != "USDT"
                or not {"MARKET", "STOP_MARKET"} <= set(r["orderTypes"])
            ):
                raise ValueError(f"{s} ineligible")
            MarketLimits.from_binance(r)
        return data

    def account(self):
        data = self.get("v3/account")
        (row,) = [r for r in data["assets"] if r["asset"] == "USDT"]
        equity, free = float(row["marginBalance"]), float(row["availableBalance"])
        if not math.isfinite(equity) or not math.isfinite(free):
            raise ValueError("invalid USDT margin balance")
        return equity, free

    def positions(self):
        out = {}
        for p in self.get("v3/positionRisk"):
            if p["marginAsset"] != "USDT" or not float(p["positionAmt"]):
                continue
            s = p["symbol"]
            if p["positionSide"] != "BOTH" or s in out:
                raise ValueError("invalid position mode")
            positive(abs(float(p["positionAmt"])))
            positive(p["entryPrice"])
            positive(p["markPrice"])
            out[s] = p
        return out

    def orders(self):
        normal = [r for r in self.get("v1/openOrders") if r["symbol"].endswith("USDT")]
        algo = [r for r in self.get("v1/openAlgoOrders") if r["symbol"].endswith("USDT")]
        return normal, algo

    def quote(self, symbol):
        mark = self.get("v1/premiumIndex", symbol=symbol)
        top = self.get("v1/ticker/bookTicker", symbol=symbol)
        if any(r["symbol"] != symbol or abs(clock() - int(r["time"])) > 30_000 for r in (mark, top)):
            raise ValueError("stale Demo quote")
        m, bid, ask = positive(mark["markPrice"]), positive(top["bidPrice"]), positive(top["askPrice"])
        if bid > ask or ask / bid > 1.005 or max(m / bid, ask / m) > 1.015:
            raise ValueError("abnormal Demo spread or mark")
        return m

    def market(self, symbol, qty, cid, *, reduce=False, test=False):
        if qty == 0:
            raise ValueError("zero market quantity")
        args = dict(
            symbol=symbol,
            side="BUY" if qty > 0 else "SELL",
            type="MARKET",
            quantity=dec(abs(qty)),
            newClientOrderId=cid,
            newOrderRespType="RESULT",
        )
        if reduce:
            args["reduceOnly"] = "true"
        return self.call("POST", "v1/order/test" if test else "v1/order", **args)

    def protect(self, symbol, signed_qty, trigger, cid):
        return self.call(
            "POST",
            "v1/algoOrder",
            symbol=symbol,
            algoType="CONDITIONAL",
            type="STOP_MARKET",
            side="SELL" if signed_qty > 0 else "BUY",
            workingType="MARK_PRICE",
            closePosition="true",
            triggerPrice=dec(trigger),
            clientAlgoId=cid,
        )

    def cancel_stop(self, symbol, cid):
        return self.call("DELETE", "v1/algoOrder", symbol=symbol, clientAlgoId=cid)


def configured(config):
    return all(
        config[s]["marginType"] == "ISOLATED"
        and int(config[s]["leverage"]) == lev
        and str(config[s]["isAutoAddMargin"]).lower() == "false"
        for s, lev in LEVERAGE.items()
    )


def matches_position(owned, position):
    """Only the expected side, entry and remaining quantity can belong to this strategy."""
    if not owned:
        return False
    qty = float(position["positionAmt"])
    return (
        qty * owned["qty"] > 0
        and abs(qty) <= abs(owned["qty"]) + 1e-10
        and (
            owned["entry"] is None
            or math.isclose(owned["entry"], positive(position["entryPrice"]), rel_tol=1e-5)
        )
    )


def require_empty(api):
    if api.positions() or any(api.orders()):
        raise RuntimeError("USDT must be flat with no open orders")
