from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from modules.data_service import DataManager  # noqa: E402


class FakeCache:
    def __init__(self):
        self.values = {}

    def get(self, key: str):
        return self.values.get(key)

    def get_expired(self, key: str):
        return None

    def set(self, key: str, value):
        self.values[key] = value


class FakeProvider:
    available = True
    cooldown_until = 0

    def __init__(self, name: str, payload=None, exc: Exception | None = None):
        self.name = name
        self.payload = payload
        self.exc = exc
        self.calls = 0

    async def safe_fetch(self, symbol: str):
        self.calls += 1
        if self.exc is not None:
            raise self.exc
        return dict(self.payload)


def complete_payload(symbol: str, source: str):
    return {
        "symbol": symbol,
        "source": source,
        "price": 2450.0,
        "info": {
            "symbol": symbol,
            "marketCap": 10_000_000_000,
            "sector": "Technology",
            "trailingPE": 24.5,
            "returnOnEquity": 0.22,
        },
    }


@pytest.fixture
async def manager():
    dm = DataManager(max_concurrency=1)
    dm.cache = FakeCache()
    try:
        yield dm
    finally:
        await dm.close()


@pytest.mark.asyncio
async def test_fetch_fundamentals_first_provider_success(manager):
    primary = FakeProvider("pnsea", complete_payload("RELIANCE.NS", "pnsea"))
    fallback = FakeProvider("yfinance", complete_payload("RELIANCE.NS", "yfinance"))
    manager.providers = [primary, fallback]

    data = await manager.async_fetch_fundamentals("RELIANCE.NS")

    assert data["symbol"] == "RELIANCE.NS"
    assert data["source"] == "pnsea"
    assert data["data_freshness"] == "live"
    assert primary.calls == 1
    assert fallback.calls == 0


@pytest.mark.asyncio
async def test_legacy_screener_cache_is_refreshed_for_quarterly_evidence(manager):
    symbol = "RELIANCE.NS"
    manager.cache.set(f"fund_{symbol}", complete_payload(symbol, "screener_in"))
    from modules.adapters.screener_in import QUARTERLY_SCHEMA_VERSION

    updated = {**complete_payload(symbol, "screener_in"), "_quarterly_schema_version": QUARTERLY_SCHEMA_VERSION, "Qtr_OPM%": 20}
    primary = FakeProvider("screener_in", updated)
    manager.providers = [primary]

    first = await manager.async_fetch_fundamentals(symbol)
    second = await manager.async_fetch_fundamentals(symbol)

    assert first["Qtr_OPM%"] == second["Qtr_OPM%"] == 20
    assert primary.calls == 1


@pytest.mark.asyncio
async def test_fetch_fundamentals_falls_back_after_provider_failure(manager):
    failing = FakeProvider("pnsea", exc=TimeoutError("provider timeout"))
    fallback = FakeProvider("nsepython", complete_payload("RELIANCE.NS", "nsepython"))
    manager.providers = [failing, fallback]

    data = await manager.async_fetch_fundamentals("RELIANCE.NS")

    assert data["source"] == "nsepython"
    assert failing.calls == 1
    assert fallback.calls == 1


@pytest.mark.asyncio
async def test_fetch_fundamentals_returns_error_when_all_providers_fail(manager):
    manager.providers = [
        FakeProvider("pnsea", exc=RuntimeError("fail")),
        FakeProvider("nsepython", exc=RuntimeError("fail")),
        FakeProvider("yfinance", exc=RuntimeError("fail")),
    ]

    data = await manager.async_fetch_fundamentals("RELIANCE.NS")

    assert data["symbol"] == "RELIANCE.NS"
    assert data["error"] == "All providers failed"
    assert data["source"] == "fallback_failed"


@pytest.mark.asyncio
async def test_history_resolves_bse_quote_id_without_changing_exchange(monkeypatch):
    import pandas as pd

    from modules import symbol_utils
    from modules.adapters import bhavcopy_history
    from modules.data_layer import data_service

    symbols = []

    class Quotes:
        def __init__(self, symbol):
            symbols.append(symbol)

        def history(self, period):
            return pd.DataFrame({"Close": [100, 102]})

    monkeypatch.setattr(symbol_utils, "BSE_QUOTE_SYMBOLS", {"500123.BO": "CHECK.BO"})
    monkeypatch.setattr(bhavcopy_history, "get_history", lambda *args: pd.DataFrame())
    monkeypatch.setattr(data_service.yf, "Ticker", Quotes)
    async with DataManager(max_concurrency=1) as manager:
        assert not (await manager.async_fetch_history("500123.BO")).empty
        assert not (await manager.async_fetch_history("CHECK.NS")).empty
    assert symbols == ["CHECK.BO", "CHECK.NS"]
