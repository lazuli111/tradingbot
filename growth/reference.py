"""Independent four-leg paper comparison. Public GETs only, no Demo client or account access."""

from __future__ import annotations

import hashlib
import time
from dataclasses import asdict, replace
from pathlib import Path

from experiments.ai_usdt import DAY, STEP, market, run
from tools.ai_shadow import HOURLY, TICKERS, bars, funding, public, server_now, source_hash
from .signals import CASE, prepare_session, stock_times, stocks
from .store import REF, event, exclusive, load, save


def fingerprint():
    h = hashlib.sha256(source_hash().encode())
    for f in ("signals.py", "reference.py"):
        h.update(Path(__file__).with_name(f).read_bytes().replace(b"\r\n", b"\n"))
    return h.hexdigest()


def prices(cache, start, end):
    data = public("exchangeInfo")["symbols"]
    rules = {x["symbol"]: x for x in data if x["symbol"] in {n + "USDT" for n in TICKERS}}
    if len(rules) != len(TICKERS):
        raise ValueError("missing perpetuals")
    path = cache / "rules.json"
    if path.exists():
        old = load(path)
        for s in rules:
            for f in ("MARKET_LOT_SIZE", "LOT_SIZE", "MIN_NOTIONAL"):
                a, b = [next(x for x in row[s]["filters"] if x["filterType"] == f) for row in (old, rules)]
                if a != b:
                    raise ValueError(f"{s} sizing changed; review before continuing")
    save(path, rules)
    out = {}
    for n in TICKERS:
        s = n + "USDT"
        bars(
            cache / (s + "-klines.json"),
            n,
            "klines",
            start // HOURLY * HOURLY - 60 * DAY,
            end // HOURLY * HOURLY,
            HOURLY,
        )
        for key in ("klines", "markPriceKlines"):
            bars(cache / f"{s}-5m-{key}.json", n, key, start, end, STEP)
        save(cache / f"{s}-fundingRate.json", funding(n, start, end))
        out[n] = market(cache, n, start, end)
    return out


def schedule(cache, start, end):
    signals, sizes = {}, {}
    for ts in stock_times(start, end):
        path = cache / f"decision-{ts}.json"
        if not path.exists():
            save(path, stocks(cache, start, ts, ("NVDA", "SNDK")))
        d = load(path)
        if d["NVDA"]["scale"] != d["SNDK"]["scale"] or any(v["ts"] != ts for v in d.values()):
            raise ValueError("equity decision mismatch")
        signals[ts] = {n: (n, v["side"], v["distance"]) for n, v in d.items()}
        sizes[ts] = d["NVDA"]["scale"]
    return signals, sizes


def evaluate(plan, markets, signals, sizes, end):
    start = plan["anchor"]
    case = replace(CASE, capital=plan["capital"])
    r, trades, _, book = run(
        markets, case, start, end, start, close_end=False, sessions=signals, stock_scale=sizes
    )
    return dict(
        **plan,
        through=end,
        equity=float(r["final"]),
        return_pct=float(r["ret"]),
        max_drawdown_pct=float(r["dd"]),
        halted=r["halted"],
        funding=r["funding"],
        fees=r["fees"],
        open=[asdict(t) for t in book.values()],
        closed=trades,
        fingerprint=fingerprint(),
        skipped=r["skipped"],
        margin_flags=r["margin_flags"],
    )


def update(root, now):
    plan = load(root / "plan.json")
    if (
        plan["mode"] != "virtual_only"
        or plan["plan"] != "growth_half"
        or plan["assets"] != list(TICKERS)
        or plan["anchor"] % STEP
    ):
        raise ValueError("invalid shadow plan")
    start, end = plan["anchor"], (now - 30_000) // STEP * STEP
    path = root / "latest.json"
    old = load(path) if path.exists() else None
    if old:
        if old["fingerprint"] != fingerprint() or any(old[k] != v for k, v in plan.items()):
            raise ValueError("shadow plan changed")
        if old["through"] > end:
            raise ValueError("clock moved backwards")
        if old["through"] == end:
            return old
    if end <= start:
        return None
    cache = root / "market"
    markets = prices(cache, start, end)
    signals, sizes = schedule(cache, start, end)
    if old and old != evaluate(plan, markets, signals, sizes, old["through"]):
        raise ValueError("past shadow book changed; inspect market inputs")
    data = evaluate(plan, markets, signals, sizes, end)
    save(root / f"day-{end // DAY}.json", data)
    save(path, data, public=True)
    event("virtual-only", through=end, equity=data["equity"], positions=len(data["open"]))
    return data


def main():
    with exclusive(REF / "shadow.lock"):
        while True:
            try:
                now = server_now()
                update(REF, now)
                prepare_session(REF / "market", load(REF / "plan.json")["anchor"], now, ("NVDA", "SNDK"))
                # Recheck 40 s after each 5-minute boundary.
                time.sleep(300 - (time.time() - 40) % 300)
            except Exception as exc:
                event("shadow-error", error=type(exc).__name__, detail=str(exc)[:160])
                time.sleep(60)


if __name__ == "__main__":
    main()
