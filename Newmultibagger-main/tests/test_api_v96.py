import sys
from pathlib import Path

from fastapi.testclient import TestClient

# Add root to sys.path
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from main import app  # noqa: E402

client = TestClient(app)


def test_api_v96_health():
    """Verify that /api/health is online and returns actual timestamp metadata."""
    response = client.get("/api/health")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "ok"
    assert "timestamp" in data
    assert "latency_reference" in data


def test_api_v96_momentum_accel_sync(monkeypatch):
    """Verify that /api/regime_status includes the momentum_accel field for terminal sync."""
    from app_routes import regime as route

    class Provider:
        def get_market_regime(self):
            return {"regime": "BULL", "momentum_accel": 1.25}

    monkeypatch.setattr(route.market_data_module, "MarketDataProvider", Provider)
    monkeypatch.setattr(route.config, "FORCED_REGIME", None)
    route.regime_cache.invalidate()
    try:
        response = client.get("/api/regime_status")
    finally:
        route.regime_cache.invalidate()
    assert response.status_code == 200
    data = response.json()
    assert data["regime"] == "BULL"
    assert data["momentum_accel"] == 1.25
    assert data["stale"] is False
