"""Verify the original paper ledger offline before the reviewed daily data adapter upgrade.

No Demo credentials or orders. Stop the reference worker and make a separate backup first.
Only the fingerprint on the current projection may change. No historical decision is regenerated.
"""

from __future__ import annotations

import argparse
from pathlib import Path

from . import reference as ref
from .store import REF, exclusive, load, save

PREVIOUS = "86425b6d2b792462f7ca7ff5a3b976acd200f45c82db7b6da5238ea810cca545"
TARGET = "32329ea22e788266e0d2737aa95067e04af3d8a106ba41b1b871e44df3f72e81"


def inputs(cache, start, end):
    for ts in ref.stock_times(start, end):
        if not (cache / f"decision-{ts}.json").is_file():
            raise ValueError("missing recorded decision")
    markets = {n: ref.market(cache, n, start, end) for n in ref.TICKERS}
    signals, sizes = ref.schedule(cache, start, end)
    return markets, signals, sizes


def verify(root: Path, *, apply=False):
    path = root / "latest.json"
    prior, plan = load(path), load(root / "plan.json")
    if prior["fingerprint"] != PREVIOUS or ref.fingerprint() != TARGET:
        raise ValueError("not the reviewed source transition")
    start, end = plan["anchor"], prior["through"]
    if (
        plan["mode"] != "virtual_only"
        or plan["plan"] != "growth_half"
        or plan["assets"] != list(ref.TICKERS)
        or start % ref.STEP
        or end <= start
        or end % ref.STEP
    ):
        raise ValueError("unexpected plan or interval")
    markets, signals, sizes = inputs(root / "market", start, end)
    snapshots = sorted(root.glob("day-*.json"))
    if not snapshots or load(root / f"day-{end // ref.DAY}.json") != prior:
        raise ValueError("inconsistent last daily snapshot")
    for source in [*snapshots, path]:
        expected = load(source)
        through = expected["through"]
        if not start < through <= end or through % ref.STEP:
            raise ValueError("invalid historical boundary")
        if source != path and source.name != f"day-{through // ref.DAY}.json":
            raise ValueError("wrong daily snapshot")
        replay = ref.evaluate(plan, markets, signals, sizes, through)
        if replay != {**expected, "fingerprint": TARGET} or expected["fingerprint"] != PREVIOUS:
            raise ValueError(f"replay discrepancy: {source.name}")
    if apply:
        archive = root / f"prior-{PREVIOUS[:16]}-{end}.json"
        if archive.exists() and load(archive) != prior:
            raise ValueError("unexpected recovery archive")
        if load(path) != prior or load(root / "plan.json") != plan:
            raise ValueError("reference changed during verification")
        if not archive.exists():
            save(archive, prior)
        save(path, {**prior, "fingerprint": TARGET}, public=True)
    print("verified snapshots", len(snapshots) + 1, "through", end, "applied", apply)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    with exclusive(REF / "shadow.lock"):
        verify(REF, apply=args.apply)


if __name__ == "__main__":
    main()
