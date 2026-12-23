"""USDT-only Demo drawdown guard. Existing five-minute timer and peak are retained."""

from __future__ import annotations

import math

from bot.halt import write_halt
from .exchange import Demo, LEVERAGE, PREFIX, clock, matches_position
from .store import GUARD, HALT, ROOT, HOME, load, save, utc

LIMIT = 0.20


def guard_state(path=GUARD):
    st = load(path)
    if (
        st.get("asset", "USDT") != "USDT"
        or type(st.get("halted")) is not bool
        or type(st.get("peak")) not in (float, int)
        or not math.isfinite(st["peak"])
        or st["peak"] <= 0
    ):
        raise ValueError("invalid USDT peak or status")
    return st


def check(api, guard=GUARD, halt=HALT, book=HOME / "book.json"):
    state = guard_state(guard)
    equity, free = api.account()
    info = load(book)
    if info["plan"] != "growth_half" or not math.isfinite(info["peak"]) or info["peak"] <= 0:
        raise ValueError("invalid book")
    state["asset"] = "USDT"
    state["peak"] = max(equity, info["peak"], state["peak"])
    dd = equity / state["peak"] - 1
    if equity <= state["peak"] * (1 - LIMIT) or info["halted"]:
        state.update(halted=True, reason="USDT Demo 组合回撤达到 20%，锁定停机")
    if state["halted"] and not halt.exists():
        write_halt(state.get("reason") or "USDT Demo locked", halt)
    positions = api.positions()
    state["updated"] = utc()
    state["flatten_pending"] = state["halted"] and bool(positions)
    save(guard, state, public=True)
    print(
        f"{utc()}  权益 {equity:.2f}  峰值 {state['peak']:.2f}  回撤 {dd:+.2%}  "
        f"持仓 {len(positions)}  免费 {free:.2f}" + ("  [已停机]" if state["halted"] else ""),
        flush=True,
    )
    if state["flatten_pending"]:
        for s, p in positions.items():
            if s not in LEVERAGE or not matches_position(info["owned"].get(s), p):
                print(utc(), "unmanaged USDT exposure: review required", s, flush=True)
                continue
            try:
                api.market(s, -float(p["positionAmt"]), f"{PREFIX}g-{s}-{clock()}", reduce=True)
            except Exception as exc:
                print(utc(), "guard exit needs review", s, type(exc).__name__, flush=True)
        state["flatten_pending"] = bool(api.positions())
        save(guard, state, public=True)
        return 3 if state["flatten_pending"] else 0
    return 0


if __name__ == "__main__":
    raise SystemExit(check(Demo(ROOT / ".env", access="guard")))
