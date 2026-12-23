"""Refuse to send Binance credentials to a production API from a demo process."""
from urllib.parse import urlsplit


def require_demo_endpoints(ex, *, perp: bool) -> None:
    if not getattr(ex, "id", "").startswith("binance"):
        return
    api = ex.urls["api"]
    expected = "fapiPrivate" if perp else "private"
    if expected not in api:
        raise RuntimeError("缺少 Binance Demo 私有接口")
    for name, raw in api.items():
        url = urlsplit(raw)
        host = ("demo-fapi.binance.com" if name.startswith("fapi") else
                "demo-dapi.binance.com" if name.startswith("dapi") else "demo-api.binance.com")
        if url.scheme != "https" or url.netloc != host:
            raise RuntimeError(f"拒绝使用未验证的 Binance Demo 接口 {name}")
