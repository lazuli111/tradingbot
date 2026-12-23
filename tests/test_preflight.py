"""Offline regressions for constraints seen in the Binance Demo forward run."""
import json
from datetime import datetime, timezone

import ccxt
import pytest

from bot.broker import Fill
from bot.broker.ccxt_broker import CcxtBroker
from bot.config import Config
from bot.demo import require_demo_endpoints
from bot.halt import entry_block
from bot.order_limits import MarketLimits
from test_order_sync import FakeExchange, SYMBOL, make_runner
from tools.market_preflight import assess


def btc_rules():
    return {"symbol": "BTCUSDT", "status": "TRADING", "contractType": "PERPETUAL", "filters": [
        {"filterType": "LOT_SIZE", "minQty": "0.001", "maxQty": "1000", "stepSize": "0.001"},
        {"filterType": "MARKET_LOT_SIZE", "minQty": "0.001", "maxQty": "120", "stepSize": "0.001"},
        {"filterType": "MIN_NOTIONAL", "notional": "50"}]}


def binance_demo(ex):
    ex.id = "binance"
    ex.urls = {"api": {"fapiPrivate": "https://demo-fapi.binance.com/fapi/v1"}}
    original = ex.market(SYMBOL)
    original["info"] = btc_rules()
    original["limits"]["cost"] = {"min": 50}
    ex.market = lambda symbol: original
    ex.fetch_mark_price = lambda symbol: {"info": {"markPrice": "47610.30"}}
    return CcxtBroker(ex, SYMBOL, is_perp=True, leverage=1, testnet=True)


def test_never_round_up_above_risk_budget():
    rules = MarketLimits.from_binance(btc_rules())
    assert rules.smallest(47610.3) == .002
    assert rules.entry(.00199999, 47610.3) == 0
    assert rules.entry(.0021, 47610.3) == .002
    assert rules.entry(.001, 50000) == .001
    assert rules.entry(.001, 49999.9999) == 0
    assert rules.entry(150, 50000) == 120
    with pytest.raises(ValueError):
        rules.entry(1, float("nan"))


def test_two_distinct_lots_both_apply():
    data = btc_rules()
    data["filters"][1]["stepSize"] = "0.0025"
    rules = MarketLimits.from_binance(data)
    assert rules.step == .005
    assert rules.entry(.0049, 50000) == 0
    assert rules.entry(.0099, 50000) == .005


def test_preflight_uses_only_closed_bars():
    cfg = Config(market="perp", timeframe="4h")
    cfg.live.equity_fraction = .5
    bars = [[i * 14400000, 47000, 47500, 46500, 47000, 1, (i+1)*14400000-1] for i in range(100)]
    bars[-1][2] = 1000000
    row = assess(cfg, 500, btc_rules(), 47610, bars, bars[-1][0] + 10)
    assert row["budget"] == 2.5 and row["planned_qty"] == .00125
    assert not row["fits"] and row["smallest_stop_risk"] == 4
    with pytest.raises(ValueError):
        assess(cfg, 500, btc_rules(), 47610, bars, bars[-1][0] + 50000000)


def test_public_equity_sizing_does_not_allow_unrelated_contracts():
    cfg = Config(market="perp", timeframe="4h")
    bars = [[i*14400000, 120, 122, 118, 120, 1, (i+1)*14400000-1] for i in range(100)]
    info = dict(btc_rules(), contractType="TRADIFI_PERPETUAL", symbol="NVDAUSDT",
                marginAsset="USDT", underlyingType="EQUITY")
    assert assess(cfg, 1300, info, 120, bars, bars[-1][6]+1)["contract_type"] == "TRADIFI_PERPETUAL"
    for change in ({"status": "PENDING_TRADING"}, {"underlyingType": "COMMODITY"},
                   {"marginAsset": "USDC"}, {"contractType": "CURRENT_QUARTER"}):
        with pytest.raises(ValueError):
            assess(cfg, 1300, dict(info, **change), 120, bars, bars[-1][6]+1)


def test_market_notional_uses_mark_and_only_blocks_opens():
    ex = FakeExchange(last=51000)
    broker = binance_demo(ex)
    assert broker.open(1, .0012, 51000, 1, "signal") is None
    assert not ex.orders
    assert broker.open(1, .0022, 51000, 2, "signal").qty == .002
    ex.pos = .001
    broker.sync_position()
    ex.fetch_mark_price = lambda symbol: pytest.fail("close must not depend on mark lookup")
    assert broker.close(47000, 3, "stop_loss").qty == .001
    assert ex.orders[-1]["params"] == {"reduceOnly": True}


def test_flip_waits_for_residual_close(monkeypatch, tmp_path):
    ex = FakeExchange(pos=.01, entry=101)
    runner, _, _ = make_runner(monkeypatch, tmp_path, ex)
    trader = runner.trader
    broker = trader.broker._inner
    broker.position.stop, broker.position.entry_fee = 90, .01
    closed = Fill(1, "sell", .004, 100, .001, "signal")
    monkeypatch.setattr(broker, "_send", lambda *args, **kwargs: closed)
    trader.last_signal = 1
    trader._execute(-1, 2, 1, 100)
    assert not ex.orders and trader.last_signal == 1
    assert broker.position.qty == pytest.approx(.006)
    assert broker.position.stop == 90 and broker.position.entry_fee == pytest.approx(.006)
    assert closed.pnl == pytest.approx(-.009)
    assert broker.stats.closed_trades[-1]["qty"] == .004


def test_binance_equity_includes_all_positions_once():
    ex = FakeExchange(pos=-.01, entry=50000)
    broker = binance_demo(ex)
    ex.fetch_balance = lambda: {"USDT": {"total": 1010}, "info": {"assets": [
        {"asset": "USDC", "marginBalance": "9999"},
        {"asset": "USDT", "walletBalance": "1000", "marginBalance": "1010"}]}}
    assert broker.equity(49000) == 1010
    ex.fetch_balance = lambda: {"USDT": {"total": 1010}}
    with pytest.raises(ValueError):
        broker.equity(49000)


def test_exchange_side_close_detected_between_bars(monkeypatch, tmp_path):
    ex = FakeExchange(pos=-.01, entry=110)
    runner, _, _ = make_runner(monkeypatch, tmp_path, ex)
    ex.pos = 0
    runner._reconciled_at -= 121
    assert not runner.poll()
    assert runner.trader.broker.position is None
    assert len(runner.storage.fills()) == 1
    assert "reconcile" in runner.storage.fills()[0][-1]
    assert not ex.orders


def test_guard_heartbeat_requires_right_asset_valid_peak_and_recent_success(monkeypatch, tmp_path):
    flag, guard = tmp_path / "HALT", tmp_path / "state.json"
    now = 1_797_070_000
    monkeypatch.setattr("bot.halt.time.time", lambda: now)
    check = lambda: entry_block(flag, guard, 720, "USDT")
    assert check()
    guard.write_text("{")
    assert check()
    state = {"asset": "USDT", "halted": False, "peak": 1010}
    for age, blocked in [(-1, True), (719, False), (720, False), (721, True), (0, False)]:
        state["updated"] = datetime.fromtimestamp(now - age, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        guard.write_text(json.dumps(state))
        assert bool(check()) == blocked
    for changed in ({"peak": 0}, {"asset": "USDC"}, {"halted": True}, {"updated": None}):
        guard.write_text(json.dumps({**state, **changed}))
        assert check()
    flag.write_text("manual")
    assert check() == "manual"


def test_real_money_is_still_disabled():
    with pytest.raises(NotImplementedError):
        CcxtBroker(FakeExchange(), SYMBOL, is_perp=True, leverage=1, testnet=False)
    exchange = ccxt.binance()
    with pytest.raises(RuntimeError):
        CcxtBroker(exchange, SYMBOL, is_perp=True, leverage=1, testnet=True)
    exchange.enable_demo_trading(True)
    require_demo_endpoints(exchange, perp=True)
    exchange.urls["api"]["fapiPrivateV3"] = "https://demo-fapi.binance.com.example.com/fapi/v3"
    with pytest.raises(RuntimeError):
        require_demo_endpoints(exchange, perp=True)


def test_exchange_side_reversal_keeps_new_protected_position(monkeypatch, tmp_path):
    ex = FakeExchange(pos=-.01, entry=110)
    runner, _, _ = make_runner(monkeypatch, tmp_path, ex)
    broker = runner.trader.broker._inner
    broker.position.stop = 120.
    ex.pos, ex.entry = .005, 105.
    runner.trader.last_atr = 2.
    runner.trader.reconcile(ts=8, price=105.)
    assert broker.position.side == 1 and broker.position.qty == pytest.approx(.005)
    assert broker.position.stop == pytest.approx(105. - runner.trader.risk.cfg.stop_atr_mult * 2.)
    assert len(broker.stats.closed_trades) == 1 and broker.stats.closed_trades[0]["pnl"] is None
    runner.trader.reconcile(ts=9, price=105.)
    assert len(broker.stats.closed_trades) == 1 and not ex.orders


def test_partial_adl_reconciles_exact_remainder_and_unknown_pnl():
    ex = FakeExchange(pos=-.01, entry=110)
    broker = CcxtBroker(ex, SYMBOL, is_perp=True, leverage=1, testnet=True)
    broker.position.stop = 121
    broker.position.entry_fee, broker.position.funding = .5, -.1
    broker.position.opened_at = 123
    ex.pos = -.006
    f = broker.reconcile(109, ts=10_000)
    assert f.side == "buy" and f.qty == pytest.approx(.004)
    assert f.pnl is None and "reconcile_partial" in f.reason
    assert broker.position.side == -1 and broker.position.qty == pytest.approx(.006)
    assert broker.position.stop == 121 and broker.position.opened_at == 123
    assert broker.position.entry_fee == pytest.approx(.3)
    assert broker.position.funding == pytest.approx(-.06)
    assert broker.stats.closed_trades[0]["fees"] == pytest.approx(.2)
    assert broker.stats.closed_trades[0]["funding"] == pytest.approx(-.04)
    assert broker.reconcile(109, ts=11_000) is None and not ex.orders


def test_unexpected_multiple_remote_sides_do_not_overwrite_position():
    ex = FakeExchange(pos=.01, entry=110)
    broker = CcxtBroker(ex, SYMBOL, is_perp=True, leverage=1, testnet=True)
    rows = ex.fetch_positions([SYMBOL])
    ex.fetch_positions = lambda symbols: [rows[0], dict(rows[0], side="short")]
    with pytest.raises(ValueError, match="单仓策略"):
        broker.reconcile(100, 1)
    assert broker.position.side == 1 and not ex.orders
