"""Regression tests for the live scan and PIT persistence boundaries."""

import sqlite3
from contextlib import closing
from datetime import datetime
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from db import repository
from modules.pit_auditor import PITDataStore, PITViolationError


@pytest.fixture
def database_path(tmp_path, monkeypatch):
    path = tmp_path / "stocks.db"
    monkeypatch.setattr(repository, "DB_NAME", str(path))
    repository.init_db()
    return path


def rows(path, sql):
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute(sql).fetchall()


def picks():
    return pd.DataFrame([
        {"Symbol": "AAA.NS", "As_Of_Date": "2024-07-01", "Price": 100, "Score": 80},
        {"Symbol": "BBB.NS", "As_Of_Date": "2024-09-30", "Price": 200, "Score": 90},
    ])


def test_live_scan_preserves_source_dates_and_capture_boundary(database_path):
    source = picks().assign(**{
        "OCF_Yield%": 4.5, "Earnings_Velocity_QoQ%": 6.0,
        "Down_From_52W_High%": 10.0, "SHAP_Top_Drivers": "[]",
    })
    repository.save_multibaggers(source)
    today = datetime.now(ZoneInfo("Asia/Kolkata")).date().isoformat()
    assert rows(database_path, """
        SELECT symbol, as_of_date, source_as_of_date FROM fundamentals_pit ORDER BY symbol
    """) == [("AAA.NS", today, "2024-07-01"), ("BBB.NS", today, "2024-09-30")]
    assert rows(database_path, "SELECT COUNT(DISTINCT batch_id) FROM fundamentals_pit") == [(1,)]
    assert rows(database_path, "SELECT DISTINCT ocf_yield, earnings_velocity_qoq FROM fundamentals_pit") == [(4.5, 6.0)]
    assert repository.load_fundamentals_universe_as_of("2024-09-30")[0].empty
    assert rows(database_path.with_name("pit_store.db"), """
        SELECT symbol, as_of_date FROM pit_data WHERE metric_name = 'score' ORDER BY symbol
    """) == [("AAA.NS", today), ("BBB.NS", today)]
    assert "updated_at" not in source.columns


def test_scan_without_provider_source_date_retains_unknown_current_date(database_path):
    source = picks().iloc[[0]].copy()
    source["As_Of_Date"] = None
    repository.save_multibaggers(source)
    today = datetime.now(ZoneInfo("Asia/Kolkata")).date().isoformat()
    assert rows(database_path, "SELECT as_of_date FROM multibaggers") == [(None,)]
    assert rows(database_path, "SELECT as_of_date, source_as_of_date FROM fundamentals_pit") == [(today, None)]


def test_historical_mixed_dates_and_order(database_path):
    frame = picks().rename(columns={"Symbol": "symbol", "As_Of_Date": "as_of_date", "Score": "score"})
    repository._write_fundamentals_snapshot(frame.iloc[::-1])
    repository._write_fundamentals_snapshot(frame)
    expected = [("AAA.NS", "2024-07-01"), ("BBB.NS", "2024-09-30")]
    assert rows(database_path, "SELECT symbol, as_of_date FROM fundamentals_pit ORDER BY symbol") == expected
    early, _ = repository.load_fundamentals_universe_as_of("2024-07-01")
    late, date = repository.load_fundamentals_universe_as_of("2024-10-01")
    assert early.symbol.tolist() == ["AAA.NS"]
    assert date == "2024-09-30"
    assert late.symbol.tolist() == ["AAA.NS", "BBB.NS"]
    assert rows(database_path.with_name("pit_store.db"), """
        SELECT symbol, as_of_date FROM pit_data WHERE metric_name = 'score' ORDER BY symbol
    """) == expected


@pytest.mark.parametrize("bad_date", ["invalid", "now", "2024-07", "2099-01-01"])
def test_invalid_date_rejects_full_refresh_before_writing(database_path, bad_date):
    repository.save_multibaggers(picks())
    incoming = picks().assign(Score=60)
    incoming.loc[1, "As_Of_Date"] = bad_date
    with pytest.raises(ValueError):
        repository.save_multibaggers(incoming, replace_existing=True)
    assert rows(database_path, "SELECT score FROM multibaggers ORDER BY symbol") == [(80,), (90,)]
    assert rows(database_path, "SELECT score FROM fundamentals_pit ORDER BY symbol") == [(80,), (90,)]
    assert rows(database_path, "SELECT COUNT(*) FROM score_history") == [(2,)]


def test_filing_lag_rejected_by_both_writes(database_path):
    incoming = picks().assign(Quarter_End="2024-06-30")
    with pytest.raises(PITViolationError):
        repository.save_multibaggers(incoming)
    assert rows(database_path, "SELECT COUNT(*) FROM multibaggers") == [(0,)]
    assert rows(database_path, "SELECT COUNT(*) FROM fundamentals_pit") == [(0,)]
    assert rows(database_path, "SELECT COUNT(*) FROM pit_sync_outbox") == [(0,)]


@pytest.mark.parametrize("replace_existing", [False, True])
@pytest.mark.parametrize("table", ["multibaggers", "score_history", "fundamentals_pit"])
def test_failed_database_write_rolls_back_entire_scan(database_path, table, replace_existing):
    repository.save_multibaggers(picks())
    with closing(sqlite3.connect(database_path)) as conn, conn:
        conn.execute(f"""
            CREATE TRIGGER fail_write BEFORE INSERT ON {table}
            BEGIN SELECT RAISE(ABORT, 'simulated failure'); END
        """)
    with pytest.raises(sqlite3.IntegrityError, match="simulated failure"):
        repository.save_multibaggers(picks().assign(Score=50), replace_existing=replace_existing)
    assert rows(database_path, "SELECT score FROM multibaggers ORDER BY symbol") == [(80,), (90,)]
    assert rows(database_path, "SELECT score FROM fundamentals_pit ORDER BY symbol") == [(80,), (90,)]
    assert rows(database_path, "SELECT COUNT(*) FROM score_history") == [(2,)]
    assert rows(database_path, "SELECT COUNT(*) FROM score_drift_alerts") == [(0,)]
    assert rows(database_path, "SELECT COUNT(*) FROM pit_sync_outbox") == [(0,)]


def test_secondary_failure_retries_without_duplicate_rows(database_path, monkeypatch):
    real_insert = PITDataStore.insert_records

    def fail(self, records):
        raise sqlite3.OperationalError("secondary unavailable")

    monkeypatch.setattr(PITDataStore, "insert_records", fail)
    repository.save_multibaggers(picks())
    repository.save_multibaggers(picks().assign(Score=70))
    assert rows(database_path, "SELECT COUNT(*) FROM pit_sync_outbox") == [(2,)]
    monkeypatch.setattr(PITDataStore, "insert_records", real_insert)
    repository.sync_pending_pit()
    repository.sync_pending_pit()
    assert rows(database_path, "SELECT COUNT(*) FROM pit_sync_outbox") == [(0,)]
    assert rows(database_path.with_name("pit_store.db"), """
        SELECT symbol, value FROM pit_data WHERE metric_name = 'score' ORDER BY symbol
    """) == [("AAA.NS", 70), ("BBB.NS", 70)]
    assert rows(database_path, "SELECT COUNT(*) FROM score_history") == [(4,)]


def test_legacy_capture_timestamp_limits_replay(database_path):
    with closing(sqlite3.connect(database_path)) as conn, conn:
        conn.execute("""INSERT INTO fundamentals_pit
            (symbol, as_of_date, source_updated_at, score)
            VALUES ('AAA.NS', '2024-07-01', '2024-09-30 12:00:00', 90)""")
        conn.execute("""INSERT INTO fundamentals_pit
            (symbol, as_of_date, source_updated_at, score)
            VALUES ('BBB.NS', '2024-09-30', '2024-07-01 12:00:00', 95)""")
    assert repository.get_fundamentals_snapshot_as_of("AAA.NS", "2024-07-02") is None
    assert repository.load_fundamentals_universe_as_of("2024-07-02")[0].empty
    assert repository.get_fundamentals_snapshot_as_of("AAA.NS", "2024-09-30")["score"] == 90
    assert repository.get_fundamentals_snapshot_as_of("BBB.NS", "2024-10-01") is None


def test_new_scan_does_not_refresh_old_filing_age(database_path, monkeypatch):
    from modules.data_layer import data_freshness

    monkeypatch.setattr(data_freshness, "_get_stocks_connection", repository.get_connection)
    monkeypatch.setattr(data_freshness, "active_scan_symbols", lambda: ["AAA.NS", "BBB.NS"])
    repository.save_multibaggers(picks())
    quality = data_freshness.get_universe_quality()
    assert quality.total_stocks == 2
    assert quality.expired_count == 2
    assert quality.fresh_count == 0


def test_reconciliation_keeps_only_evidenced_candidates(database_path, tmp_path):
    from ops.reconcile_pit_history import reconcile

    with closing(sqlite3.connect(database_path)) as conn, conn:
        conn.executemany("""INSERT INTO multibaggers
            (symbol, as_of_date, updated_at, price, score) VALUES (?, ?, ?, ?, ?)""", [
            ("AAA.NS", "2024-07-01", "2024-08-01 11:00:00", 100, 80),
            ("BBB.NS", "2024-09-30", "2024-08-01 11:00:00", 200, 90),
        ])
        conn.executemany("""INSERT INTO fundamentals_pit
            (symbol, as_of_date, source_updated_at, price, score) VALUES (?, ?, ?, ?, ?)""", [
            ("AAA.NS", "2024-09-30", "2024-08-01 11:00:00", 100, 80),
            ("BBB.NS", "2024-09-30", "2024-08-01 11:00:00", 200, 90),
            ("CCC.NS", "2024-09-30", "2024-08-01 11:00:00", 300, 70),
        ])
    copy = tmp_path / "review.db"
    assert reconcile(database_path, copy) == {
        "source_after_capture": 1, "source_unverified": 1, "verified_current_match": 1,
    }
    assert rows(copy, """
        SELECT symbol, as_of_date, source_as_of_date FROM fundamentals_pit_reconciled
    """) == [("AAA.NS", "2024-08-01", "2024-07-01")]
    assert rows(database_path, "SELECT COUNT(*) FROM fundamentals_pit") == [(3,)]
    assert rows(copy, "SELECT COUNT(*) FROM fundamentals_pit") == [(3,)]
    with closing(sqlite3.connect(database_path)) as conn, conn:
        conn.execute("UPDATE multibaggers SET updated_at='2025-01-01'")
    second = tmp_path / "second.db"
    counts = reconcile(database_path, second, prior_review=copy)
    assert counts == {"verified_prior_match": 1, "source_unverified": 2}
    assert rows(second, "SELECT symbol, as_of_date FROM fundamentals_pit_reconciled") == [
        ("AAA.NS", "2024-08-01")
    ]
    with closing(sqlite3.connect(database_path)) as conn, conn:
        conn.execute("UPDATE fundamentals_pit SET score=70 WHERE symbol='AAA.NS'")
    assert reconcile(database_path, tmp_path / "changed.db", prior_review=second) == {"source_unverified": 3}


def test_live_shortlist_capture_freezes_inputs_and_peers(database_path):
    from backtest.shortlist_replay import capture_days

    source = picks().assign(Rating="Buy", Sector="Tech", ATR=2.5, RSI=61, Data_Confidence=93,
                            Technical_Signal="Bullish", Data_Quality_Flags="checked", **{
                                "Sales_Growth_TTM%": 18, "ROE%": 15, "PEG_Ratio": 1.3,
                            })
    repository.save_multibaggers(source)
    repository.save_multibaggers(source.iloc[:1].assign(ATR=2.8))
    today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
    with closing(sqlite3.connect(database_path)) as conn:
        conn.execute("UPDATE multibaggers SET sector='Later', score=99")
        day, universe, captured, count = list(capture_days(conn, today))[0]
        assert count == 2 and day == today
        assert {row["sector"] for row in universe} == {"Tech"}
        row = captured["AAA.NS"]
        assert row["score"] == 80 and row["as_of_date"] == "2024-07-01"
        assert row["rating"] == "Buy" and row["data_quality_flags"] == "checked"
        assert row["technical_signal"] == "Bullish" and row["data_confidence"] == 93
        assert (row["atr"], row["rsi"], row["sales_growth"], row["roe"], row["peg_ratio"]) == (2.8, 61, 18, 15, 1.3)
        conn.execute("UPDATE fundamentals_pit SET source_updated_at='2099-01-01' WHERE symbol='AAA.NS'")
        assert set(list(capture_days(conn, today))[0][2]) == {"BBB.NS"}
    repository.save_multibaggers(source.iloc[:1], replace_existing=True)
    with closing(sqlite3.connect(database_path)) as conn:
        assert [row["symbol"] for row in list(capture_days(conn, today))[0][1]] == ["AAA.NS"]
