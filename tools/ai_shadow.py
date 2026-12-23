"""Local paper comparison with frozen rules. Public GETs only, no orders.

--init records a forward-only start and refuses to overwrite an existing run.
--update replays closed public bars from that start. Invocations are manual.
Each virtual book starts separately with 1,300 USDT. Nothing is allocated
from Binance. There is no scheduler or background service in this command.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
import time
import urllib.parse
import urllib.request
from dataclasses import asdict
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from experiments.ai_usdt import CRYPTO, DAY, STEP, Case, market, run, stamp  # noqa: E402
from experiments.equity_sessions import adjusted_daily  # noqa: E402
from experiments.regime_study import plans, regime  # noqa: E402

HOURLY = 3600000
TICKERS = ("BTC", "SOL", "NVDA", "SNDK")
SOURCE = "https://fapi.binance.com/fapi/v1/"
HISTORY = "https://query1.finance.yahoo.com/v8/finance/chart/"
PLAN = {
    "version": 1, "capital_per_simulation": 1300, "guard": .20,
    "assets": ["BTC", "SOL", "NVDA", "SNDK"],
    "weights": [1/6, 1/6, 1/3, 1/3], "stock_trend_sessions": 20, "trim": True,
    "variants": [
        ["original_control", 1, 1, False],
        ["moderate", 2, 2, False],
        ["growth", 2, 3, False], ["growth_half", 2, 3, True],
        ["stress_only", 3, 3, False], ["stress_half_only", 3, 3, True],
    ],
}


def public(endpoint, **args):
    if endpoint in {"time", "exchangeInfo", "klines", "markPriceKlines", "fundingRate"}:
        url = SOURCE + endpoint
    elif endpoint in {"NVDA", "SNDK", "SOXX"}:
        url = HISTORY + endpoint
    else:
        raise ValueError("unknown public feed")
    if args:
        url += "?" + urllib.parse.urlencode(args)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=20) as response:
        if response.url.split("?", 1)[0] != url.split("?", 1)[0]:
            raise ValueError("unexpected market-data redirect")
        return json.load(response)


def write_json(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, allow_nan=False, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def server_now():
    ts = int(public("time")["serverTime"])
    if abs(ts - time.time()*1000) > 60_000:
        raise ValueError("server clock mismatch")
    return ts


def bars(path, ticker, endpoint, begin, end, step):
    data = read_json(path) if path.exists() else []
    if data and (data[0][0] != begin or data[-1][0] >= end):
        raise ValueError("market cache belongs to a different run or later date")
    start = data[-1][0]+step if data else begin
    while start < end:
        until = min(start+step*1000, end)
        result = public(endpoint, symbol=ticker+"USDT", interval="1h" if step == HOURLY else "5m",
                        startTime=start, endTime=until-1, limit=1000)
        if [r[0] for r in result] != list(range(start, until, step)):
            raise ValueError(f"missing {ticker} candle, update deferred")
        data.extend([r[:6] for r in result])
        start = until
        time.sleep(.25)
    if len(data) * step != end - begin:
        raise ValueError("invalid candle count")
    if ticker not in CRYPTO and endpoint == "klines" and step == STEP:
        if any(abs(math.log(float(b[4])/float(a[4]))) > math.log(1.6) for a, b in zip(data, data[1:])):
            raise ValueError(f"unusual {ticker} change, review corporate actions before continuing")
    write_json(path, data)


def funding(symbol, start, end):
    records = []
    while start < end:
        batch = public("fundingRate", symbol=symbol+"USDT", startTime=start, endTime=end-1, limit=1000)
        records.extend(batch)
        if len(batch) < 1000:
            break
        start = batch[-1]["fundingTime"]+1
        time.sleep(.3)
    return records


def daily_feed(cache, ticker, start, end):
    reply = public(ticker, interval="1d", period1=(start-540*DAY)//1000,
                   period2=end//1000, events="div,splits")
    raw = reply["chart"]["result"][0]
    times = pd.to_datetime(raw["timestamp"], unit="s", utc=True).tz_convert("America/New_York")
    # Today's live candle, if present, is a clock for the decision only. All signals lag one bar.
    opening = times.normalize() + pd.Timedelta(hours=9, minutes=30)
    raw["timestamp"] = [int(t.timestamp()) for t in opening]
    splits = raw.get("events", {}).get("splits", {})
    if any(int(event["date"])*1000 >= start for event in splits.values()):
        raise ValueError(f"new split detected for {ticker}, review required")
    write_json(cache / f"{ticker}-daily.json", raw)
    frame = adjusted_daily(cache, ticker)
    if len(frame) < 280 or end - frame.index[-1] > 5*DAY:
        raise ValueError("stale daily market data")
    return frame


def prices(cache, start, end):
    cache.mkdir(parents=True, exist_ok=True)
    current = {r["symbol"]: r for r in public("exchangeInfo")["symbols"]
               if r["symbol"] in {t+"USDT" for t in TICKERS}}
    if set(current) != {t+"USDT" for t in TICKERS}:
        raise ValueError("one or more perpetuals not found")
    previous = cache / "rules.json"
    if previous.exists():
        old = read_json(previous)
        for k in current:
            for field in ("LOT_SIZE", "MARKET_LOT_SIZE", "MIN_NOTIONAL"):
                def rule(row):
                    return next(f for f in row["filters"] if f["filterType"] == field)
                if rule(current[k]) != rule(old[k]):
                    raise ValueError(f"{k} {field} changed, review the previous period")
    write_json(previous, current)
    for name in TICKERS:
        s = name+"USDT"
        bars(cache / f"{s}-klines.json", name, "klines", start//HOURLY*HOURLY-60*DAY,
             end//HOURLY*HOURLY, HOURLY)
        for key in ("klines", "markPriceKlines"):
            bars(cache / f"{s}-5m-{key}.json", name, key, start, end, STEP)
        write_json(cache / f"{s}-fundingRate.json", funding(name, start, end))
    daily = {n: daily_feed(cache, n, start, end) for n in ("NVDA", "SNDK", "SOXX")}
    if any(not daily[n].index.equals(daily["SOXX"].index) for n in ("NVDA", "SNDK")):
        raise ValueError("equity session clocks disagree")
    return {s: market(cache, s, start, end) for s in TICKERS}, daily


def calculate(markets, daily, start, end):
    state = regime(daily["SOXX"].close)
    signals, sizes = plans(daily, "equity_tilt", state, "half")
    accounts = []
    for label, risk, extra, halve in PLAN["variants"]:
        original = label == "original_control"
        portfolio = "crypto" if original else "equity_tilt"
        case = Case(portfolio, risk, stock_risk=extra, cash_stocks=True, trim_stocks=not original,
                    capital=PLAN["capital_per_simulation"], drawdown=PLAN["guard"])
        r, closed, _, book = run(markets, case, start, end, start, close_end=False,
                                  sessions=None if original else signals,
                                  stock_scale=sizes if halve else None)
        accounts.append(dict(label=label, equity=float(r["final"]), return_pct=float(r["ret"]),
                             max_drawdown_pct=float(r["dd"]),
                             halt=r["halted"], fees=r["fees"], funding=r["funding"], open_count=len(book),
                             virtual_open=[asdict(t) for t in book.values()],
                             closed=closed, skipped=r["skipped"], margin_flags=r["margin_flags"]))
    return dict(mode="virtual_only", start_utc=stamp(start), through_utc=stamp(end),
                doubling_pace=1300 * 2**((end-start)/DAY/365), books=accounts)


def source_hash():
    root = Path(__file__).resolve().parents[1]
    files = [Path(__file__), *(root / "experiments" / f for f in
                              ("ai_usdt.py", "equity_sessions.py", "regime_study.py")),
             *(root / "bot" / f for f in ("order_limits.py", "indicators.py",
                                          "strategies/base.py", "strategies/ma_cross.py"))]
    h = hashlib.sha256()
    for p in files:
        h.update(p.read_bytes().replace(b"\r\n", b"\n"))
    return h.hexdigest()


def initialize(folder, now):
    folder.mkdir(parents=True, exist_ok=True)
    anchor = (now//STEP+1)*STEP
    data = dict(plan=PLAN, source_hash=source_hash(), anchor=anchor, start_utc=stamp(anchor))
    with (folder / "plan.json").open("x", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    print("Virtual only. Frozen UTC start", stamp(anchor))


def update(folder, now):
    meta = read_json(folder / "plan.json")
    if meta["source_hash"] != source_hash() or meta["plan"] != PLAN:
        raise ValueError("research rules changed, preserve the old experiment")
    start = meta["anchor"]
    end = (now-30_000)//STEP*STEP
    if end <= start:
        print("No completed bars after the frozen anchor yet.")
        return
    latest = folder / "latest.json"
    if latest.exists() and read_json(latest)["through_utc"] == stamp(end):
        print("No new completed bars.")
        return
    markets, daily = prices(folder / "market", start, end)
    data = calculate(markets, daily, start, end)
    if latest.exists():
        old = read_json(latest)
        previous_end = int(pd.Timestamp(old["through_utc"], tz="UTC").timestamp())*1000
        if previous_end > end:
            raise ValueError("refuse to roll the ledger backwards")
        replay = calculate(markets, daily, start, previous_end)
        if old != replay:
            raise ValueError("prior simulated ledger revised, review feeds before advancing")
    write_json(folder / f"asof-{end}.json", data)
    write_json(latest, data)
    print(data["through_utc"], [(b["label"], round(b["equity"], 2), b["open_count"]) for b in data["books"]])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    opts = parser.add_mutually_exclusive_group(required=True)
    opts.add_argument("--init", action="store_true")
    opts.add_argument("--update", action="store_true")
    parser.add_argument("--folder", type=Path, default=Path("reports/ai-usdt/shadow"))
    args = parser.parse_args()
    if args.init:
        initialize(args.folder, server_now())
    else:
        update(args.folder, server_now())
