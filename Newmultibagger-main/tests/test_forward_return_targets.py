"""Training labels come from real price history, and batch features never look ahead."""

import pandas as pd
import pytest
import sqlite3

from modules import target_engineering as te
from modules.feature_factory import compute_features_batch


@pytest.fixture
def closes(monkeypatch):
    prices = pd.DataFrame(
        [
            ("AAA.NS", "2026-06-09", 999.0),  # snapshot session cannot be traded retrospectively
            ("AAA.NS", "2026-06-10", 100.0),  # entry: first close after snapshot
            ("AAA.NS", "2026-09-10", 130.0),  # exit: first close on/after +3M
            ("BBB.NS", "2026-06-10", 50.0),   # no close near +3M -> unlabeled
        ],
        columns=["symbol", "date", "close"],
    )
    prices["date"] = pd.to_datetime(prices["date"])
    monkeypatch.setattr("modules.data_layer.price_history.load_closes", lambda: prices.copy())
    return prices


def test_forward_return_from_adjusted_closes(closes):
    pit = pd.DataFrame({"symbol": ["AAA.NS", "BBB.NS"], "as_of_date": ["2026-06-09", "2026-06-09"], "pit_price": [999.0, 50.0]})
    out = te.build_training_targets(pit, horizon_months=3)
    assert list(out["symbol"]) == ["AAA.NS"]
    row = out.iloc[0]
    # snapshot price (999) is ignored: entry and exit share one adjusted series
    assert row["entry_price"] == 100.0 and row["forward_price"] == 130.0
    assert row["forward_return"] == pytest.approx(0.30)
    assert row["entry_date"] == pd.Timestamp("2026-06-10")
    assert row["label_end_date"] == pd.Timestamp("2026-09-10")
    assert row["is_multibagger"] == 1  # > 15% threshold for 3M


def test_unelapsed_horizon_is_dropped(closes):
    pit = pd.DataFrame({"symbol": ["AAA.NS"], "as_of_date": ["2026-09-10"], "pit_price": [130.0]})
    result = te.build_training_targets(pit, horizon_months=3)
    assert result.empty
    assert result.attrs["coverage"]["entry_window_open"] == 1
    assert result.attrs["coverage"]["entry_window_elapsed"] == 0


def test_forward_coverage_separates_price_gaps_from_immature_returns(closes):
    pit = pd.DataFrame({"symbol": ["AAA.NS", "NONE.NS"], "as_of_date": ["2026-06-09"] * 2})
    coverage = te.build_training_targets(pit, horizon_months=6).attrs["coverage"]
    assert coverage["entry_window_elapsed"] == coverage["pending_horizon"] == 1
    assert coverage["earliest_exit_due"] == "2026-12-10"


def test_price_labels_preserve_exchange_and_exclude_nonpositive_prices(monkeypatch):
    prices = pd.DataFrame([
        ("AAA.NS", "2026-06-10", 100),
        ("AAA.BO", "2026-06-10", 200),
        ("AAA.NS", "2026-09-10", 0),
        ("AAA.BO", "2026-09-10", 250),
    ], columns=["symbol", "date", "close"])
    monkeypatch.setattr("modules.data_layer.price_history.load_closes", lambda: prices.copy())
    pit = pd.DataFrame({"symbol": ["AAA.NS", "AAA.BO"], "as_of_date": ["2026-06-09"] * 2})
    result = te.build_training_targets(pit)
    assert result["symbol"].tolist() == ["AAA.BO"]
    assert result.iloc[0]["forward_return"] == pytest.approx(0.25)


def test_validation_uses_exact_benchmark_sessions_and_cutoff(closes, monkeypatch):
    from datetime import date

    from modules.data_layer.price_history import BENCHMARK_SYMBOL
    from modules.feature_factory import EXTENDED_FEATURES
    from ops.validate_ml_coverage import validate_horizons

    features = pd.DataFrame([dict.fromkeys(EXTENDED_FEATURES, 1.0)])
    features["symbol"] = "AAA.NS"
    features["as_of_date"] = "2026-06-09"
    index = pd.DataFrame({
        "symbol": BENCHMARK_SYMBOL,
        "date": pd.to_datetime(["2026-06-10", "2026-09-09", "2026-09-10"]),
        "close": [100, 99, 110],
    })
    prices = pd.concat([closes, index], ignore_index=True)
    early, audit = validate_horizons(features, prices, date(2026, 9, 9), closes)
    assert early["horizons"]["3"]["mature"] == 0
    assert audit["stock_return_3m"].isna().all()
    tape = closes.astype({"date": "datetime64[us]"})
    complete, audit = validate_horizons(features, prices, date(2026, 9, 10), tape)
    assert complete["horizons"]["3"]["benchmark_matched"] == 1
    assert audit.loc[0, "nifty_return_3m"] == pytest.approx(0.10)
    assert audit.loc[0, "stock_return_3m"] == pytest.approx(0.30)
    assert complete["horizons"]["6"]["mature"] == 0
    assert complete["horizons"]["3"]["walk_forward"]["status"] == "SKIPPED"
    conflict = index.tail(1).assign(close=120)
    unmatched, audit = validate_horizons(features, pd.concat([prices, conflict]), date(2026, 9, 10), closes)
    assert unmatched["horizons"]["3"]["missing_benchmark"] == 1
    assert pd.isna(audit.loc[0, "nifty_return_3m"])
    monkeypatch.setattr("ops.validate_ml_coverage.NSE_RENAMES", {"PREV": ("AAA", "2026-08-01")})
    features["symbol"] = "PREV.NS"
    no_trade, audit = validate_horizons(features, prices, date(2026, 9, 10), closes.iloc[:1])
    assert no_trade["entry_status"] == {"missing_entry": 1}
    assert no_trade["horizons"]["3"]["mature"] == 0
    report, audit = validate_horizons(features, prices, date(2026, 9, 10), closes)
    assert report["renamed_snapshots"] == 1
    assert audit.loc[0, "symbol"] == "PREV.NS"
    assert audit.loc[0, "quote_symbol"] == "AAA.NS"
    assert audit.loc[0, "stock_return_3m"] == pytest.approx(0.30)


def test_pit_feature_series_observes_cutoff_and_report_revisions(tmp_path, monkeypatch):
    from modules.feature_factory import _pit_series

    db = tmp_path / "pit.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE pit_data (symbol TEXT, metric_name TEXT, value REAL, report_date TEXT, as_of_date TEXT)")
        conn.executemany("INSERT INTO pit_data VALUES ('AAA', 'pat', ?, ?, ?)", [
            (10, "2025-09-30", "2025-11-15"),
            (20, "2025-12-31", "2026-02-15"),
            (99, "2025-12-31", "2026-05-15"),
        ])
    monkeypatch.setattr("modules.data_layer.db_utils.get_db_connection", lambda _: sqlite3.connect(db))
    assert _pit_series("AAA.NS", "pat", as_of_date="2026-03-01") == [20, 10]
    assert _pit_series("AAA.NS", "pat", as_of_date="2026-06-01") == [99, 10]


def test_pit_dataset_filters_unverified_legacy_rows(tmp_path, monkeypatch):
    db = tmp_path / "stocks.db"
    with sqlite3.connect(db) as conn:
        conn.execute("""CREATE TABLE fundamentals_pit (
            symbol TEXT, as_of_date TEXT, source_updated_at TEXT, score REAL, price REAL, batch_id TEXT,
            source_as_of_date TEXT
        )""")
        conn.execute("CREATE TABLE multibaggers (symbol TEXT, updated_at TEXT, as_of_date TEXT, score REAL, price REAL)")
        conn.executemany("INSERT INTO fundamentals_pit VALUES (?, ?, ?, ?, ?, ?, ?)", [
            ("AAA.NS", "2026-06-01", "2026-06-02", 75, 100, None, None),
            ("BBB.NS", "2026-06-01", "2026-06-02", 75, 100, None, None),
            ("CCC.NS", "2026-06-02", "2026-06-02", 75, 100, "new-batch", "2026-06-01"),
            ("DDD.NS", "2026-06-02", "2026-06-02", 75, 100, "new-batch", None),
        ])
        conn.execute("INSERT INTO multibaggers VALUES ('AAA.NS', '2026-06-02', '2026-06-01', 75, 100)")
    monkeypatch.setattr("modules.feature_factory.compute_features_batch", lambda df: pd.DataFrame({"score": df["score"]}))
    out = te.load_pit_with_features(str(db))
    assert out["symbol"].tolist() == ["AAA.NS", "CCC.NS"]
    assert (out["as_of_date"] == pd.Timestamp("2026-06-02")).all()
    assert out.attrs["source_rows"] == 4
    assert out.attrs["snapshot_exclusions"]["missing_or_future_source"] == 1


def test_refresh_evidence_screen_uses_the_snapshot_day_and_excludes_sparse_history():
    pit = pd.DataFrame({
        "as_of_date": ["2026-12-29"] * 6,
        "source_as_of_date": ["2026-11-14", None, "2026-06-01", "2026-11-14", "2026-11-14", "2026-11-14"],
        "report_date": [None, None, None, "2026-12-31", None, None],
        "price_history_source": [None] * 5 + ["nse_bhavcopy_sparse"],
        "last_price_date": [None] * 4 + ["2026-12-30", "2026-12-28"],
        "price": [100] * 6,
    })
    filtered, reasons = te._screen_snapshots(pit)
    assert filtered.index.tolist() == [0]
    assert sum(reasons.values()) == 5
    assert reasons["sparse_history"] == reasons["invalid_quote_date"] == 1


def test_sector_features_ranked_per_date_not_across_dates():
    # Same symbol on two dates: the early row must not see the later row's return.
    df = pd.DataFrame({
        "symbol": ["AAA.NS", "BBB.NS", "AAA.NS", "BBB.NS"],
        "as_of_date": ["2026-06-09", "2026-06-09", "2026-09-09", "2026-09-09"],
        "sector": ["IT"] * 4,
        "ret_3m": [10.0, 20.0, 90.0, 5.0],
        "pe_ratio": [10.0, 30.0, 40.0, 40.0],
    })
    feats = compute_features_batch(df)
    assert list(feats["sector_rs_rank"]) == [0.5, 1.0, 1.0, 0.5]
    assert feats["pe_vs_sector_median"].iloc[0] == pytest.approx(10 / 20 - 1)
    assert feats["pe_vs_sector_median"].iloc[2] == pytest.approx(0.0)
