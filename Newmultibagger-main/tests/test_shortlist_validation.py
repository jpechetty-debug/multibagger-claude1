"""Regression checks for the read-only performance panel."""

import json
import sqlite3
from contextlib import closing
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

import main
from app_routes import validation
from backtest.shortlist_replay import paired_risk_comparison, summarize
from db import repository


@pytest.fixture
def source(tmp_path, monkeypatch):
    database = tmp_path / "stocks.db"
    monkeypatch.setattr(repository, "DB_NAME", str(database))
    today = datetime.now(ZoneInfo("Asia/Kolkata")).date().isoformat()
    with closing(sqlite3.connect(database)) as conn, conn:
        repository._ensure_fundamentals_pit_table(conn)
        conn.execute("""
            INSERT INTO fundamentals_pit (symbol, as_of_date, source_updated_at, screen_version, batch_id)
            VALUES ('ABC.NS', ?, ?, 12, 'scan'), ('OLD.NS', ?, ?, NULL, 'legacy'),
                   ('FUTURE.NS', ?, '2099-01-01', 12, 'later')
        """, (today, today, today, today, today))
        conn.execute("INSERT INTO shortlist_universe VALUES (?,?)", (today, '{"ABC.NS":"Tech"}'))
    path = tmp_path / "models" / "shortlist_replay.json"
    path.parent.mkdir()
    report = {
        "cutoff": today, "screen_version": 12, "last_benchmark_close": today,
        "benchmark": "^NSEI", "cost_bps_per_side": 10, "coverage_gaps": [], "baseline": "Archived scores",
        "audit": {"live_screen_rows": 1, "replayed_dates": 1, "last_capture": today},
        "summary": summarize([]), "risk_comparison": paired_risk_comparison([]),
        "observations": [{"symbol": "PRIVATE.NS"}], "current_only": {"WATCH": 10},
    }
    return path, report


def test_shortlist_endpoint_authentication_and_aggregates(source, monkeypatch):
    path, report = source
    from modules.auth import get_api_key
    from modules.dependencies import get_api_key as dependency_key

    monkeypatch.delitem(main.app.dependency_overrides, get_api_key, raising=False)
    monkeypatch.delitem(main.app.dependency_overrides, dependency_key, raising=False)
    path.write_text(json.dumps(report), encoding="utf-8")
    monkeypatch.setenv("SOVEREIGN_API_KEY", "server-secret")
    with TestClient(main.app) as client:
        assert client.get("/api/validation/shortlist").status_code == 403
        assert client.post("/api/validation/shortlist/replay").status_code == 403
        response = client.get("/api/validation/shortlist", headers={"X-API-Key": "server-secret"})
    assert response.status_code == 200
    data = response.json()
    assert data["state"] == "available"
    assert data["captures"]["rows"] == data["captures"]["with_peers"] == 1
    assert "observations" not in data["report"] and "current_only" not in data["report"]
    assert "PRIVATE.NS" not in response.text
    assert data["report"]["summary"][0]["net_pct"] is None


def test_new_capture_on_same_day_marks_report_outdated(source):
    path, report = source
    report["audit"]["last_capture"] = report["cutoff"] + " 00:00:01"
    path.write_text(json.dumps(report))
    result = validation.get_shortlist_validation()
    assert result.state == "updated"
    assert result.report is not None


def test_invalid_or_missing_report_keeps_capture_progress(source):
    path, report = source
    assert validation.get_shortlist_validation().state == "missing"
    path.write_text("{")
    assert validation.get_shortlist_validation().state == "unreadable"
    report["summary"][0]["net_pct"] = 0
    path.write_text(json.dumps(report))
    invalid = validation.get_shortlist_validation()
    assert invalid.report is None and invalid.state == "unreadable"
    assert invalid.captures.rows == 1


def test_legacy_scan_database_remains_read_only(tmp_path, monkeypatch):
    db = tmp_path / "legacy.db"
    monkeypatch.setattr(repository, "DB_NAME", str(db))
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("CREATE TABLE fundamentals_pit (symbol TEXT)")
    before = db.read_bytes()
    state = validation.get_shortlist_validation()
    assert state.state == "missing" and state.captures.dates == 0
    assert db.read_bytes() == before


def test_offline_replay_reuses_cost_and_releases_lock_after_failure(source, monkeypatch):
    from backtest import shortlist_replay

    path, report = source
    report["cost_bps_per_side"] = 15
    path.write_text(json.dumps(report))
    calls = []

    def save(path_db, cutoff, cost, *, refresh=False):
        calls.append((path_db, cutoff.isoformat(), cost, refresh))
        if len(calls) == 1:
            raise OSError("disk full")

    monkeypatch.setattr(shortlist_replay, "save_report", save)
    with TestClient(main.app) as client:
        url = "/api/validation/shortlist/replay"
        assert client.post(url).status_code == 503
        assert client.post(url).json()["state"] == "available"
        with validation._replay_lock:
            assert client.post(url).status_code == 409
    assert len(calls) == 2
    assert calls[0] == (path.parent.parent / "stocks.db", report["cutoff"], 15, False)
    assert json.loads(path.read_text()) == report


def test_interim_mark_requires_matched_dates_prices_and_saved_costs(source):
    path, report = source
    day = report["cutoff"]
    mark = {"as_of": day, "stock_entry": 100, "stock_close": 120, "benchmark_entry": 1000,
            "benchmark_close": 1100, "net_pct": 20, "benchmark_pct": 10, "excess_pp": 10}
    ready = {"symbol": "ABC.NS", "decision": "2024-01-01", "entry": "2024-01-02", "entry_priced": True,
             "benchmark_entry_priced": True, "mark": mark, "stop_verified": False, "windows": [
                 {"sessions": n, "elapsed": 1, "missing_closes": 0, "status": "pending"} for n in (63, 126, 252)
             ]}
    report["audit"].update(ready_signals=1, ready_progress=[ready])
    report["cost_bps_per_side"] = 0
    path.write_text(json.dumps(report))
    assert validation.get_shortlist_validation().report.audit.ready_progress[0].mark.excess_pp == 10
    report["cost_bps_per_side"] = 10
    path.write_text(json.dumps(report))
    assert validation.get_shortlist_validation().state == "unreadable"
    report["cost_bps_per_side"] = 0
    for change in ({"stock_close": None}, {"as_of": "2099-01-01"}, {"benchmark_close": 0}, {"net_pct": None}):
        ready["mark"] = {**mark, **change}
        path.write_text(json.dumps(report))
        assert validation.get_shortlist_validation().state == "unreadable"


def test_ready_progress_requires_realized_returns_and_valid_capture_dates(source):
    path, report = source
    day = report["cutoff"]
    ready = {"symbol": "ABC.NS", "decision": day, "entry": None, "entry_priced": False,
             "stop_verified": True, "windows": [
                 {"sessions": n, "elapsed": 0, "missing_closes": 0, "status": "pending"} for n in (63, 126, 252)
             ]}
    report["audit"].update(ready_signals=1, ready_progress=[ready])
    path.write_text(json.dumps(report))
    assert validation.get_shortlist_validation().report.audit.ready_progress[0].entry is None
    ready["benchmark_entry_priced"] = True
    path.write_text(json.dumps(report))
    assert validation.get_shortlist_validation().state == "unreadable"
    ready["benchmark_entry_priced"] = False
    ready["entry"] = "2099-01-01"
    path.write_text(json.dumps(report))
    assert validation.get_shortlist_validation().state == "unreadable"
    ready["entry"] = None
    ready["windows"][0]["loss"] = False
    path.write_text(json.dumps(report))
    assert validation.get_shortlist_validation().state == "unreadable"


def test_shortlist_progress_rejects_future_evidence_and_duplicate_symbols(source):
    path, report = source
    row = {
        "symbol": "ABC.NS", "first_watch": report["cutoff"], "first_ready": None,
        "scan_count": 1, "quote_count": 1, "previous": None,
        "latest": {"scan_date": report["cutoff"], "quote_date": report["cutoff"], "status": "WATCH",
                   "setup": "WAIT_FOR_VOLUME", "checks": ["Low volume"], "ignored": "Private"},
    }
    report["audit"]["watch_progress"] = [row]
    path.write_text(json.dumps(report))
    saved = validation.get_shortlist_validation()
    assert saved.report.audit.watch_progress[0].latest.checks == ["Low volume"]
    assert "Private" not in saved.model_dump_json()
    report["audit"]["watch_progress"].append(row)
    path.write_text(json.dumps(report))
    assert validation.get_shortlist_validation().report is None
    report["audit"]["watch_progress"].pop()
    row["latest"]["quote_date"] = "2099-01-01"
    path.write_text(json.dumps(report))
    assert validation.get_shortlist_validation().state == "unreadable"
