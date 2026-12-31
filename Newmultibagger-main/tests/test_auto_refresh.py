"""Offline regression coverage for automatic quarterly repair."""

import asyncio
from datetime import date, timedelta
from unittest.mock import AsyncMock

import pytest

from modules.data_layer import data_freshness as freshness
from worker import auto_refresh as refresh
from worker import jobs, scanning, task_bus

TODAY = date(2026, 12, 28)


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("TASK_JOBS_DB", str(tmp_path / "coverage.db"))
    monkeypatch.delenv("SOVEREIGN_TESTING", raising=False)
    monkeypatch.setenv("AUTO_REFRESH_ENABLED", "1")
    monkeypatch.setenv("AUTO_REFRESH_INTERVAL_MINUTES", "15")
    monkeypatch.setenv("AUTO_REFRESH_BATCH_SIZE", "2")
    monkeypatch.setattr(freshness, "_market_today", lambda: TODAY)
    monkeypatch.setattr(refresh, "_poll_exchange_close", lambda: None)
    monkeypatch.setattr(freshness, "refresh_candidates", lambda: ["AAA.NS", "BBB.NS", "CCC.NS"])
    monkeypatch.setattr(task_bus, "_MODE", "asyncio")


def test_replay_checks_close_without_filing_work_and_throttles_retries(isolated, monkeypatch, tmp_path):
    from datetime import datetime as clock
    from types import SimpleNamespace
    from unittest.mock import Mock

    from app_routes import validation
    from backtest import shortlist_replay
    from db import repository
    from modules.adapters import bhavcopy_history as archive

    moment = Mock()
    moment.now.return_value = clock(2026, 12, 28, 17)
    monkeypatch.setattr(refresh, "datetime", moment)
    monkeypatch.setattr(archive, "HISTORY_DIR", tmp_path)
    monkeypatch.setattr(repository, "DB_NAME", str(tmp_path / "stocks.db"))
    saved = SimpleNamespace(last_benchmark_close=TODAY, cutoff=TODAY, cost_bps_per_side=13,
                            audit=SimpleNamespace(ready_progress=[]))
    state = SimpleNamespace(report=saved, captures=SimpleNamespace(with_peers=1), state="available")
    monkeypatch.setattr(validation, "get_shortlist_validation", lambda: state)
    save = Mock(return_value=({}, tmp_path / "report.json"))
    monkeypatch.setattr(shortlist_replay, "save_report", save)
    monkeypatch.setattr(refresh, "due_symbols", list)
    refresh.refresh_shortlist_close()
    archive._day_file(TODAY).touch()
    refresh.refresh_shortlist_close()
    save.assert_not_called()
    # A timely Nifty close can arrive before the stock's adjusted close.
    saved.audit.ready_progress = [SimpleNamespace(latest_close_missing=True)]
    asyncio.run(refresh.run_once())
    saved.last_benchmark_close = TODAY - timedelta(days=1)
    refresh.refresh_shortlist_close()
    save.assert_called_once_with(tmp_path / "stocks.db", TODAY, 13, refresh=True, require_session=True)
    assert not jobs.claim_shortlist_refresh()
    monkeypatch.setenv("SHORTLIST_AUTO_REPLAY", "0")
    monkeypatch.setattr(jobs, "claim_shortlist_refresh", lambda: True)
    refresh.refresh_shortlist_close()
    assert save.call_count == 1


def test_scheduled_replay_survives_failed_filing_job(isolated, monkeypatch):
    track = AsyncMock()
    monkeypatch.setattr(refresh, "_track_close", track)
    monkeypatch.setattr(refresh, "enqueue_if_due", AsyncMock(return_value="batch"))
    monkeypatch.setattr(refresh, "_wait_for_job", AsyncMock(return_value={"status": "failed", "error": "timeout"}))
    with pytest.raises(RuntimeError, match="timeout"):
        asyncio.run(refresh.run_once())
    track.assert_awaited_once()


def test_new_close_releases_only_pre_close_successes(isolated, monkeypatch, tmp_path):
    import os

    from modules.adapters import bhavcopy_history as archive

    monkeypatch.setattr(archive, "HISTORY_DIR", tmp_path)
    assert jobs.create_job("early", "coverage", "asyncio", "coverage")[1]
    assert jobs.start_job("early")
    jobs.record_item("early", "AAA.NS", "provider unavailable")
    jobs.record_item("early", "BBB.NS")
    jobs.finish_job("early", {"persisted": 1}, partial=True)
    assert refresh.due_symbols() == ["CCC.NS"]
    published = refresh.time.time() + 60
    tape = archive._day_file(TODAY)
    tape.touch()
    os.utime(tape, (published, published))
    monkeypatch.setattr(refresh.time, "time", lambda: published + refresh.interval_seconds() + 1)
    assert refresh.due_symbols() == ["BBB.NS", "CCC.NS"]
    assert jobs.create_job("late", "coverage", "asyncio", "coverage")[1]
    assert jobs.start_job("late")
    jobs.record_item("late", "BBB.NS")
    jobs.finish_job("late", {"persisted": 1})
    assert refresh.due_symbols() == ["CCC.NS"]


def test_cross_worker_lock_and_failed_symbol_cooldown(isolated, monkeypatch):
    assert jobs.create_job("full", "manual", "celery", "scan")[1]
    assert jobs.create_job("busy", "repair", "asyncio", "coverage") == ("full", False)
    jobs.finish_job("full", {"total": 4})
    assert jobs.create_job("repair", "repair", "celery", "coverage")[1]
    assert jobs.start_job("repair")
    assert jobs.create_job("second", "repair", "asyncio", "coverage") == ("repair", False)
    assert jobs.create_job("manual", "manual", "asyncio", "scan") == ("repair", False)
    jobs.record_item("repair", "AAA.NS", "incomplete")
    jobs.record_item("repair", "BBB.NS")
    jobs.finish_job("repair", {"persisted": 1}, partial=True)
    assert jobs.create_job("restart", "repair", "asyncio", "coverage") == ("repair", False)
    assert refresh.due_symbols() == ["CCC.NS"]
    assert asyncio.run(refresh.enqueue_if_due()) is None
    details = refresh.dashboard_status()
    assert details["saved"] == details["failed"] == 1
    assert details["status"] == "partial"
    now = refresh.time.time()
    monkeypatch.setattr(refresh.time, "time", lambda: now + 86410)
    assert refresh.due_symbols() == ["AAA.NS", "BBB.NS", "CCC.NS"]
    assert jobs.create_job("next", "repair", "asyncio", "coverage")[1]


def test_enqueue_disabled_and_no_work(isolated, monkeypatch):
    publish = AsyncMock(return_value="scheduled")
    monkeypatch.setattr(task_bus, "dispatch", publish)
    monkeypatch.setenv("AUTO_REFRESH_ENABLED", "off")
    assert asyncio.run(refresh.enqueue_if_due()) is None
    assert not refresh.dashboard_status()["enabled"]
    monkeypatch.setenv("AUTO_REFRESH_ENABLED", "true")
    monkeypatch.setattr(freshness, "refresh_candidates", list)
    assert asyncio.run(refresh.enqueue_if_due()) is None
    publish.assert_not_awaited()
    monkeypatch.setattr(freshness, "refresh_candidates", lambda: ["ABC.NS"])
    assert asyncio.run(refresh.enqueue_if_due()) == "scheduled"
    assert publish.await_args.kwargs["_kind"] == "coverage"
    assert publish.await_args.kwargs["_pass_job_id"]


def test_provider_evidence_and_regression_guards(isolated, monkeypatch):
    import sqlite3

    existing = {}
    monkeypatch.setattr(freshness, "_get_stocks_connection", lambda: sqlite3.connect(":memory:"))
    monkeypatch.setattr(freshness, "_read_active_records", lambda *args: existing)
    valid = {"symbol": "AAA.NS", "price": 200, "score": 0, "data_source": "screener_in",
             "quarter_end": "2026-09-30", "as_of_date": "2026-11-14", "last_price_date": "2026-12-24"}
    refresh.verify_refresh(valid)
    for bad in ({"price": 0}, {"score": None}, {"quarter_end": None}, {"as_of_date": None},
                {"as_of_date": "2027-01-01"}, {"quarter_end": "2026-12-01"}, {"data_source": "mock"},
                {"data_freshness": "stale (incomplete fallback)"}, {"quarter_end": "2026-06-30"},
                {"data_quality_flags": "PIT_GATE_SKIPPED_MISSING_DATES"},
                {"last_price_date": str(TODAY - timedelta(days=8))},
                {"quarter_end": "2026-06-30", "as_of_date": "2026-08-14"}):
        with pytest.raises(ValueError):
            refresh.verify_refresh({**valid, **bad})
    existing["AAA.NS"] = {**valid, "as_of_date": "2026-11-16"}
    with pytest.raises(ValueError, match="newer"):
        refresh.verify_refresh(valid)
    existing["AAA.NS"] = {**valid, "as_of_date": None, "last_price_date": "2026-12-26"}
    with pytest.raises(ValueError, match="Older quote"):
        refresh.verify_refresh(valid)


def test_market_close_discovery_only_after_publication_window(monkeypatch, tmp_path):
    from datetime import datetime as clock
    from unittest.mock import Mock

    from modules.adapters import bhavcopy_history as archive

    update = Mock()
    monkeypatch.setattr(archive, "HISTORY_DIR", tmp_path)
    monkeypatch.setattr(archive, "update_cache", update)
    moment = Mock()
    monkeypatch.setattr(refresh, "datetime", moment)
    moment.now.return_value = clock(2026, 12, 28, 15, 30)
    refresh._poll_exchange_close()
    update.assert_not_called()
    moment.now.return_value = clock(2026, 12, 28, 17)
    refresh._poll_exchange_close()
    archive._day_file(TODAY).touch()
    refresh._poll_exchange_close()
    update.assert_called_once_with(days=0, workers=1)


def test_quote_refresh_requires_aligned_newer_session_and_retains_filing(isolated, monkeypatch):
    import sqlite3

    import pandas as pd

    row = {"symbol": "ABC.NS", "price": 200, "score": 78, "data_source": "screener_in",
           "quarter_end": "2026-09-30", "as_of_date": "2026-11-14", "last_price_date": "2026-12-24",
           "price_history_source": "nse_bhavcopy"}
    old = {**row, "last_price_date": "2026-12-23"}
    monkeypatch.setattr(freshness, "_get_stocks_connection", lambda: sqlite3.connect(":memory:"))
    monkeypatch.setattr(freshness, "_read_active_records", lambda *args: {"ABC.NS": old})
    tape = pd.DataFrame({"close": [200]}, index=["ABC"])
    monkeypatch.setattr("modules.adapters.bhavcopy_history.market_returns", lambda day: (date(2026, 12, 24), tape))
    refresh.verify_refresh(row)
    old["quarter_end"] = None
    refresh.verify_refresh(row)  # A legacy record may be missing its quarter end.
    old["quarter_end"] = row["quarter_end"]
    for changes in ({"price": 201}, {"last_price_date": "2026-12-23"}, {"last_price_date": "2026-12-28"},
                    {"price_history_source": "nse_bhavcopy_sparse"}, {"quarter_end": "2026-10-31"}):
        with pytest.raises(ValueError):
            refresh.verify_refresh({**row, **changes})


def test_rescan_only_lagging_leaders_without_changing_filing_age(monkeypatch):
    import pandas as pd

    tape = pd.DataFrame({"r3": [0.05, 0.2, 0.04, 0.3], "r6": [0.1, 0.4, 0.6, 0.09]},
                        index=["AAA", "BBB", "CCC", "DDD"])
    monkeypatch.setattr("modules.adapters.bhavcopy_history.market_returns", lambda day: (TODAY, tape))
    candidates = [
        {"symbol": "AAA.NS", "score": 65, "last_price_date": None},
        {"symbol": "BBB.NS", "score": 85, "last_price_date": "2026-12-23"},
        {"symbol": "CCC.NS", "score": 80},
        {"symbol": "DDD.NS", "score": 90},
        {"symbol": "AAA.BO", "score": 90},
    ]
    assert freshness._momentum_refresh(candidates, TODAY) == ["BBB.NS", "AAA.NS"]
    candidates[2].update(ret_3m=0.1, ret_6m=0.2)
    assert "CCC.NS" in freshness._momentum_refresh(candidates, TODAY)
    candidates[2]["last_price_date"] = TODAY.isoformat()
    candidates[1]["last_price_date"] = TODAY.isoformat()
    candidates[0]["score"] = 64
    assert freshness._momentum_refresh(candidates, TODAY) == []


def test_automatic_batch_dispatches_only_due_records(isolated, monkeypatch):
    monkeypatch.setattr(scanning, "run_full_scan_local", lambda job_id, refresh_targets: refresh_targets)
    assert refresh.run_coverage_batch("batch") == ["AAA.NS", "BBB.NS"]
    monkeypatch.setenv("AUTO_REFRESH_BATCH_SIZE", "500")
    assert refresh.batch_size() == 50
    monkeypatch.setenv("AUTO_REFRESH_INTERVAL_MINUTES", "-1")
    assert refresh.interval_seconds() == 300


def test_manual_retry_uses_lock_and_skips_already_attempted(isolated, monkeypatch):
    calls = []

    def collect(job_id, *, refresh_targets):
        calls.append(refresh_targets)
        assert jobs.create_job("conflict", "repair", "asyncio", "coverage", manual=True) == (job_id, False)
        for symbol in refresh_targets:
            jobs.record_item(job_id, symbol, "quote missing")
        return {"persisted": 0}

    monkeypatch.setattr(scanning, "run_full_scan_local", collect)
    monkeypatch.setattr(refresh, "batch_size", lambda: 2)
    assert jobs.create_job("scheduled", "auto", "celery", "coverage")[1]
    assert jobs.start_job("scheduled")
    jobs.record_item("scheduled", "BBB.NS", "provider timeout")
    jobs.finish_job("scheduled", error="unavailable")
    assert refresh.due_symbols() == ["AAA.NS", "CCC.NS"]
    asyncio.run(refresh.run_once(retry=True))
    assert calls == [["AAA.NS", "BBB.NS"], ["CCC.NS"]]
    assert refresh.due_symbols() == []


def test_failed_commit_only_cools_rejected_symbols(isolated):
    jobs.create_job("repair", "automatic", "celery", "coverage")
    jobs.start_job("repair")
    jobs.record_item("repair", "AAA.NS")
    jobs.record_item("repair", "BBB.NS", "provider timeout")
    jobs.finish_job("repair", error="persistence interrupted")
    assert refresh.due_symbols() == ["AAA.NS", "CCC.NS"]


def test_insufficient_history_has_an_explicit_failure():
    import pandas as pd

    from scripts.internal.screener import _calculate_technical_snapshot, calculate_risk_params

    bars = pd.DataFrame({"Close": [10], "High": [11], "Low": [9]}, index=[pd.Timestamp(TODAY)])
    outcome = _calculate_technical_snapshot("SHORT.NS", bars, "screener_in")
    assert outcome["error"]["_fetch_error"] == "insufficient_price_history"
    assert calculate_risk_params(100, float("nan")) == (None, 0)
