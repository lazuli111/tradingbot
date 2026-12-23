"""Frozen research plans must be reproducible and isolated from real orders."""
from pathlib import Path

import pytest

from experiments.ai_usdt import DAY, STEP, ms
from tools import ai_shadow as shadow

ANCHOR = ms("2026-12-12 15:25")


def test_init_only_next_boundary_and_no_overwrite(tmp_path):
    shadow.initialize(tmp_path, ANCHOR-1)
    meta = shadow.read_json(tmp_path / "plan.json")
    assert meta["anchor"] == ANCHOR
    assert len(meta["plan"]["variants"]) == 6
    with pytest.raises(FileExistsError):
        shadow.initialize(tmp_path, ANCHOR+DAY)
    assert shadow.read_json(tmp_path / "plan.json") == meta


def test_no_bars_or_source_hash_mismatch_never_download(tmp_path, monkeypatch):
    monkeypatch.setattr(shadow, "prices", lambda *a: pytest.fail("no market request expected"))
    shadow.initialize(tmp_path, ANCHOR-1)
    shadow.update(tmp_path, ANCHOR+STEP+29999)
    assert not (tmp_path / "latest.json").exists()
    monkeypatch.setattr(shadow, "source_hash", lambda: "modified")
    with pytest.raises(ValueError, match="rules changed"):
        shadow.update(tmp_path, ANCHOR+DAY)


def test_past_virtual_book_changes_cannot_replace_latest(tmp_path, monkeypatch):
    shadow.initialize(tmp_path, ANCHOR-1)
    shadow.write_json(tmp_path / "latest.json", dict(through_utc=shadow.stamp(ANCHOR+STEP), equity=1300))
    latest = (tmp_path / "latest.json").read_bytes()
    monkeypatch.setattr(shadow, "prices", lambda *a: ({}, {}))
    monkeypatch.setattr(shadow, "calculate", lambda *a: dict(equity=1000))
    with pytest.raises(ValueError, match="revised"):
        shadow.update(tmp_path, ANCHOR+DAY)
    assert (tmp_path / "latest.json").read_bytes() == latest


def test_unsupported_private_routes_frozen_out():
    for name in ("order", "account", "positionRisk", "openOrders", "leverage",
                 "https://example.com", "../order", "algoOrder"):
        with pytest.raises(ValueError, match="unknown public"):
            shadow.public(name)


def test_cache_appends_only_completed_contiguous_bars(tmp_path, monkeypatch):
    path = Path(tmp_path) / "bars.json"
    def ok(endpoint, **kw):
        return [[t, "10", "10", "10", "10", "5"] for t in
                range(kw["startTime"], kw["endTime"]+1, STEP)]
    monkeypatch.setattr(shadow.time, "sleep", lambda x: None)
    monkeypatch.setattr(shadow, "public", ok)
    shadow.bars(path, "NVDA", "klines", ANCHOR, ANCHOR+2*STEP, STEP)
    shadow.bars(path, "NVDA", "klines", ANCHOR, ANCHOR+4*STEP, STEP)
    assert len(shadow.read_json(path)) == 4
    monkeypatch.setattr(shadow, "public", lambda *a, **kw: [])
    with pytest.raises(ValueError, match="missing"):
        shadow.bars(path, "NVDA", "klines", ANCHOR, ANCHOR+5*STEP, STEP)
    assert len(shadow.read_json(path)) == 4


def test_empty_weekend_book_numeric_values_are_json_serializable(tmp_path):
    from test_ai_usdt import flat, prices
    m = {name: flat(1) for name in shadow.TICKERS}
    daily = {name: prices() for name in ("NVDA", "SNDK", "SOXX")}
    data = shadow.calculate(m, daily, ANCHOR, ANCHOR+STEP)
    assert len(data["books"]) == 6
    assert all(r["equity"] == 1300 and not r["virtual_open"] for r in data["books"])
    shadow.write_json(tmp_path/"empty.json", data)
    assert shadow.read_json(tmp_path/"empty.json") == data
