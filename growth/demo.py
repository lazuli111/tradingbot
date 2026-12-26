"""Set up and supervise the USDT-only Demo strategy. Nothing runs on import."""

from __future__ import annotations

import argparse
import json
import sqlite3
import time

from bot.halt import entry_block
from bot.order_limits import MarketLimits
from experiments.ai_usdt import STEP
from .engine import Engine, new_book
from .exchange import Demo, LEVERAGE, PREFIX, clock, configured, require_empty
from .guard import guard_state
from .store import DATA, GUARD, HALT, HOME, REF, ROOT, error_site, event, exclusive, load, save

ENV = ROOT / ".env"


def legacy_flat():
    with sqlite3.connect((DATA / "portfolio.db").as_uri() + "?mode=ro", uri=True) as db:
        states = [
            (name, json.loads(data)["trader"]["broker"])
            for name, data in db.execute("SELECT run, data FROM state")
        ]
    if (
        len(states) != 2
        or {name.split(":")[3] for name, _ in states} != {"BTC/USDT", "SOL/USDT"}
        or any(x.get("position") or x.get("unresolved") for _, x in states)
    ):
        raise RuntimeError("legacy USDT ledger is not flat")


def preflight(configure=False):
    api = Demo(ENV, access="test")
    api.now()
    require_empty(api)
    legacy_flat()
    if HALT.exists() or guard_state()["halted"]:
        raise RuntimeError("existing manual or portfolio halt")
    before = api.settings()
    rules = api.rules()
    for s in LEVERAGE:
        mark = api.quote(s)
        size = MarketLimits.from_binance(rules[s]).smallest(mark * 0.98)
        result = api.market(s, size, PREFIX + "test-" + str(clock()), test=True)
        if result.get("orderId", 0) or result.get("executedQty") not in (None, "", "0"):
            raise ValueError("unexpected test response")
        event("preflight", symbol=s, status="order/test ok", mark=mark)
    require_empty(api)
    if configure:
        setter = Demo(ENV, access="setup")
        for s, lev in LEVERAGE.items():
            if str(before[s]["isAutoAddMargin"]).lower() != "false":
                raise RuntimeError("automatic margin is enabled")
            if before[s]["marginType"] != "ISOLATED":
                require_empty(setter)
                setter.call("POST", "v1/marginType", symbol=s, marginType="ISOLATED")
            if int(before[s]["leverage"]) != lev:
                require_empty(setter)
                setter.call("POST", "v1/leverage", symbol=s, leverage=lev)
        if not configured(api.settings()):
            raise RuntimeError("margin verification failed")
        require_empty(api)
    event("preflight-finished", configured=configured(api.settings()), equity=api.account()[0])


def initialize():
    api = Demo(ENV)
    require_empty(api)
    legacy_flat()
    if not configured(api.settings()):
        raise RuntimeError("unexpected symbol settings")
    capital = api.account()[0]
    old = guard_state()
    if old["halted"] or HALT.exists() or capital <= 0.80 * old["peak"]:
        raise ValueError("cannot initialize while halted")
    anchor = (api.now() // STEP + 1) * STEP
    book = new_book(capital, old["peak"], anchor)
    plan = dict(
        anchor=anchor,
        capital=capital,
        plan=book["plan"],
        mode="virtual_only",
        assets=["BTC", "SOL", "NVDA", "SNDK"],
    )
    for base in (HOME, REF):
        (base / "market").mkdir(parents=True, exist_ok=True, mode=0o700)
    for f in (HOME / "book.json", REF / "plan.json", REF / "latest.json"):
        if f.exists():
            raise FileExistsError(f)
    save(REF / "plan.json", plan)
    save(HOME / "book.json", book)
    event("initialized", anchor=anchor, capital=capital, peak=old["peak"])


def run():
    api = Demo(ENV, access="trade")
    engine = Engine(api)
    retry = 0
    prev = None
    last_ok = 0
    while True:
        try:
            status = engine.step()
            save(HOME / "dashboard.json", status, public=True)
            health = (len(status["positions"]), status["review"], status["pending"], status["issues"])
            if prev != health or retry or clock() // 300000 != last_ok // 300000:
                event(
                    "heartbeat",
                    equity=status["equity"],
                    positions=len(status["positions"]),
                    pending=status["pending"],
                    review=status["review"],
                    issues=status["issues"],
                )
            prev, last_ok, retry = health, clock(), 0
        except Exception as error:
            retry += 1
            event("cycle-error", **error_site(error), code=getattr(error, "code", None), retry=retry)
            if retry >= 6:
                raise SystemExit(1) from None
        # Normal checks every 15 s. Wake just after bar boundaries, even after a slow check.
        time.sleep(min(15 if not retry else 5, (STEP - clock() % STEP) / 1000 + 2.5))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("preflight", "configure-flat", "init-flat", "run", "check"))
    args = parser.parse_args()
    if args.command == "preflight":
        preflight()
    elif args.command == "check":
        api = Demo(ENV)
        status = load(HOME / "dashboard.json")
        positions = api.positions()
        normal, algo = api.orders()
        print(
            json.dumps(
                dict(
                    equity=api.account()[0],
                    configured=configured(api.settings()),
                    normal=len(normal),
                    conditional=len(algo),
                    positions=list(positions),
                    status=status,
                    blocked=entry_block(HALT, GUARD, 720, "USDT"),
                ),
                ensure_ascii=False,
            )
        )
    else:
        with exclusive(HOME / "strategy.lock"):
            if args.command == "configure-flat":
                preflight(configure=True)
            elif args.command == "init-flat":
                initialize()
            else:
                run()


if __name__ == "__main__":
    main()
