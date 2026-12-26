"""The reviewed reference upgrade must never mutate plans, fills or old daily checkpoints."""

import pytest

from experiments.ai_usdt import DAY, STEP, ms
from growth import reference, upgrade
from growth.store import load, save

TS = ms("2026-12-23 14:35")


@pytest.fixture
def archive(tmp_path, monkeypatch):
    from test_ai_usdt import flat

    plan = dict(
        anchor=TS, capital=1200, mode="virtual_only", plan="growth_half", assets=list(reference.TICKERS)
    )
    markets = {s: flat(3) for s in reference.TICKERS}
    signals = {TS: {"NVDA": ("NVDA", 1, 0.1), "SNDK": ("SNDK", -1, 0.1)}}
    inputs = markets, signals, {TS: 0.5}
    monkeypatch.setattr(upgrade, "inputs", lambda *args: inputs)
    monkeypatch.setattr(upgrade, "TARGET", reference.fingerprint())
    save(tmp_path / "plan.json", plan)
    past = reference.evaluate(plan, *inputs, TS + 2 * STEP)
    past["fingerprint"] = upgrade.PREVIOUS
    for f in ("latest.json", f"day-{TS // DAY}.json"):
        save(tmp_path / f, past)
    return tmp_path


def test_offline_comparison_before_updating_fingerprint_only(archive):
    before = {p: p.read_bytes() for p in archive.glob("*.json")}
    old = load(archive / "latest.json")
    upgrade.verify(archive)
    assert before == {p: p.read_bytes() for p in archive.glob("*.json")}
    upgrade.verify(archive, apply=True)
    for p, body in before.items():
        if p.name != "latest.json":
            assert p.read_bytes() == body
    assert load(archive / "latest.json") == {**old, "fingerprint": reference.fingerprint()}
    assert load(next(archive.glob("prior-*.json"))) == old
    with pytest.raises(ValueError, match="reviewed"):
        upgrade.verify(archive, apply=True)


@pytest.mark.parametrize("field", ["plan", "equity", "open", "fingerprint", "through"])
def test_unexpected_history_stays_untouched(archive, field):
    old = load(archive / "latest.json")
    old[field] = {"plan": "invalid", "open": [], "equity": 1, "fingerprint": "wrong", "through": TS}[field]
    for p in [archive / "latest.json", archive / f"day-{TS // DAY}.json"]:
        save(p, old)
    with pytest.raises(ValueError):
        upgrade.verify(archive, apply=True)
    assert load(archive / "latest.json") == old
    assert not list(archive.glob("prior-*"))


def test_missing_original_decision_never_fetches_replacement_data(tmp_path, monkeypatch):
    monkeypatch.setattr(reference, "market", lambda *a: pytest.fail("no fetch or replay"))
    with pytest.raises(ValueError, match="missing recorded"):
        upgrade.inputs(tmp_path, TS, TS + STEP)
