"""Freshness policy, current-universe coverage and dashboard response contracts."""

import sqlite3
from datetime import UTC, date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from modules.data_layer import data_freshness as freshness

TODAY = date(2026, 12, 19)


@pytest.mark.parametrize("age,status,eligible", [
    (0, "FRESH", True), (37, "FRESH", True), (59, "FRESH", True), (60, "FRESH", True),
    (61, "STALE", True), (90, "STALE", True), (91, "EXPIRED", False),
])
@pytest.mark.parametrize("rating", ["BUY", "Strong Buy (Elite)", None])
def test_same_buy_boundary_for_explicit_and_score_based_actions(age, status, eligible, rating):
    record = {"rating": rating, "score": 95, "price": 100,
              "as_of_date": (TODAY - timedelta(days=age)).isoformat()}
    result = freshness.stock_signal_fields(record, reference_date=TODAY)
    assert result["freshness_status"] == status
    assert result["freshness_age_days"] == age
    assert result["buy_eligible"] is eligible
    assert result["signal_action"] == ("BUY" if eligible else "WATCH")


@pytest.mark.parametrize("source,capture,reason", [
    (None, None, "Source date missing"),
    ("2026-12-01garbage", None, "Source date invalid"),
    ("2026-02-30", None, "Source date invalid"),
    ("2026-12-20", None, "Source date is in the future"),
    ("2026-12-15", "2026-12-14T12:00:00", "Source date is after capture"),
])
def test_invalid_provenance_has_unknown_age_and_blocks_buy(source, capture, reason):
    record = {"as_of_date": source, "updated_at": capture, "score": 99, "price": 100}
    result = freshness.stock_signal_fields(record, reference_date=TODAY)
    assert result["freshness_status"] == "UNKNOWN"
    assert result["freshness_age_days"] is None
    assert result["freshness_reason"] == reason
    assert result["signal_action"] == "WATCH"


def test_sparse_quotes_preserve_fundamental_coverage_and_block_buy():
    record = {"score": 99, "price": 100, "as_of_date": TODAY.isoformat(),
              "price_history_source": "nse_bhavcopy_sparse"}
    with sqlite3.connect(":memory:") as conn:
        conn.execute("CREATE TABLE multibaggers AS SELECT 'ABC.NS' AS symbol, :score AS score, :price AS price, "
                     ":as_of_date AS as_of_date, :as_of_date AS updated_at, :price_history_source AS price_history_source",
                     record)
        row = freshness._read_active_records(conn, ["ABC.NS"])["ABC.NS"]
    evidence = freshness.assess_stock_freshness(row, reference_date=TODAY)
    assert evidence.complete and not evidence.buy_eligible
    assert freshness.stock_signal_fields(row, reference_date=TODAY)["signal_action"] == "WATCH"


def test_historical_action_uses_source_date_at_requested_decision():
    record = {"score": 95, "price": 100, "batch_id": "validated",
              "as_of_date": "2026-12-19", "source_as_of_date": "2026-08-15",
              "source_updated_at": "2026-12-19"}
    fields = freshness.stock_signal_fields(record, reference_date=TODAY, historical=True)
    assert fields["freshness_age_days"] == 126
    assert fields["signal_action"] == "WATCH"


def test_coverage_and_stock_api_agree_with_active_universe(tmp_path, monkeypatch):
    import main
    from db import db_core

    database = tmp_path / "stocks.db"
    with sqlite3.connect(database) as conn:
        conn.execute("""CREATE TABLE multibaggers (
            symbol TEXT PRIMARY KEY, score REAL, price REAL, as_of_date TEXT,
            updated_at TEXT, rating TEXT, data_quality_flags TEXT, rs_rating REAL, market_cap_cr REAL
        )""")
        conn.executemany("INSERT INTO multibaggers VALUES (?, ?, ?, ?, ?, ?, ?, 90, 1000)", [
            ("FRESH.NS", 95, 100, "2026-11-14", "2026-12-19", "Buy", None),
            ("OLD.NS", 96, 100, "2026-08-01", "2026-12-18", None, None),
            ("BAD.NS", 97, 100, "2026-12-20", "2026-12-19", "Buy", None),
            ("ZERO.NS", 0, 100, "2026-12-18", "2026-12-19", "Avoid", None),
            ("UNKNOWN.NS", 99, 100, "2026-12-19", "2026-12-19", "Buy", "PIT_GATE_SKIPPED_MISSING_DATES"),
            ("OUTSIDE.NS", 98, 100, "2026-12-18", "2026-12-19", "Buy", None),
        ])
    monkeypatch.setattr(db_core, "DB_PATH", str(database))
    monkeypatch.setattr(freshness, "active_scan_symbols",
                        lambda: ["FRESH.NS", "OLD.NS", "BAD.NS", "ZERO.NS", "UNKNOWN.NS", "MISSING.NS"])
    monkeypatch.setattr(freshness, "_market_today", lambda: TODAY)
    client = TestClient(main.app)
    quality_response = client.get("/api/universe-quality")
    assert quality_response.status_code == 200
    quality = quality_response.json()
    assert (quality["total_stocks"], quality["observed_count"], quality["missing_count"]) == (6, 5, 1)
    assert quality["fresh_count"] == 2  # Zero is a real score.
    assert quality["expired_count"] == 1
    assert quality["incomplete_count"] == 3
    assert quality["buy_eligible_count"] == 2
    assert quality["stale_pct"] == 66.7
    report = client.get("/api/data-freshness").json()
    assert report["universe_version"] == quality["universe_version"]
    assert report["universe_counts"]["total"] == 6
    assert report["universe_counts"]["buy_eligible"] == 2
    assert set(freshness.refresh_candidates()) == {"OLD.NS", "BAD.NS", "UNKNOWN.NS", "MISSING.NS"}
    assert report["latest_as_of_date"] == "2026-12-18"
    response = client.get("/api/stocks")
    assert response.status_code == 200
    records = {row["symbol"]: row for row in response.json()}
    assert "OUTSIDE.NS" not in records
    assert records["FRESH.NS"]["buy_eligible"] is True
    assert records["FRESH.NS"]["signal_action"] == "WATCH"
    assert records["FRESH.NS"]["pick_status"] == "OUTSIDE_SCREEN"
    assert records["OLD.NS"]["signal_action"] == "WATCH"
    assert records["BAD.NS"]["freshness_status"] == "UNKNOWN"
    assert records["BAD.NS"]["buy_eligible"] is False
    assert records["ZERO.NS"]["signal_action"] == "REJECT"
    assert records["UNKNOWN.NS"]["signal_action"] == "WATCH"
    assert records["UNKNOWN.NS"]["freshness_status"] == "UNKNOWN"
    assert records["UNKNOWN.NS"]["freshness_source_date"] is None


def test_recent_partial_scan_is_reported_as_partial(tmp_path, monkeypatch):
    from worker import jobs

    monkeypatch.setenv("TASK_JOBS_DB", str(tmp_path / "jobs.db"))
    captured = datetime.now(UTC).isoformat()
    jobs.create_job("scan", "scan", "celery", "scan")
    jobs.start_job("scan")
    jobs.set_scan_plan("scan", 2, "BULL")
    jobs.record_item("scan", "AAA.NS")
    jobs.record_item("scan", "BBB.NS", "no_price_history")
    jobs.finish_job("scan", partial=True)
    with sqlite3.connect(":memory:") as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE multibaggers (updated_at TEXT)")
        conn.execute("INSERT INTO multibaggers VALUES (?)", (captured,))
        result = freshness._get_scheduled_refresh_status(conn)
    assert result["status"] == "partial"
    assert result["job_progress"]["succeeded"] == 1
    assert result["job_progress"]["failed"] == 1
