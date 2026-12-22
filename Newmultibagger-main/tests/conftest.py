from __future__ import annotations

# Skip DuckDB sqlite_scanner download in CI/sandboxed environments.
# Must be set before db.db_core is imported (which happens when main.py is imported).
import os as _os

import pytest

_os.environ.setdefault("DUCKDB_SKIP_SQLITE_EXT", "1")
_os.environ.setdefault("SOVEREIGN_TESTING", "1")  # skip lifespan background tasks (ML bootstrap, pub/sub, webhook retry)
_os.environ.setdefault("INTEL_CACHE_DISABLED", "true")  # no shared on-disk intel cache between tests


@pytest.fixture(autouse=True)
def offline_scoring_inputs(request, monkeypatch):
    """Keep scoring regressions deterministic without replacing imported modules."""
    if request.node.get_closest_marker("live"):
        return
    from modules.scoring import adjustments, factors

    monkeypatch.setattr(adjustments, "calculate_promoter_score", lambda _symbol: {
        "is_disqualified": False, "score_adjustment": 0,
    })
    monkeypatch.setattr(adjustments, "get_estimate_data", lambda _symbol: {
        "momentum": {"is_disqualified": False, "score_cap": None, "score_adjustment": 0},
    })
    monkeypatch.setattr(factors.news_engine, "get_alpha_signal", lambda _symbol: {
        "sentiment_score": 0.0, "alignment": "Neutral", "headline_count": 0, "sentiment_summary": "",
    })


@pytest.fixture(autouse=True)
def bypass_api_key_dependency_for_route_tests(request):
    """
    Most route tests exercise endpoint behavior, not authentication. Keep the
    dedicated auth test on the real dependency and bypass the global app guard
    elsewhere so local .env values do not make the suite order-dependent.
    """
    if request.node.name == "test_global_api_key_enforcement":
        yield
        return

    try:
        import main
        import modules.dependencies as deps
    except Exception:
        yield
        return

    # Override both dependency locations — auth was refactored but both
    # paths must be patched to handle direct and global app-level deps.
    import modules.auth as _auth
    main.app.dependency_overrides[deps.get_api_key]  = lambda: "test-api-key"
    main.app.dependency_overrides[_auth.get_api_key] = lambda: "test-api-key"
    try:
        yield
    finally:
        main.app.dependency_overrides.pop(deps.get_api_key,  None)
        main.app.dependency_overrides.pop(_auth.get_api_key, None)


@pytest.fixture(autouse=True)
def patch_duckdb_for_tests(monkeypatch):
    """Prevent DuckDB sqlite_scanner download and reset the connection per test.

    Resetting _duck_local between tests prevents stale in-memory schema from
    one test leaking into the next (isolation fix for test_price_fundamentals_api,
    test_regime_api, test_runtime_hardening order-sensitivity failures).
    """
    try:
        import duckdb

        import db.db_core as _db_core

        # Reset any leftover connection from a prior test
        _db_core._duck_local.conn = None

        def _safe_duckdb():
            conn = getattr(_db_core._duck_local, "conn", None)
            if conn is not None:
                try:
                    conn.execute("SELECT 1").fetchone()
                    return conn
                except Exception:
                    pass
            conn = duckdb.connect(":memory:")
            _db_core._duck_local.conn = conn
            return conn

        monkeypatch.setattr(_db_core, "get_duckdb_connection", _safe_duckdb)
    except Exception:
        pass
    yield
    # Tear down: close the per-test DuckDB connection
    try:
        import db.db_core as _db_core
        conn = getattr(_db_core._duck_local, "conn", None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        _db_core._duck_local.conn = None
    except Exception:
        pass
