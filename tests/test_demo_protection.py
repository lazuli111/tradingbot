import json
import sqlite3

import pytest

from tools import demo_protection as check


SYMBOL = "BTCUSDT"
RULE = {"status": "TRADING", "contractType": "PERPETUAL",
        "filters": [{"filterType": "PRICE_FILTER", "minPrice": "1", "maxPrice": "100000", "tickSize": "0.10"}]}
LONG = {"positionSide": "BOTH", "symbol": SYMBOL, "positionAmt": ".003", "markPrice": "50000", "entryPrice": "49000"}
POS = {"qty": .003, "side": 1, "entry": 49000, "stop": 47500.009}


def test_stop_draft_direction_precision_and_close_all():
    long = check.draft(LONG, POS, RULE)
    assert long["triggerPrice"] == "47500.10" and long["side"] == "SELL"
    assert long["closePosition"] == "true" and long["workingType"] == "MARK_PRICE"
    assert not {"quantity", "reduceOnly"} & long.keys()
    short = check.draft(dict(LONG, positionAmt="-.003"), dict(POS, side=-1, stop=50100.019), RULE)
    assert short["triggerPrice"] == "50100.00" and short["side"] == "BUY"


@pytest.mark.parametrize("changes", [{"qty": .002}, {"entry": 49100}, {"stop": None}, {"side": -1},
                                     {"stop": 50030}, {"stop": 49999.99}])
def test_stale_or_unusable_stop_rejected(changes):
    with pytest.raises(ValueError):
        check.draft(LONG, {**POS, **changes}, RULE)


def test_audit_requires_exactly_one_compatible_order_and_detects_orphans():
    def status(orders, live=True):
        return check.audit({SYMBOL: POS}, [LONG] if live else [], {SYMBOL: RULE}, orders)[0]["status"]

    order = dict(symbol=SYMBOL, algoStatus="NEW", orderType="STOP_MARKET", side="SELL", closePosition=True,
                 triggerPrice="47500.1", positionSide="BOTH", workingType="MARK_PRICE", priceProtect=False)
    assert status([]) == "missing"
    assert status([order]) == "matches"
    assert status([order, order]) == "review"
    assert status([dict(order, priceProtect=True)]) == "review"
    assert status([dict(order, triggerPrice="47400")]) == "review"
    assert status([order], False) == "position_mismatch_or_orphan"


def test_demo_check_is_get_only_and_rejects_unexpected_endpoints(monkeypatch):
    requests = []

    class Connection:
        def __init__(self, host, timeout):
            assert host == "demo-fapi.binance.com"

        def request(self, method, path, headers):
            assert method == "GET" and path.startswith("/fapi/v1/openAlgoOrders?")
            assert "signature=" in path and "fake-secret" not in path
            requests.append(path)

        def getresponse(self):
            class Response:
                status = 200

                def read(self):
                    return b"[]"
            return Response()

        def close(self):
            pass

    monkeypatch.setattr(check.http.client, "HTTPSConnection", Connection)
    env = dict(BINANCE_API_KEY="example", BINANCE_API_SECRET="fake-secret")
    assert check.get("/fapi/v1/openAlgoOrders", env) == []
    with pytest.raises(ValueError):
        check.get("/fapi/v1/algoOrder", env)
    assert len(requests) == 1


def test_read_only_ledger(tmp_path):
    path = tmp_path / "state.db"
    with pytest.raises(sqlite3.OperationalError):
        check.ledger(path, "USDT")
    assert not path.exists()
    db = sqlite3.connect(path)
    db.execute("create table state (run text, data text)")
    db.execute("insert into state values (?,?)", ("testnet:binance:perp:BTC/USDT:USDT:4h:ma_cross",
                                                json.dumps({"trader": {"broker": {"position": POS}}})))
    db.commit()
    db.close()
    old = path.read_bytes()
    assert check.ledger(path, "USDT") == {SYMBOL: POS}
    assert old == path.read_bytes()
