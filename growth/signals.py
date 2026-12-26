"""Public-only signal inputs shared by the USDT Demo and four-asset reference."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
import math

from experiments.ai_usdt import BAR, DAY, STEP, Case, PORTFOLIOS, features, read_bars, size_order
from experiments.equity_sessions import adjusted_daily, next_day
from experiments.regime_study import regime
from tools.ai_shadow import HOURLY, bars, public, write_json
from .store import error_site, event, load, save

NY = ZoneInfo("America/New_York")
CASE = Case("equity_tilt", 2, stock_risk=3, cash_stocks=True, trim_stocks=True)
WEIGHTS = PORTFOLIOS[CASE.portfolio]
# NYSE full closures https://www.nyse.com/trade/hours-calendars
HOLIDAYS = {
    2026: {101, 119, 216, 403, 525, 619, 703, 907, 1126, 1225},
    2027: {101, 118, 215, 326, 531, 618, 705, 906, 1125, 1224},
    2028: {117, 221, 414, 529, 619, 704, 904, 1123, 1225},
}


def market_day(d: date):
    if d.year not in HOLIDAYS:
        raise ValueError("US equity calendar needs update")
    return d.weekday() < 5 and d.month * 100 + d.day not in HOLIDAYS[d.year]


def open_ms(d: date):
    return int(datetime.combine(d, time(9, 30), NY).timestamp()) * 1000


def local_day(ts):
    return datetime.fromtimestamp(ts / 1000, NY).date()


def previous_day(day):
    d = day - timedelta(days=1)
    while not market_day(d):
        d -= timedelta(days=1)
    return d


def stock_times(start, end):
    day = local_day(start)
    while day <= local_day(end):
        t = open_ms(day) + STEP
        if start <= t < end and market_day(day):
            yield t
        day += timedelta(days=1)


def daily_source(ticker, anchor, day):
    # Use New York midnight as an exclusive upper bound, even if a vendor includes today's
    # incomplete regular-session row during market hours.
    return public(
        ticker,
        period1=(anchor - 540 * DAY) // 1000,
        period2=int(datetime.combine(day, time.min, NY).timestamp()),
        interval="1d",
        events="div,splits",
    )["chart"]["result"][0]


def closed_history(raw, day):
    """Discard only a suffix of non-completed sessions, never gaps in the input history."""
    times = raw["timestamp"]
    sessions = [open_ms(local_day(t * 1000)) // 1000 for t in times]
    cutoff = open_ms(day) // 1000
    keep = next((i for i, t in enumerate(sessions) if t >= cutoff), len(times))
    if not keep or any(t < cutoff for t in sessions[keep:]):
        raise ValueError("invalid session order")
    quote = raw["indicators"]["quote"][0]
    adjusted = raw["indicators"]["adjclose"][0]["adjclose"]
    prices = {name: quote[name] for name in ("open", "high", "low", "close")}
    if any(len(v) != len(times) for v in (*prices.values(), adjusted)):
        raise ValueError("unaligned daily observations")
    return {
        **raw,
        "timestamp": sessions[:keep],
        "indicators": {
            "quote": [{k: v[:keep] for k, v in prices.items()}],
            "adjclose": [{"adjclose": adjusted[:keep]}],
        },
    }


def validated_frame(cache, ticker, anchor, day, raw):
    if any(int(e["date"]) * 1000 >= anchor for e in raw.get("events", {}).get("splits", {}).values()):
        raise ValueError(f"{ticker} split needs review")
    write_json(cache / f"{ticker}-daily.json", closed_history(raw, day))
    frame = adjusted_daily(cache, ticker)
    # All scheduled observations in the calendar's coverage must be present.
    first = max(local_day(frame.index[0]), date(min(HOLIDAYS), 1, 1))
    known = [
        open_ms(first + timedelta(days=i))
        for i in range((day - first).days)
        if market_day(first + timedelta(days=i))
    ]
    if (
        len(frame) < 300
        or frame.index[-1] != open_ms(previous_day(day))
        or list(frame.index[frame.index >= open_ms(first)]) != known
        or (frame.high < frame.low).any()
        or (frame.close.pct_change().abs().tail(20) > 0.60).any()
    ):
        raise ValueError(f"{ticker} missing or suspect daily history")
    # Never use the latest partial bar. A placeholder schedules the shifted prior-close signal.
    frame.loc[open_ms(day)] = frame.iloc[-1]
    return frame


def prepare_session(cache, anchor, now, tickers):
    """Pre-validate prior closes before the open. This routine cannot place an order."""
    try:
        day = local_day(now)
        opening = open_ms(day)
        if not opening - 3 * STEP <= now < opening or not market_day(day):
            return
        for ticker in ("SOXX", *tickers):
            path = cache / f"{ticker}-prior.json"
            if path.exists() and load(path).get("opening") == opening:
                continue
            raw = daily_source(ticker, anchor, day)
            validated_frame(cache, ticker, anchor, day, raw)
            save(path, dict(opening=opening, anchor=anchor, captured=now, raw=closed_history(raw, day)))
            event("prior-ready", ticker=ticker, opening=opening)
    except Exception as error:
        # An optional prefetch must not stop position checks or shadow settlements.
        event("prior-unavailable", **error_site(error))


def equity_frame(cache: Path, ticker: str, anchor: int, ts: int):
    """Only a validated packet for this exact session and experiment can be reused."""
    day = local_day(ts)
    opening = open_ms(day)
    path = cache / f"{ticker}-prior.json"
    prior = load(path) if path.exists() else {}
    if (
        prior.get("opening") == opening
        and prior.get("anchor") == anchor
        and opening - 3 * STEP <= prior["captured"] < opening
    ):
        raw = prior["raw"]
    else:
        raw = daily_source(ticker, anchor, day)
    return validated_frame(cache, ticker, anchor, day, raw)


def stocks(cache, anchor, ts, tickers):
    day = local_day(ts)
    if not market_day(day) or ts != open_ms(day) + STEP:
        raise ValueError("not a scheduled equity decision")
    frames = {s: equity_frame(cache, s, anchor, ts) for s in ("SOXX", *tickers)}
    sector = frames["SOXX"]
    obs = regime(sector.close).iloc[-2]
    if not all(math.isfinite(v) for v in (obs.rv, obs.threshold, obs.efficiency)):
        raise ValueError("invalid regime inputs")
    result = {}
    for s in tickers:
        df = frames[s]
        if not df.index[-280:].equals(sector.index[-280:]):
            raise ValueError("inconsistent equity dates")
        signal = next_day(df, (20,))
        if signal.index[-1] != ts - STEP:
            raise ValueError("missing prior session signal")
        x = signal.iloc[-1]
        if not 0 < x.distance < 1:
            raise ValueError("unsafe stock ATR")
        result[s] = dict(
            ts=ts,
            side=int(x.side),
            distance=float(x.distance),
            scale=0.5 if obs.chop else 1.0,
            close=float(df.close.iloc[-2]),
            previous=str(previous_day(day)),
            volatility=float(obs.rv),
            threshold=float(obs.threshold),
            efficiency=float(obs.efficiency),
        )
    return result


def crypto(cache, anchor, ticker, ts):
    if ticker not in ("BTC", "SOL") or ts % BAR:
        raise ValueError("not a scheduled crypto decision")
    name = ticker + "USDT-klines"
    bars(cache / (name + ".json"), ticker, "klines", anchor // HOURLY * HOURLY - 60 * DAY, ts, HOURLY)
    candle = features(read_bars(cache, name, HOURLY)).loc[ts]
    if not 0 < candle.distance < candle.close:
        raise ValueError("unsafe crypto ATR")
    return dict(
        ts=ts,
        side=int(candle.signal),
        distance=float(candle.distance),
        close=float(candle.close),
        scale=1.0,
    )


def quantity(ticker, decision, limits, equity, free, mark, gross):
    """One third remains cash. Exposure ceilings are separate from the ATR budget."""
    if ticker not in ("BTC", "SOL", "NVDA"):
        raise ValueError("ticker outside Demo allocation")
    stock = ticker == "NVDA"
    scale = decision["scale"]
    if scale not in ((0.5, 1.0) if stock else (1.0,)):
        raise ValueError("invalid risk scale")
    distance = decision["distance"] * (mark if stock else 1)
    if not 0 < distance < mark or not all(math.isfinite(v) for v in (equity, free, gross, mark)):
        raise ValueError("invalid sizing inputs")
    room = min(equity * CASE.leverage * 0.95 - gross, (free - equity / 3) * (0.99 if stock else 1.98))
    qty = size_order(
        ticker, decision["ts"], mark, limits, WEIGHTS[ticker] * scale, equity, room, distance, CASE
    )
    return decision["side"] * qty, distance
