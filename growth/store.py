"""Crash-safe local snapshots and a single writer per service."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile

ROOT = Path("/opt/tradingbot")
DATA = ROOT / "data"
HOME = DATA / "growth"
REF = DATA / "growth_ref"
GUARD = DATA / "portfolio_guard.json"
HALT = DATA / "HALT"


def save(path, value, *, public=False):
    path = Path(path)
    payload = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    with NamedTemporaryFile("w", dir=path.parent, encoding="utf-8", delete=False) as f:
        f.write(payload + "\n")
        f.flush()
        os.fsync(f.fileno())
    tmp = Path(f.name)
    if public:
        tmp.chmod(0o644)
    tmp.replace(path)
    if os.name == "posix":
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def load(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def exclusive(path):
    import fcntl

    f = Path(path).open("a")
    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return f


def utc():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def event(kind, **details):
    print(utc(), kind, json.dumps(details, ensure_ascii=False, allow_nan=False), flush=True)
