"""Exercise the scan API, cache and distributed completion contract."""

import asyncio
import sqlite3
import threading
import time
from contextlib import closing

import httpx
import pytest

from db import repository
from worker import jobs, scanning, task_bus
from worker.redis_cache import RedisCache


@pytest.fixture
def simulated_scan(tmp_path, monkeypatch):
    monkeypatch.setenv("TASK_JOBS_DB", str(tmp_path / "jobs.db"))
    monkeypatch.setenv("SOVEREIGN_TESTING", "1")
    monkeypatch.setenv("LOCAL_SCAN_CONCURRENCY", "2")
    monkeypatch.setattr(task_bus, "_MODE", "asyncio")
    stock_db = tmp_path / "stocks.db"
    monkeypatch.setattr(repository, "DB_NAME", str(stock_db))
    monkeypatch.setattr(scanning, "cache", RedisCache(use_redis=False))
    monkeypatch.setattr(scanning, "prepare_market_data", lambda: None)

    class FakeManager:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

    monkeypatch.setattr("modules.data_layer.data_service.DataManager", FakeManager)
    monkeypatch.setattr(scanning, "scan_plan", lambda regime=None: (["AAA.NS", "BBB.NS", "BAD.NS"], "BULL", "v-test"))

    from modules import scoring
    monkeypatch.setattr(scoring, "calculate_institutional_score", lambda stock, market_regime: {
        "total_score": 81 if market_regime == "BULL" else 50,
        "data_confidence": 90, "data_quality_flags": [], "factor_penalties": [],
    })
    return stock_db


async def _terminal(client, task_id):
    async def poll():
        while True:
            response = await client.get(f"/api/scan/{task_id}")
            assert response.status_code == 200
            job = response.json()
            if job["status"] not in jobs.ACTIVE_STATES:
                return job
            await asyncio.sleep(0.03)
    return await asyncio.wait_for(poll(), timeout=10)


@pytest.mark.asyncio
async def test_scan_route_persists_partial_results_and_tracks_duplicate(simulated_scan, monkeypatch):
    import pandas as pd
    import main

    repository.init_db()
    repository.save_multibaggers(pd.DataFrame([
        {"Symbol": "BAD.NS", "Price": 100, "Score": 70, "As_Of_Date": "2024-06-01"},
    ]))
    release = threading.Event()

    async def fetch(symbol, **kwargs):
        await asyncio.to_thread(release.wait, 5)
        if symbol == "BAD.NS":
            return {"_fetch_error": "provider offline"}
        return {"Symbol": symbol, "Price": 150, "Sector": "Tech", "As_Of_Date": "2024-06-01",
                "Avg_Volume_10D": 700_000, "Last_Price_Date": "2024-06-01", "History_Bars_1Y": 250,
                "Pledge_Pct": 0, "Pledge_Source": "nse_pledge_disclosure", "Pledge_Report_Date": "2024-03-31",
                "Pledge_Published_Date": "2024-04-21", "Price_History_Source": "nse_bhavcopy",
                "Quarter_End": "2024-03-31", "Quarterly_As_Of_Date": "2024-05-25", "Quarterly_Source": "screener_in",
                "Quarterly_Date_Estimated": False, "Qtr_Sales_YoY%": 15, "Qtr_OPM%": 22,
                "Qtr_OPM_Year_Ago%": 20, "Earnings_Velocity_YoY%": 30,
                "SMA_20": 145, "SMA_50": 140, "SMA_200": 120, "SMA_50_Change_20D%": 3,
                "Prior_High_20D": 149, "Prior_Low_5D": 142, "Volume_Ratio_20D": 1.7, "Previous_Close": 148}

    monkeypatch.setattr("scripts.internal.screener.get_stock_data", fetch)
    async with main.app.router.lifespan_context(main.app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test") as client:
            try:
                first = await client.post("/api/scan")
                assert first.status_code == 202, first.text
                task_id = first.json()["task_id"]
                duplicate = await client.post("/api/rescan-universe")
                assert duplicate.status_code == 202
                assert duplicate.json()["task_id"] == task_id
                status = (await client.get(f"/api/scan/{task_id}")).json()
                assert status["status"] in {"queued", "running"}
                assert (await client.get("/api/scan/unknown")).status_code == 404
            finally:
                release.set()
            job = await _terminal(client, task_id)
            assert job["status"] == "partial", job
            assert job["progress"]["processed"] == 3
            assert job["progress"]["failed"] == 1
            assert job["result"] == {"total": 3, "success": 2, "failed": 1, "persisted": 2, "regime": "BULL"}
    with closing(sqlite3.connect(simulated_scan)) as conn:
        assert conn.execute("SELECT symbol, score FROM multibaggers ORDER BY symbol").fetchall() == [
            ("AAA.NS", 81), ("BAD.NS", 70), ("BBB.NS", 81),
        ]
        assert conn.execute("SELECT COUNT(*) FROM fundamentals_pit").fetchone()[0] == 3
        assert conn.execute("SELECT avg_volume_10d, last_price_date, history_bars_1y FROM multibaggers WHERE symbol='AAA.NS'").fetchone() == (700_000, "2024-06-01", 250)
        assert conn.execute("SELECT quarter_end, quarterly_as_of_date, quarterly_sales_yoy, quarterly_operating_margin FROM multibaggers WHERE symbol='AAA.NS'").fetchone() == ("2024-03-31", "2024-05-25", 15, 22)
        assert conn.execute("SELECT report_date, quarterly_as_of_date, quarterly_sales_yoy, quarterly_operating_margin_year_ago FROM fundamentals_pit WHERE symbol='AAA.NS'").fetchone() == ("2024-03-31", "2024-05-25", 15, 20)
        assert conn.execute("SELECT sma_200, prior_high_20d, volume_ratio_20d FROM multibaggers WHERE symbol='AAA.NS'").fetchone() == (120, 149, 1.7)
        assert conn.execute("SELECT sma_200, prior_high_20d, volume_ratio_20d FROM fundamentals_pit WHERE symbol='AAA.NS'").fetchone() == (120, 149, 1.7)


@pytest.mark.asyncio
async def test_scan_without_lifespan_is_unavailable(simulated_scan):
    import main
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test") as client:
        response = await client.post("/api/rescan-universe")
        assert response.status_code == 503


@pytest.mark.asyncio
async def test_failed_persistence_marks_job_failed(simulated_scan, monkeypatch):
    import main

    async def fetch(symbol, **kwargs):
        return {"Symbol": symbol, "Price": 150, "As_Of_Date": "2024-06-01"}

    def save(*args, **kwargs):
        raise sqlite3.OperationalError("simulated persistence failure")

    monkeypatch.setattr("scripts.internal.screener.get_stock_data", fetch)
    monkeypatch.setattr(repository, "save_multibaggers", save)
    async with main.app.router.lifespan_context(main.app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test") as client:
            response = await client.post("/api/rescan-universe")
            job = await _terminal(client, response.json()["task_id"])
            assert job["status"] == "failed"
            assert "simulated persistence failure" in job["error"]
            assert job["result"] is None


def test_stock_cache_keys_use_regime_full_snapshot_and_version(simulated_scan, monkeypatch):
    from modules import scoring

    scored = []
    def score(stock, market_regime):
        scored.append((stock["Price"], market_regime))
        return {"total_score": 81 if market_regime == "BULL" else 50, "data_confidence": 90}

    monkeypatch.setattr(scoring, "calculate_institutional_score", score)
    stock = {"Symbol": "AAA.NS", "Price": 150, "As_Of_Date": "2024-06-01"}
    first = scanning._score_payload("AAA.NS", stock, " BULLISH ", "version-1")
    repeat = scanning._score_payload("AAA.NS", stock, "BULL", "version-1")
    bear = scanning._score_payload("AAA.NS", stock, "BEAR", "version-1")
    changed = scanning._score_payload("AAA.NS", stock | {"Price": 151}, "BULL", "version-1")
    revised = scanning._score_payload("AAA.NS", stock, "BULL", "version-2")
    assert not first["cached"] and repeat["cached"]
    assert bear["score"] == 50 and not bear["cached"]
    assert changed["price"] == 151 and not changed["cached"]
    assert not revised["cached"]
    assert first["snapshot_id"] != changed["snapshot_id"]
    assert len(scored) == 4


def test_memory_cache_has_ttl_and_isolated_values(monkeypatch):
    monkeypatch.setenv("SCORE_CACHE_MAX_ENTRIES", "1")
    cache = RedisCache(use_redis=False)
    cache.set("first", {"score": 80}, ttl=5)
    loaded = cache.get("first")
    loaded["score"] = 1
    assert cache.get("first")["score"] == 80
    cache.set("second", {"score": 90}, ttl=5)
    assert cache.get("first") is None
    now = time.monotonic()
    with monkeypatch.context() as context:
        context.setattr("worker.redis_cache.time.monotonic", lambda: now + 10)
        assert cache.get("second") is None


def test_finalizer_is_idempotent_and_partial_results_are_explicit(simulated_scan):
    repository.init_db()
    jobs.create_job("celery-test", "scan", "celery", "scan")
    jobs.start_job("celery-test")
    jobs.set_scan_plan("celery-test", 2, "BULL")
    records = [
        {"Symbol": "AAA.NS", "symbol": "AAA.NS", "Price": 100, "Score": 80, "As_Of_Date": "2024-06-01"},
        {"symbol": "BAD.NS", "error": "unavailable"},
    ]
    first = scanning.finalize_scan(records, "celery-test", "BULL", 2)
    second = scanning.finalize_scan(records, "celery-test", "BULL", 2)
    assert first == second
    assert jobs.get_job("celery-test")["status"] == "partial"
    with closing(sqlite3.connect(simulated_scan)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM score_history").fetchone()[0] == 1


@pytest.mark.parametrize("hard_failure", [False, True])
def test_celery_single_worker_runs_chord_without_blocking(simulated_scan, monkeypatch, hard_failure):
    from celery.contrib.testing.worker import start_worker
    from celery.result import allow_join_result
    from worker.celery_app import app
    from worker.tasks import run_full_scan, scan_single_stock

    async def fetch(symbol, **kwargs):
        if symbol == "BAD.NS":
            return {"_fetch_error": "unavailable"}
        return {"Symbol": symbol, "Price": 150, "As_Of_Date": "2024-06-01"}

    monkeypatch.setattr("scripts.internal.screener.get_stock_data", fetch)
    if hard_failure:
        def broken(*args, **kwargs):
            raise RuntimeError("worker task crashed")
        monkeypatch.setattr(scan_single_stock, "run", broken)
    repository.init_db()
    settings = {
        "broker_url": "memory://", "result_backend": "cache+memory://",
        "worker_disable_rate_limits": True, "task_always_eager": False,
    }
    original = {key: app.conf[key] for key in settings}
    app.conf.update(settings)
    task_id = "distributed-hard-test" if hard_failure else "distributed-success-test"
    try:
        jobs.create_job(task_id, run_full_scan.name, "celery", "scan")
        with start_worker(app, pool="solo", concurrency=1, perform_ping_check=False,
                          queues=["screening"], shutdown_timeout=10):
            result = run_full_scan.apply_async(
                kwargs={"job_id": task_id, "regime": "BULL"}, task_id=task_id,
            )
            with allow_join_result():
                if hard_failure:
                    with pytest.raises(Exception):
                        result.get(timeout=20)
                    summary = None
                else:
                    summary = result.get(timeout=20)
            deadline = time.monotonic() + 5
            while jobs.get_job(task_id)["status"] in jobs.ACTIVE_STATES and time.monotonic() < deadline:
                time.sleep(0.05)
            job = jobs.get_job(task_id)
            if hard_failure:
                assert job["status"] == "failed"
                assert job["result"] is None
            else:
                assert summary["persisted"] == 2
                assert job["status"] == "partial"
                assert job["result"] == summary
                assert job["progress"]["processed"] == 3
        with closing(sqlite3.connect(simulated_scan)) as conn:
            assert conn.execute("SELECT COUNT(*) FROM multibaggers").fetchone()[0] == (0 if hard_failure else 2)
    finally:
        app.conf.update(original)


def test_partial_coverage_scan_retains_missing_date_evidence_and_prior_records(simulated_scan, monkeypatch):
    from datetime import timedelta

    from modules.data_layer import data_freshness as freshness
    from worker import auto_refresh

    repository.init_db()
    today = freshness._market_today()
    observed = (today - timedelta(days=1)).isoformat()
    with sqlite3.connect(simulated_scan) as conn:
        conn.executemany("INSERT INTO multibaggers (symbol, score, price) VALUES (?, ?, ?)",
                         [("BBB.NS", 65, 100), ("BAD.NS", 62, 75)])
    monkeypatch.setattr(freshness, "_get_stocks_connection", lambda: sqlite3.connect(simulated_scan))
    monkeypatch.setattr(auto_refresh, "due_symbols", lambda: ["AAA.NS", "BAD.NS"])
    processed = []

    async def fetch(symbol, regime, version, manager):
        assert manager.force_fundamental_refresh
        processed.append(symbol)
        return {"symbol": symbol, "Symbol": symbol, "Score": 82, "Price": 99, "Data_Source": "screener_in",
                "As_Of_Date": observed, "Quarter_End": (today - timedelta(days=65)).isoformat() if symbol == "AAA.NS" else None,
                "Last_Price_Date": observed}

    monkeypatch.setattr(scanning, "scan_stock", fetch)
    monkeypatch.setenv("AUTO_REFRESH_BATCH_SIZE", "2")
    assert jobs.create_job("repair", "coverage", "asyncio", "coverage")[1]
    assert jobs.start_job("repair")
    result = auto_refresh.run_coverage_batch("repair")
    assert sorted(processed) == ["AAA.NS", "BAD.NS"]
    assert result["persisted"] == result["failed"] == 1
    assert jobs.get_job("repair")["status"] == "partial"
    with closing(sqlite3.connect(simulated_scan)) as conn:
        assert conn.execute("SELECT symbol, score FROM multibaggers ORDER BY symbol").fetchall() == [
            ("AAA.NS", 82), ("BAD.NS", 62), ("BBB.NS", 65)]
        assert conn.execute("SELECT symbol, source_as_of_date FROM fundamentals_pit").fetchall() == [("AAA.NS", observed)]
