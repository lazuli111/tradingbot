"""Produce a deterministic source-only release, without .env or a trading ledger."""

import argparse
import hashlib
import io
from pathlib import Path
import tarfile

ROOT = Path(__file__).resolve().parents[1]
BASE = [
    "bot/__init__.py",
    "bot/indicators.py",
    "bot/order_limits.py",
    "bot/halt.py",
    "bot/strategies/__init__.py",
    "bot/strategies/base.py",
    "bot/strategies/ma_cross.py",
    "bot/strategies/donchian.py",
    "tools/ai_shadow.py",
    "tools/dashboard.py",
    "tools/dashboard.html",
    "experiments/ai_usdt.py",
    "experiments/annual_windows.py",
    "experiments/equity_sessions.py",
    "experiments/semiconductor_study.py",
    "experiments/regime_study.py",
]


def package(target):
    files = BASE + [f.relative_to(ROOT).as_posix() for f in (ROOT / "growth").glob("*.py")]
    files += [f.relative_to(ROOT).as_posix() for f in (ROOT / "deploy" / "growth").glob("*.conf")]
    files += [f.relative_to(ROOT).as_posix() for f in (ROOT / "deploy" / "growth").glob("*.service")]
    contents = {}
    for path in sorted(files):
        f = ROOT / path
        if f.is_symlink() or f.resolve() != f.absolute():
            raise ValueError("refuse linked source")
        data = f.read_bytes().replace(b"\r\n", b"\n")
        if any(
            marker in data
            for marker in (
                b"BEGIN OPENSSH PRIVATE",
                b"BEGIN PRIVATE KEY",
                b"BINANCE_API_SECRET=",
                b"BINANCE_API_KEY=",
            )
        ):
            raise ValueError("unexpected secret marker")
        contents[path] = data
    manifest = "".join(f"{hashlib.sha256(v).hexdigest()}  {k}\n" for k, v in contents.items()).encode()
    contents["SHA256SUMS"] = manifest
    target.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(target, "w", format=tarfile.USTAR_FORMAT) as tar:
        for path, data in contents.items():
            meta = tarfile.TarInfo(path)
            meta.mode, meta.size = 0o644, len(data)
            tar.addfile(meta, io.BytesIO(data))
    print(hashlib.sha256(target.read_bytes()).hexdigest())


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("target", type=Path)
    package(parser.parse_args().target)
