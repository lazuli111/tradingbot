"""USDT Demo contract tests. No network or real order calls."""

from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from io import BytesIO
from urllib.parse import parse_qs, urlsplit

import pytest

from bot.order_limits import MarketLimits
from experiments.ai_usdt import DAY, STEP, ms
from growth import engine, reference
from growth.engine import Engine, matches, new_book, stop_price, trim_qty
from growth.exchange import Demo, DemoError, LEVERAGE, PREFIX, allowed, configured
from growth.guard import check
from growth.signals import local_day, open_ms, previous_day, quantity, stock_times
from growth.store import load, save, utc

TS = ms("2026-12-23 14:35")
NV = "NVDAUSDT"
BTC = "BTCUSDT"
RULE = {
    "filters": [
        dict(filterType="LOT_SIZE", minQty=".01", stepSize=".01", maxQty="1000"),
        dict(filterType="MARKET_LOT_SIZE", minQty=".01", stepSize=".01", maxQty="1000"),
        dict(filterType="MIN_NOTIONAL", notional="5"),
        dict(filterType="PRICE_FILTER", tickSize=".01", minPrice=".01", maxPrice="20000"),
    ]
}
DECISION = dict(ts=TS, side=1, scale=0.5, distance=0.10, close=100.0)


def settings():
    return {s: dict(marginType="ISOLATED", leverage=l, isAutoAddMargin=False) for s, l in LEVERAGE.items()}


class Mock:
    eq = free = 1300.0
    price = 100.0
    timeout = refuse_stop = reject = False

    def __init__(self):
        self.active, self.stops, self.sent, self.ack = {}, [], [], {}

    def quote(self, s):
        return self.price

    def settings(self):
        return settings()

    def rules(self):
        return dict.fromkeys(LEVERAGE, RULE)

    def account(self):
        return self.eq, self.free

    def positions(self):
        return deepcopy(self.active)

    def orders(self):
        return [], deepcopy(self.stops)

    def now(self):
        return engine.clock()

    def market(self, s, qty, cid, *, reduce=False):
        assert s in LEVERAGE
        if self.reject:
            raise DemoError("v1/order", 400, -4411)
        self.sent.append((s, qty, cid, reduce))
        previous = float(self.active.get(s, {}).get("positionAmt", 0))
        if reduce:
            assert previous * qty < 0 and abs(qty) <= abs(previous)
        else:
            assert not previous
        if abs(previous + qty) < 1e-8:
            self.active.pop(s, None)
        else:
            self.active[s] = dict(
                positionAmt=str(previous + qty),
                symbol=s,
                markPrice=str(self.price),
                entryPrice=self.active.get(s, {}).get("entryPrice", str(self.price)),
            )
        r = dict(
            symbol=s,
            clientOrderId=cid,
            status="FILLED",
            side="BUY" if qty > 0 else "SELL",
            avgPrice=str(self.price),
            executedQty=str(abs(qty)),
        )
        self.ack[cid] = r
        if self.timeout:
            raise TimeoutError
        return r

    def get(self, route, **kw):
        if route == "v1/userTrades":
            return []
        if route == "v1/order":
            if kw["origClientOrderId"] not in self.ack:
                raise DemoError(route, 400, -2013)
            return self.ack[kw["origClientOrderId"]]
        raise AssertionError(route)

    def protect(self, s, qty, trigger, cid):
        if self.refuse_stop:
            raise DemoError("v1/algoOrder", 400, -4400)
        self.stops.append(
            dict(
                symbol=s,
                clientAlgoId=cid,
                algoStatus="NEW",
                orderType="STOP_MARKET",
                positionSide="BOTH",
                side="SELL" if qty > 0 else "BUY",
                workingType="MARK_PRICE",
                closePosition=True,
                priceProtect=False,
                triggerPrice=trigger,
            )
        )

    def cancel_stop(self, s, cid):
        assert cid.startswith(PREFIX)
        self.stops = [p for p in self.stops if p["clientAlgoId"] != cid]


@pytest.fixture
def sim(tmp_path, monkeypatch):
    save(tmp_path / "book.json", new_book(1300, 1320, TS))
    guard, flag = tmp_path / "guard", tmp_path / "HALT"
    save(guard, dict(asset="USDT", peak=1320, halted=False, updated=utc()))
    now = [TS + 3000]
    monkeypatch.setattr(engine, "clock", lambda: now[0])
    monkeypatch.setattr(engine.time, "sleep", lambda seconds: None)
    api = Mock()
    e = Engine(api, tmp_path, guard, flag)
    e.rules = api.rules()
    return e, api, now


def test_enter_protect_reserve_and_no_duplicate(sim):
    e, api, _ = sim
    e.decide(NV, DECISION)
    assert len(api.sent) == 1 and len(api.stops) == 1
    # Preserve the frozen replay's conservative floor at a floating-point lot boundary.
    assert 1.29 <= api.sent[0][1] <= 1.30
    assert (
        api.sent[0][1] == quantity("NVDA", DECISION, MarketLimits.from_binance(RULE), 1300, 1300, 100, 0)[0]
    )
    assert e.book["owned"][NV]["protected"]
    assert Decimal(api.stops[0]["triggerPrice"]) == 90
    e = Engine(api, e.home, e.guard, e.halt)
    e.rules = api.rules()
    e.reconcile()
    e.decide(NV, DECISION)
    assert len(api.sent) == 1 and len(api.stops) == 1
    assert matches(api.stops[0], e.book["owned"][NV])
    assert not matches({**api.stops[0], "workingType": "CONTRACT_PRICE"}, e.book["owned"][NV])


def test_stop_fill_prevents_same_side_reentry_and_deletes_orphan(sim):
    e, api, now = sim
    e.decide(NV, DECISION)
    api.active.clear()
    e.reconcile()
    assert not api.stops and not e.book["owned"]
    now[0] += DAY
    e.decide(NV, {**DECISION, "ts": TS + DAY})
    assert len(api.sent) == 1
    now[0] += DAY
    e.decide(NV, {**DECISION, "ts": TS + 2 * DAY, "side": -1})
    assert api.sent[-1][1] < 0 and Decimal(api.stops[0]["triggerPrice"]) == 110


def test_timeout_reconcile_after_restart(sim):
    e, api, _ = sim
    api.timeout = True
    with pytest.raises(TimeoutError):
        e.decide(NV, DECISION)
    assert load(e.file)["pending"][NV]
    api.timeout = False
    restored = Engine(api, e.home, e.guard, e.halt)
    restored.rules = api.rules()
    restored.reconcile()
    restored.decide(NV, DECISION)
    assert not restored.book["pending"] and len(api.sent) == 1 and len(api.stops) == 1


def test_unknown_unfilled_suppresses_retry(sim):
    e, api, now = sim
    api.timeout = True
    with pytest.raises(TimeoutError):
        e.decide(NV, DECISION)
    api.ack.clear()
    api.active.clear()
    now[0] += 65_000
    e.reconcile()
    e.decide(NV, DECISION)
    assert not e.can_enter() and len(api.sent) == 1 and NV in e.book["review"]


def test_exchange_rejection_no_phantom_position(sim):
    e, api, _ = sim
    api.reject = True
    with pytest.raises(DemoError):
        e.decide(NV, DECISION)
    assert not e.book["pending"] and not e.book["owned"] and not e.can_enter()


def test_missing_stop_closes_reduce_only_and_blocks(sim):
    e, api, _ = sim
    api.refuse_stop = True
    e.decide(NV, DECISION)
    assert not api.active and len(api.sent) == 2
    assert api.sent[-1][3] and not e.can_enter()


def test_reversal_waits_for_flat_and_protects_new_position(sim):
    e, api, now = sim
    e.decide(NV, DECISION)
    now[0] += DAY
    e.decide(NV, {**DECISION, "side": -1, "ts": TS + DAY})
    assert [x[3] for x in api.sent] == [False, True, False]
    assert len(api.stops) == 1 and api.stops[0]["side"] == "BUY"


def test_guard_lock_survives_restart_and_recovery(sim):
    e, api, now = sim
    e.decide(NV, DECISION)
    api.eq = 1054.4
    e.risk(now[0])
    e.reconcile()
    assert not api.active and e.halt.exists() and e.book["halted"]
    api.eq = 1300
    assert check(api, e.guard, e.halt, e.file) == 0
    assert load(e.guard)["halted"] and load(e.guard)["peak"] == 1320
    e.halt.unlink()
    restored = Engine(api, e.home, e.guard, e.halt)
    restored.risk(now[0])
    assert restored.halt.exists() and not restored.can_enter()


def test_independent_guard_only_reduces_managed_positions(sim):
    e, api, _ = sim
    e.decide(NV, DECISION)
    api.active["OTHERUSDT"] = dict(positionAmt=1.0)
    api.eq = 1000
    assert check(api, e.guard, e.halt, e.file) == 3
    assert list(api.active) == ["OTHERUSDT"] and api.sent[-1][3]
    assert load(e.guard)["flatten_pending"] and e.halt.exists()


@pytest.mark.parametrize("change", [{"positionAmt": -1}, {"positionAmt": 5}, {"entryPrice": "150"}])
def test_external_change_to_owned_symbol_stops_all_reductions(sim, change):
    e, api, now = sim
    e.decide(NV, DECISION)
    api.active[NV].update(change)
    e.reconcile()
    assert not e.book["owned"][NV]["protected"]
    assert NV in e.book["review"] and not e.can_enter()
    now[0] += DAY
    e.decide(NV, {**DECISION, "ts": now[0], "side": 0})
    api.eq = 1000
    assert check(api, e.guard, e.halt, e.file) == 3
    assert len(api.sent) == 1 and api.active[NV]
    assert load(e.guard)["flatten_pending"] and e.halt.exists()


def test_flat_does_not_cancel_unowned_stop_with_similar_prefix(sim):
    e, api, _ = sim
    api.stops.append(dict(symbol=NV, clientAlgoId=f"{PREFIX}{NV}-123-s"))
    e.reconcile()
    assert len(api.stops) == 1 and not e.can_enter()
    assert NV in e.issues and "algo" in e.issues


@pytest.mark.parametrize("cause", ["manual", "stale", "day", "asset", "unknown", "late", "external"])
def test_block_entries_only(sim, cause):
    e, api, now = sim
    if cause == "manual":
        e.halt.touch()
    if cause == "stale":
        old = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
        save(e.guard, {**load(e.guard), "updated": old})
    if cause == "day":
        api.eq = 1260
    if cause == "asset":
        save(e.guard, {**load(e.guard), "asset": "USDC"})
    if cause == "unknown":
        e.book["pending"][BTC] = {}
    if cause == "late":
        now[0] += 200_000
    if cause == "external":
        e.algo.append(dict(symbol=NV, clientAlgoId="other"))
    e.decide(NV, DECISION)
    assert not api.sent


def test_manual_pause_lets_exits_run(sim):
    e, api, now = sim
    e.decide(NV, DECISION)
    e.halt.touch()
    now[0] += DAY
    e.decide(NV, {**DECISION, "ts": TS + DAY, "side": -1})
    assert not api.active and api.sent[-1][3] and not api.stops


def test_daily_trim_and_stop_round_towards_entry():
    limits = MarketLimits.from_binance(RULE)
    assert trim_qty(5, 100, 1300, limits) == -0.88
    assert trim_qty(-5, 100, 1300, limits) == 0.88
    assert trim_qty(0.5, 100, 1300, limits) == 0
    assert stop_price(RULE, 100, 1, 1.231) == "98.77"
    assert stop_price(RULE, 100, -1, 1.231) == "101.23"


@pytest.mark.parametrize(
    "ticker,scale,loss",
    [("NVDA", 1.0, 26.0), ("NVDA", 0.5, 13.0), ("BTC", 1.0, 1300 / 300), ("SOL", 1.0, 1300 / 300)],
)
def test_sizing_uses_original_denominator_and_reserve(ticker, scale, loss):
    limits = MarketLimits.from_binance(RULE)
    signal = {**DECISION, "scale": scale, "distance": 0.1 if ticker == "NVDA" else 10}
    qty, distance = quantity(ticker, signal, limits, 1300, 1300, 100, 0)
    assert 0 <= loss - qty * distance < 0.101
    assert quantity(ticker, signal, limits, 1300, 430, 100, 0)[0] == 0
    with pytest.raises(ValueError):
        quantity("SNDK", signal, limits, 1300, 1300, 100, 0)


def test_scheduling_clock_dst_holidays_and_weekends():
    assert previous_day(date(2026, 12, 28)) == date(2026, 12, 24)
    assert list(stock_times(ms("2026-12-24"), ms("2026-12-28"))) == [ms("2026-12-24 14:35")]
    assert open_ms(date(2027, 6, 22)) + STEP == ms("2027-06-22 13:35")
    assert local_day(TS) == date(2026, 12, 23)
    with pytest.raises(ValueError):
        list(stock_times(ms("2030"), ms("2030-02-01")))


def test_narrow_demo_transport_and_isolation(tmp_path):
    assert configured(settings())
    assert not configured({**settings(), NV: {**settings()[NV], "leverage": 10}})
    for s in ("SNDKUSDT", "BTCUSDC", "NVDA", None):
        assert not allowed("POST", "v1/leverage", dict(symbol=s, leverage=2))
    for path in (
        "v1/positionSide/dual",
        "v1/transfer",
        "v1/order",
        "v1/allOpenOrders",
        "https://example.com",
    ):
        assert not allowed("POST", path, dict(symbol=BTC))
    assert not allowed("DELETE", "v1/algoOrder", dict(symbol=NV, clientAlgoId="external"))
    env = tmp_path / "mock"
    env.write_text("BINANCE_API_KEY=fake\nBINANCE_API_SECRET=example\n", encoding="utf-8")
    for scope in ("test", "read", "guard", "setup"):
        with pytest.raises(PermissionError):
            Demo(env, access=scope).market(BTC, 0.1, PREFIX + "x")


def test_cancel_checks_scope_then_sends_only_client_id(tmp_path, monkeypatch):
    requests = []

    class Client:
        def __init__(self, host, **kwargs):
            assert host == "demo-fapi.binance.com"

        def request(self, method, path, body, headers):
            requests.append((method, urlsplit(path), body))

        def getresponse(self):
            response = BytesIO(b'{"code":200}')
            response.status = 200
            return response

        def close(self):
            pass

    monkeypatch.setattr("growth.exchange.http.client.HTTPSConnection", Client)
    env = tmp_path / "mock"
    env.write_text("BINANCE_API_KEY=fake\nBINANCE_API_SECRET=example\n", encoding="utf-8")
    api = Demo(env, access="trade")
    cid = f"{PREFIX}{NV}-123-s"
    for name in ("SNDKUSDT", "BTCUSDC", BTC):
        with pytest.raises(ValueError):
            api.cancel_stop(name, cid)
    with pytest.raises(PermissionError):
        Demo(env, access="guard").cancel_stop(NV, cid)
    api.cancel_stop(NV, cid)
    assert len(requests) == 1
    method, url, body = requests[0]
    assert method == "DELETE" and url.path == "/fapi/v1/algoOrder" and body is None
    query = parse_qs(url.query)
    assert set(query) == {"clientAlgoId", "timestamp", "recvWindow", "signature"}
    assert query["clientAlgoId"] == [cid]


def test_reference_against_frozen_replay_and_restart(tmp_path, monkeypatch):
    from test_ai_usdt import flat

    plan = dict(
        anchor=TS, capital=1234.56, plan="growth_half", mode="virtual_only", assets=list(reference.TICKERS)
    )
    save(tmp_path / "plan.json", plan)
    markets = {s: flat(3) for s in reference.TICKERS}
    decisions = {TS: {"NVDA": ("NVDA", 1, 0.1), "SNDK": ("SNDK", -1, 0.1)}}
    monkeypatch.setattr(reference, "prices", lambda *a: markets)
    monkeypatch.setattr(reference, "schedule", lambda *a: (decisions, {TS: 0.5}))
    assert reference.update(tmp_path, TS + STEP + 29_999) is None
    first = reference.update(tmp_path, TS + STEP + 30_000)
    assert len(first["open"]) == 2 and first["mode"] == "virtual_only"
    assert first == reference.update(tmp_path, TS + STEP + 50_000)
    second = reference.update(tmp_path, TS + 2 * STEP + 30_000)
    assert first["open"] == second["open"]
    decisions[TS]["SNDK"] = ("SNDK", 1, 0.1)
    with pytest.raises(ValueError, match="past shadow"):
        reference.update(tmp_path, TS + 3 * STEP + 30_000)
    assert second == load(tmp_path / "latest.json")


def test_whole_cycle_skips_old_crypto_and_stops_on_local_trigger(sim, monkeypatch):
    e, api, now = sim
    monkeypatch.setattr(engine, "stocks", lambda *args: {"NVDA": DECISION})
    monkeypatch.setattr(engine, "crypto", lambda *args: pytest.fail("stale crypto signal"))
    snap = e.step()
    assert list(snap["positions"]) == [NV] and snap["positions"][NV]["protected"]
    assert not snap["issues"] and not snap["pending"]
    api.active[NV]["markPrice"] = "89"
    now[0] += 10000
    closed = e.step()
    assert not closed["positions"] and not api.stops and len(api.sent) == 2
    assert api.sent[-1][3]


def test_crypto_entries_only_on_new_bar_and_no_sndk_reallocation(sim, monkeypatch):
    e, api, now = sim
    ts = ms("2026-12-23 16:00")
    now[0] = ts + 3000
    monkeypatch.setattr(engine, "stocks", lambda *args: {"NVDA": DECISION})
    monkeypatch.setattr(
        engine, "crypto", lambda *args: dict(ts=ts, side=1, distance=10, scale=1.0, close=100.0)
    )
    snap = e.step()
    assert set(snap["positions"]) == {"BTCUSDT", "SOLUSDT"}
    assert all(0.42 <= p["qty"] <= 0.44 for p in snap["positions"].values())
    assert not snap["issues"] and not snap["pending"]
    now[0] += 5000
    e.step()
    assert len(api.sent) == 2 and len(api.stops) == 2


def test_paused_settings_prevent_new_positions(sim, monkeypatch):
    e, api, _ = sim
    monkeypatch.setattr(engine, "stocks", lambda *args: {"NVDA": DECISION})
    monkeypatch.setattr(api, "settings", lambda: {**settings(), NV: {**settings()[NV], "leverage": 10}})
    assert e.step()["issues"]["settings"]
    assert not api.sent


def test_one_leg_pending_after_restart_blocks_others(sim):
    e, api, now = sim
    api.timeout = True
    with pytest.raises(TimeoutError):
        e.decide(NV, DECISION)
    api.timeout = False
    e.resolve()
    assert not e.can_enter()
    e.reconcile()
    assert e.can_enter()
    assert len(api.stops) == 1


def test_short_ack_verified_in_same_cycle_without_resending(sim, monkeypatch):
    e, api, _ = sim
    market = api.market

    def ack_only(*args, **kwargs):
        order = market(*args, **kwargs)
        return {"clientOrderId": order["clientOrderId"]}

    monkeypatch.setattr(api, "market", ack_only)
    e.decide(NV, DECISION)
    assert len(api.sent) == len(api.stops) == 1
    assert not e.book["pending"] and e.book["owned"][NV]["protected"]


def test_ack_not_yet_visible_never_creates_duplicate(sim, monkeypatch):
    e, api, _ = sim
    market = api.market

    def invisible(*args, **kwargs):
        market(*args, **kwargs)
        api.ack.clear()
        return {}

    monkeypatch.setattr(api, "market", invisible)
    e.decide(NV, DECISION)
    e.reconcile()
    assert NV in e.book["pending"] and not e.can_enter()
    assert len(api.sent) == len(api.stops) == 1


def test_short_query_keeps_uncertainty_and_protects_observed_position(sim, monkeypatch):
    e, api, now = sim
    market = api.market

    def minimal(*args, **kwargs):
        ack = market(*args, **kwargs)
        api.ack[ack["clientOrderId"]] = {}
        return {}

    monkeypatch.setattr(api, "market", minimal)
    e.decide(NV, DECISION)
    assert NV in e.issues and NV in e.book["pending"]
    now[0] += 65000
    e.reconcile()
    assert NV in e.book["review"] and not e.can_enter()
    assert len(api.sent) == len(api.stops) == 1


def test_data_failure_retries_survives_restart_and_never_chases_late_signal(sim, monkeypatch):
    e, api, now = sim
    calls = []

    def failed(*args):
        calls.append(1)
        raise ValueError("private response must not be logged")

    monkeypatch.setattr(engine, "stocks", failed)
    snap = e.step()
    assert snap["heartbeat"] == now[0] and not snap["issues"]
    fault = snap["signal_faults"][NV]
    assert fault["attempts"] == 1 and "private" not in str(fault)
    assert not api.sent and NV not in e.book["seen"]
    e = Engine(api, e.home, e.guard, e.halt)
    now[0] += 5000
    e.step()
    assert len(calls) == 1
    now[0] += 185000
    second = e.step()["signal_faults"][NV]
    assert second["attempts"] == 2 and second["retry_at"] == now[0] + STEP
    monkeypatch.setattr(engine, "stocks", lambda *args: {"NVDA": DECISION})
    now[0] += STEP
    assert not e.step()["signal_faults"]
    assert e.book["seen"][NV] == TS and not api.sent


def test_feed_failure_allows_protection_and_other_decisions(sim, monkeypatch):
    e, api, now = sim
    e.decide(NV, DECISION)
    api.stops.clear()
    ts = ms("2026-12-23 16:00")
    now[0] = ts + 3000

    def data(cache, anchor, s, when):
        if s == "BTC":
            raise TimeoutError()
        return dict(ts=when, side=1, distance=10, scale=1.0, close=100)

    monkeypatch.setattr(engine, "crypto", data)
    snapshot = e.step()
    assert set(snapshot["signal_faults"]) == {BTC}
    assert set(snapshot["positions"]) == {NV, "SOLUSDT"} and len(api.stops) == 2
    assert all(p["protected"] for p in snapshot["positions"].values())
    api.active[NV]["markPrice"] = "89"
    now[0] += 6000
    assert NV not in e.step()["positions"]
    assert api.sent[-1][0] == NV and api.sent[-1][3]


def test_feed_recovers_inside_window_exactly_once(sim, monkeypatch):
    e, api, now = sim
    responses = iter([None, {"NVDA": DECISION}])

    def fleeting(*args):
        result = next(responses)
        if result is None:
            raise ValueError()
        return result

    monkeypatch.setattr(engine, "stocks", fleeting)
    e.step()
    now[0] += 16_000
    assert not e.step()["signal_faults"]
    now[0] += 16_000
    e.step()
    assert len(api.sent) == len(api.stops) == 1


def test_persistent_bad_equity_feed_never_prevents_crypto_refresh(sim, monkeypatch):
    e, api, now = sim

    def bad(*args):
        raise ValueError("invalid adjusted price")

    monkeypatch.setattr(engine, "stocks", bad)
    monkeypatch.setattr(
        engine, "crypto", lambda cache, a, s, ts: dict(ts=ts, side=1, distance=10, scale=1.0, close=100)
    )
    for stamp in range(TS + 3000, TS + 10 * 3600_000, STEP):
        now[0] = stamp
        snap = e.step()
        assert snap["heartbeat"] == stamp and NV in snap["signal_faults"]
    assert set(api.active) == {BTC, "SOLUSDT"}
    assert len(api.sent) == 2 and len(api.stops) == 2
    assert e.book["seen"][BTC] == ms("2026-12-24 00:00")
