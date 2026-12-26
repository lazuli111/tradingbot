"""Three-symbol USD-M Demo executor. No live mode. Positions are reconciled before every decision."""

from __future__ import annotations

import math
import time
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR

from bot.halt import entry_block, write_halt
from bot.order_limits import MarketLimits
from experiments.ai_usdt import BAR, DAY, STEP

from .exchange import DemoError, LEVERAGE, PREFIX, clock, configured, matches_position, positive
from .guard import guard_state
from .signals import crypto, local_day, market_day, open_ms, prepare_session, quantity, stocks
from .store import GUARD, HALT, HOME, error_site, event, load, save

TERMINAL = {"FILLED", "CANCELED", "REJECTED", "EXPIRED", "EXPIRED_IN_MATCH"}
ENTRY_WINDOW_MS = 180_000
RECEIPT_FIELDS = {"symbol", "clientOrderId", "side", "status", "executedQty", "avgPrice"}


def new_book(capital, peak, anchor):
    return dict(
        version=1,
        plan="growth_half",
        anchor=anchor,
        initial=positive(capital),
        day=anchor // DAY,
        day_open=capital,
        peak=max(positive(peak), capital),
        halted=False,
        review={},
        owned={},
        pending={},
        last={},
        seen={},
        decisions={},
        equity=capital,
        free=capital,
        heartbeat=0,
        trades={},
        last_sync=anchor,
    )


def stop_price(rule, entry, qty, distance):
    tick = next(f for f in rule["filters"] if f["filterType"] == "PRICE_FILTER")
    step = Decimal(tick["tickSize"])
    v = Decimal(str(entry)) - Decimal(str(distance)) * (1 if qty > 0 else -1)
    price = (v / step).to_integral_value(rounding=ROUND_CEILING if qty > 0 else ROUND_FLOOR) * step
    if not Decimal(tick["minPrice"]) <= price <= Decimal(tick["maxPrice"]):
        raise ValueError("invalid protective trigger")
    return format(price, "f")


def matches(stop, trade):
    return (
        stop.get("clientAlgoId") == trade["cid"]
        and stop.get("algoStatus") == "NEW"
        and stop.get("orderType") == "STOP_MARKET"
        and stop.get("positionSide") == "BOTH"
        and stop.get("side") == ("SELL" if trade["qty"] > 0 else "BUY")
        and stop.get("workingType") == "MARK_PRICE"
        and str(stop.get("closePosition")).lower() == "true"
        and str(stop.get("priceProtect")).lower() == "false"
        and Decimal(str(stop.get("triggerPrice") or 0)) == Decimal(trade["stop"])
    )


def trim_qty(qty, mark, equity, limits):
    """Only cut drift above the normal per-stock cap. Never resize upwards."""
    step, amount = Decimal(str(limits.step)), Decimal(str(abs(qty)))
    excess = amount - Decimal(str(0.95 * equity / 3 / mark))
    cut = (excess // step) * step
    minimum = max(step, Decimal(str(limits.minimum)))
    if cut < minimum:
        return 0.0
    return -math.copysign(float(amount if amount - cut < minimum else cut), qty)


class Engine:
    def __init__(self, api, home=HOME, guard=GUARD, halt=HALT):
        self.api, self.home, self.guard, self.halt = api, home, guard, halt
        self.file = home / "book.json"
        self.book = load(self.file)
        b = self.book
        if (
            b["plan"] != "growth_half"
            or b["version"] != 1
            or b["anchor"] % STEP
            or not (set(b["owned"]) | set(b["pending"])) <= LEVERAGE.keys()
            or type(b["halted"]) is not bool
        ):
            raise ValueError("wrong Demo ledger")
        positive(b["initial"])
        positive(b["peak"])
        self.rules = {}
        self.positions = {}
        self.normal = self.algo = []
        self.issues = {}
        self.last_rules = 0
        self.prepare_after = 0
        b.setdefault("signal_faults", {})

    def save(self):
        save(self.file, self.book)

    def review(self, symbol, code):
        if self.book["review"].get(symbol) != code:
            event("review", symbol=symbol, reason=code)
        self.book["review"][symbol] = code
        self.save()

    def risk(self, ts):
        b = self.book
        eq, free = self.api.account()
        b.update(equity=eq, free=free)
        if ts // DAY > b["day"]:
            b.update(day=ts // DAY, day_open=eq)
        b["peak"] = max(b["peak"], eq)
        try:
            state = guard_state(self.guard)
            b["peak"] = max(state["peak"], b["peak"])
            b["halted"] |= state["halted"]
        except (OSError, KeyError, ValueError, TypeError):
            self.issues["guard"] = "missing or invalid guard"
        if eq <= 0.8 * b["peak"]:
            b["halted"] = True
        if b["halted"] and not self.halt.exists():
            write_halt("USDT Demo 20% portfolio drawdown lock", self.halt)
        if eq <= 0.97 * b["day_open"]:
            self.issues["day"] = "daily 3% entry stop"
        denied = entry_block(self.halt, self.guard, 720, "USDT")
        if denied:
            self.issues["guard"] = denied
        self.save()

    def refresh(self):
        self.positions = self.api.positions()
        self.normal, self.algo = self.api.orders()

    def owned_stops(self, s):
        return [r for r in self.algo if r["symbol"] == s and r.get("clientAlgoId", "").startswith(PREFIX)]

    def can_enter(self):
        b = self.book
        return not (
            b["halted"]
            or b["review"]
            or b["pending"]
            or self.issues
            or self.normal
            or set(self.positions) - b["owned"].keys()
            or any(s not in self.positions or not t.get("protected") for s, t in b["owned"].items())
            or any(
                r["symbol"] not in b["owned"] or r.get("clientAlgoId") != b["owned"][r["symbol"]]["cid"]
                for r in self.algo
            )
            or entry_block(self.halt, self.guard, 720, "USDT")
        )

    def submit(self, s, qty, reason, distance=None):
        b = self.book
        entering = reason == "entry"
        if entering:
            if (
                not self.can_enter()
                or s in self.positions
                or s in b["owned"]
                or not distance
                or distance <= 0
            ):
                raise RuntimeError("entry interlock")
        else:
            amount = float(self.positions[s]["positionAmt"])
            if (
                not matches_position(b["owned"].get(s), self.positions[s])
                or amount * qty >= 0
                or abs(qty) > abs(amount)
            ):
                raise RuntimeError("unsafe reduction")
        if s in b["pending"]:
            raise RuntimeError("order still pending")
        cid = f"{PREFIX}{s}-{clock()}" + ("" if entering else "-r")
        b["pending"][s] = dict(cid=cid, qty=qty, reason=reason, ts=clock())
        if entering:
            b["owned"][s] = dict(
                qty=qty,
                distance=distance,
                entry=None,
                opened=clock(),
                cid=cid + "-s",
                stop=None,
                protected=False,
            )
        self.save()  # write intent before sending. Never blindly resend after a timeout.
        try:
            order = self.api.market(s, qty, cid, reduce=not entering)
        except DemoError as exc:
            if 400 <= exc.status < 500 and exc.code not in (-1007, -1006):
                b["pending"].pop(s)
                if entering:
                    b["owned"].pop(s)
                elif exc.code == -2022:
                    # A protective close can beat our reduction. Never reverse a flat book.
                    self.refresh()
                    if s not in self.positions:
                        self.flat(s)
                        self.save()
                        return
                self.review(s, f"{reason} rejected {exc.code}")
            raise
        if not isinstance(order, dict) or not RECEIPT_FIELDS <= order.keys():
            # An acknowledgement can arrive without a fill. Query the original ID before
            # waiting for another cycle. Never infer a fill or submit another market order.
            event("order-lookup", symbol=s, reason="incomplete receipt")
            self.resolve()
        else:
            self.confirm(s, order)
            self.refresh()
        if entering and s in b["owned"] and s not in self.positions:
            for delay in (0.2, 0.5, 0.8):
                time.sleep(delay)
                self.refresh()
                if s in self.positions:
                    break

    def confirm(self, s, order):
        b = self.book
        intent = b["pending"][s]
        if (
            order["symbol"] != s
            or order["clientOrderId"] != intent["cid"]
            or order["side"] != ("BUY" if intent["qty"] > 0 else "SELL")
        ):
            raise ValueError("unmatched Demo response")
        if order["status"] not in TERMINAL:
            return
        executed = float(order["executedQty"])
        if not 0 <= executed <= abs(intent["qty"]) + 1e-10:
            raise ValueError("invalid Demo filled quantity")
        if intent["reason"] == "entry":
            if executed:
                b["last"][s] = 1 if intent["qty"] > 0 else -1
                owned = b["owned"][s]
                owned["qty"] = math.copysign(executed, intent["qty"])
                owned["entry"] = positive(order["avgPrice"])
            else:
                b["owned"].pop(s, None)
        b["pending"].pop(s)
        b["last_sync"] = 0
        event(
            "order",
            symbol=s,
            action=intent["reason"],
            status=order["status"],
            executed=executed,
            average=order.get("avgPrice"),
        )
        self.save()

    def resolve(self):
        for s, req in list(self.book["pending"].items()):
            try:
                response = self.api.get("v1/order", symbol=s, origClientOrderId=req["cid"])
                if not isinstance(response, dict) or not RECEIPT_FIELDS <= response.keys():
                    self.issues[s] = "incomplete order query"
                    if clock() - req["ts"] > 60_000:
                        self.review(s, "incomplete order query")
                    continue
                self.confirm(s, response)
            except DemoError as e:
                if e.code != -2013:
                    raise
                # Absence on one query is not proof of rejection.
                if clock() - req["ts"] > 60_000:
                    self.review(s, "unknown market order")
        self.refresh()

    def flat(self, s):
        if s in self.positions or s in self.book["pending"]:
            return
        t = self.book["owned"].get(s)
        if t and t["stop"] is None and clock() - t["opened"] < 60_000:
            self.issues[s] = "entry awaiting position confirmation"
            return
        for old in self.owned_stops(s):
            if t and old["clientAlgoId"] == t["cid"]:
                self.api.cancel_stop(s, old["clientAlgoId"])
        if self.owned_stops(s):
            self.refresh()
        if s in self.positions or self.owned_stops(s):
            raise RuntimeError("unconfirmed exit or orphan stop")
        if self.book["owned"].pop(s, None) is not None:
            self.book["last_sync"] = 0
            self.save()

    def protection(self, s):
        b = self.book
        p = self.positions[s]
        t = b["owned"][s]
        qty, price = float(p["positionAmt"]), positive(p["entryPrice"])
        if not matches_position(t, p):
            t["protected"] = False
            self.issues[s] = "unrecognized exposure change"
            self.review(s, "unrecognized exposure change")
            return
        t.update(qty=qty, entry=price, protected=False)
        if t["stop"] is None:
            t["stop"] = stop_price(self.rules[s], price, qty, t["distance"])
        self.save()
        if b["halted"] or (float(p["markPrice"]) - float(t["stop"])) * qty <= 0:
            if s not in b["pending"]:
                self.submit(s, -qty, "guard" if b["halted"] else "stop")
                self.flat(s)
            return
        stops = self.owned_stops(s)
        if len(stops) == 1 and matches(stops[0], t):
            t["protected"] = True
            return
        if not stops:
            try:
                self.api.protect(s, qty, t["stop"], t["cid"])
            except Exception as exc:
                event("protect-check", symbol=s, error=type(exc).__name__, code=getattr(exc, "code", None))
            for delay in (0.15, 0.4, 0.8):
                time.sleep(delay)
                self.refresh()
                if s not in self.positions:
                    self.flat(s)
                    return
                stops = self.owned_stops(s)
                if len(stops) == 1 and matches(stops[0], t):
                    t["protected"] = True
                    self.save()
                    event("protected", symbol=s, trigger=t["stop"])
                    return
        self.review(s, "native stop not confirmed")
        if s not in b["pending"]:
            self.submit(s, -qty, "unprotected")
            self.flat(s)

    def reconcile(self):
        b = self.book
        self.resolve()
        for s in LEVERAGE:
            try:
                if s not in self.positions:
                    self.flat(s)
                elif s not in b["owned"]:
                    self.issues[s] = "unmanaged position"
                else:
                    self.protection(s)
            except Exception as err:
                self.issues[s] = type(err).__name__
                event(
                    "reconcile-error", symbol=s, error=type(err).__name__, code=getattr(err, "code", None)
                )
        if set(self.positions) - LEVERAGE.keys() or self.normal:
            self.issues["external"] = "unexpected USDT orders or positions"
        if any(
            r["symbol"] not in b["owned"] or r.get("clientAlgoId") != b["owned"][r["symbol"]]["cid"]
            for r in self.algo
        ):
            self.issues["algo"] = "unmanaged protection"
        self.save()

    def decide(self, s, d):
        b = self.book
        side, ts = d["side"], d["ts"]
        if s not in LEVERAGE or side not in (-1, 0, 1) or ts < b["anchor"]:
            raise ValueError("invalid decision")
        if b["seen"].get(s, 0) >= ts or clock() < ts:
            return
        if s in b["pending"] or s in self.issues:
            return
        limits = MarketLimits.from_binance(self.rules[s])
        b["seen"][s], b["decisions"][s] = ts, dict(d)
        self.save()
        event("signal", symbol=s, ts=ts, side=side, scale=d["scale"])
        if s in self.positions:
            if s not in b["owned"]:
                self.review(s, "unmanaged position")
                return
            p = self.positions[s]
            qty = float(p["positionAmt"])
            if qty * side > 0:
                if s == "NVDAUSDT":
                    cut = trim_qty(qty, positive(p["markPrice"]), b["equity"], limits)
                    if cut:
                        self.submit(s, cut, "trim")
                return
            self.submit(s, -qty, "signal")
            if s in self.positions or s in b["pending"]:
                return
            self.flat(s)
        if not side or side == b["last"].get(s):
            if not side:
                b["last"][s] = 0
                self.save()
            return
        b["last"][s] = 0
        self.risk(clock())
        if not self.can_enter() or clock() >= ts + ENTRY_WINDOW_MS:
            event("skipped", symbol=s, reason="interlock or expired signal")
            return
        mark = self.api.quote(s)
        # A manual trade can arrive while candles or instrument rules are downloading.
        self.refresh()
        if not self.can_enter() or s in self.positions:
            return
        gross = sum(
            abs(float(p["positionAmt"])) * positive(p["markPrice"]) for p in self.positions.values()
        )
        amount, distance = quantity(s[:-4], d, limits, b["equity"], b["free"], mark, gross)
        if not amount:
            event("skipped", symbol=s, reason="below minimum or reserve")
            return
        stop_price(self.rules[s], mark, amount, distance)
        if clock() >= ts + ENTRY_WINDOW_MS:
            return
        self.submit(s, amount, "entry", distance)
        if s in self.positions:
            self.protection(s)
        self.save()

    def fills(self, ts):
        b = self.book
        if b["last_sync"] and ts - b["last_sync"] < 300_000:
            return
        # Query bounded intervals. Also captures exchange stop fills, funding is in equity.
        since = max(b["anchor"], (b["last_sync"] or b.get("previous_sync", b["anchor"])) - 60_000)
        while since < ts:
            end = min(ts, since + 6 * DAY)
            for s in LEVERAGE:
                rows = self.api.get("v1/userTrades", symbol=s, startTime=since, endTime=end - 1, limit=1000)
                if len(rows) >= 1000:
                    raise ValueError("incomplete trade history")
                for r in rows:
                    if r["symbol"] != s:
                        raise ValueError("wrong fill symbol")
                    key = s + "-" + str(r["id"])
                    if key not in b["trades"]:
                        b["trades"][key] = dict(
                            symbol=s[:-4],
                            ts=int(r["time"]),
                            side=r["side"].lower(),
                            qty=float(r["qty"]),
                            price=float(r["price"]),
                            fee=float(r["commission"]),
                            pnl=float(r["realizedPnl"]),
                            reason="Demo",
                        )
            since = end
        b["previous_sync"] = b["last_sync"] = ts

    def read_signal(self, s, now):
        """Only isolate public data errors here. Order and risk failures still propagate."""
        b = self.book
        faults = b["signal_faults"]
        prev = faults.get(s, {})
        ts = 0
        try:
            if s == "NVDAUSDT":
                day = local_day(now)
                if not market_day(day):
                    return None
                ts = open_ms(day) + STEP
            else:
                ts = now // BAR * BAR
            if ts < b["anchor"] or ts <= b["seen"].get(s, 0) or now < ts + 2000:
                return None
            if prev.get("ts") == ts and now < prev["retry_at"]:
                return None
            cache = self.home / "market"
            decision = (
                stocks(cache, b["anchor"], ts, ("NVDA",))["NVDA"]
                if s == "NVDAUSDT"
                else crypto(cache, b["anchor"], s[:-4], ts)
            )
            if decision["ts"] != ts:
                raise ValueError("unexpected signal time")
        except Exception as exc:
            count = prev["attempts"] + 1 if prev.get("ts") == ts else 1
            failed_at = clock()
            delay = 15_000 if failed_at < ts + ENTRY_WINDOW_MS else 300_000
            faults[s] = dict(ts=ts, attempts=count, retry_at=failed_at + delay, **error_site(exc))
            if count == 1 or count % 12 == 0:
                event("signal-unavailable", symbol=s, **faults[s])
            return None
        if faults.pop(s, None):
            event("signal-recovered", symbol=s, ts=ts, attempts=prev["attempts"])
        return decision

    def step(self):
        self.issues = {}
        now = clock()
        b = self.book
        self.risk(now)
        if not self.rules:
            self.rules = self.api.rules()
        self.reconcile()
        if now - self.last_rules > 300_000:
            self.api.now()
            self.rules = self.api.rules()
            if not configured(self.api.settings()):
                self.issues["settings"] = "verify leverage and margin mode"
            else:
                self.last_rules = now
        if now >= b["anchor"] and not b["halted"]:
            for s in LEVERAGE:
                decision = self.read_signal(s, now)
                if decision is None:
                    continue
                if now - decision["ts"] < ENTRY_WINDOW_MS:
                    if not configured(self.api.settings()):
                        self.issues["settings"] = "verify leverage and margin mode"
                    self.rules = self.api.rules()
                self.decide(s, decision)
            if now >= self.prepare_after:
                self.prepare_after = now + 60_000
                prepare_session(self.home / "market", b["anchor"], now, ("NVDA",))
        try:
            self.fills(clock())
        except Exception as exc:
            self.issues["trades"] = type(exc).__name__
        b["heartbeat"] = clock()
        self.save()
        return self.snapshot()

    def snapshot(self):
        b = self.book
        positions = {}
        for s, p in self.positions.items():
            if s not in LEVERAGE:
                continue
            own = b["owned"].get(s, {})
            positions[s] = dict(
                qty=float(p["positionAmt"]),
                entry=float(p["entryPrice"]),
                mark=float(p["markPrice"]),
                stop=own.get("stop"),
                protected=own.get("protected", False),
                opened=own.get("opened"),
            )
        return {
            **{
                k: b[k]
                for k in (
                    "plan",
                    "initial",
                    "anchor",
                    "day_open",
                    "peak",
                    "equity",
                    "free",
                    "halted",
                    "heartbeat",
                    "decisions",
                    "signal_faults",
                    "last",
                    "review",
                )
            },
            "positions": positions,
            "pending": list(b["pending"]),
            "issues": self.issues,
            "fills": sorted(b["trades"].values(), key=lambda x: x["ts"])[-500:][::-1],
        }
