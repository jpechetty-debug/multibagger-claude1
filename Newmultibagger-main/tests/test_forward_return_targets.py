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
    assert te.build_training_targets(pit, horizon_months=3).empty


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
            symbol TEXT, as_of_date TEXT, source_updated_at TEXT, score REAL, price REAL, batch_id TEXT
        )""")
        conn.execute("CREATE TABLE multibaggers (symbol TEXT, updated_at TEXT, as_of_date TEXT, score REAL, price REAL)")
        conn.executemany("INSERT INTO fundamentals_pit VALUES (?, ?, ?, ?, ?, ?)", [
            ("AAA.NS", "2026-06-01", "2026-06-02", 75, 100, None),
            ("BBB.NS", "2026-06-01", "2026-06-02", 75, 100, None),
            ("CCC.NS", "2026-06-02", "2026-06-02", 75, 100, "new-batch"),
        ])
        conn.execute("INSERT INTO multibaggers VALUES ('AAA.NS', '2026-06-02', '2026-06-01', 75, 100)")
    monkeypatch.setattr("modules.feature_factory.compute_features_batch", lambda df: pd.DataFrame({"score": df["score"]}))
    out = te.load_pit_with_features(str(db))
    assert out["symbol"].tolist() == ["AAA.NS", "CCC.NS"]
    assert (out["as_of_date"] == pd.Timestamp("2026-06-02")).all()
    assert out.attrs["source_rows"] == 3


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
