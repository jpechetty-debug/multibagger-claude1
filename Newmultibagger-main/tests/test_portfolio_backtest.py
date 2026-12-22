"""Quarterly portfolio regressions for historical selection and execution."""

import json
import sqlite3
from contextlib import closing
from datetime import date

import pandas as pd
import pytest

from backtest.portfolio_backtest import run_portfolio_backtest
from modules.data_layer import price_history


@pytest.fixture
def inputs(tmp_path):
    history = tmp_path / "stocks.db"
    prices = tmp_path / "pit_store.db"
    listing = tmp_path / "listing"
    listing.mkdir()
    (listing / "nse_listing_dates.csv").write_text(
        "Symbol,Listing_Date,Delisting_Date\n"
        "AAA,2000-01-01,\nBBB,2000-01-01,\nCCC,2000-01-01,\n"
        "LATE,2000-01-01,\nBAD,2000-01-01,\nDELISTED,2000-01-01,2024-03-20\n",
        encoding="utf-8",
    )
    with closing(sqlite3.connect(history)) as conn, conn:
        conn.execute("""CREATE TABLE fundamentals_pit (
            symbol TEXT, as_of_date TEXT, score REAL, price REAL,
            source_updated_at TEXT, batch_id TEXT
        )""")
        conn.executemany("INSERT INTO fundamentals_pit VALUES (?,?,?,?,?,?)", [
            ("AAA.NS", "2024-01-05", 100, 999, None, None),
            ("AAA.NSE", "2024-03-01", 60, 999, None, None),
            ("BBB.NS", "2024-02-01", 90, 999, None, None),
            ("BBB.NS", "2024-03-05", 91, 999, None, None),
            ("CCC.NS", "2024-03-31", 80, 999, None, None),
            ("LATE.NS", "2024-03-01", 100, 999, "2024-04-02 11:00:00", None),
            ("BAD.NS", "2024-03-31", 100, 999, "2024-03-01 11:00:00", None),
            ("DELISTED.NS", "2024-03-01", 100, 999, None, None),
        ])
    with closing(sqlite3.connect(prices)) as conn, conn:
        conn.execute(price_history._DDL)
        conn.executemany("INSERT INTO price_history VALUES (?,?,?)", [
            ("BBB.NS", "2024-03-29", 100),
            ("BBB.NS", "2024-04-01", 50),
            ("BBB.NS", "2024-05-02", 60),
            ("CCC.NS", "2024-04-01", 100),
            ("CCC.NS", "2024-05-02", 90),
            ("^NSEI", "2024-04-01", 200),
            ("^NSEI", "2024-05-02", 220),
        ])
    return {
        "history_db": history, "price_db": prices, "listing_data_dir": listing,
        "report_path": tmp_path / "result.json", "top_n": 2, "forward_months": 1,
        "min_quarters": 1, "as_of_date": "2024-06-01",
    }


def test_selection_prices_and_benchmark_share_sessions(inputs):
    result = run_portfolio_backtest(**inputs)
    assert result.status == "OK"
    assert result.history_rows == 8
    assert result.eligible_history_rows == 7
    assert result.total_quarters == result.benchmark_matched_quarters == 1
    quarter = result.quarters[0]
    assert quarter.decision_date == "2024-03-31"
    assert quarter.selected_symbols == ["BBB.NS", "CCC.NS"]
    assert quarter.n_eligible == 3
    assert quarter.selected_observations["BBB.NS"]["score"] == 91
    assert quarter.entry_date == "2024-04-01"
    assert quarter.exit_date == "2024-05-02"
    assert quarter.n_selected == quarter.n_priced == quarter.n_benchmark_matched == 2
    assert quarter.priced_returns == pytest.approx({"BBB.NS": 0.20, "CCC.NS": -0.10})
    assert quarter.portfolio_return == pytest.approx(0.05)
    assert result.avg_excess_return == pytest.approx(-0.05)
    assert json.loads(inputs["report_path"].read_text()) == result.to_dict()


def test_missing_benchmark_does_not_manufacture_excess(inputs):
    with closing(sqlite3.connect(inputs["price_db"])) as conn, conn:
        conn.execute("DELETE FROM price_history WHERE symbol='^NSEI' AND date='2024-05-02'")
    result = run_portfolio_backtest(**inputs)
    assert result.status == "PARTIAL"
    assert result.benchmark_status == "NO_DATA"
    assert result.avg_return == pytest.approx(0.05)
    assert result.avg_excess_return is None
    assert result.benchmark_matched_quarters == 0
    assert result.quarters[0].benchmark_return is None


def test_missing_holdings_are_reported_without_reweighting(inputs):
    with closing(sqlite3.connect(inputs["price_db"])) as conn, conn:
        conn.execute("DELETE FROM price_history WHERE symbol='CCC.NS' AND date='2024-05-02'")
        # A later quote for CCC may not replace the common exit session.
        conn.execute("INSERT INTO price_history VALUES ('CCC.NS','2024-05-03',110)")
    result = run_portfolio_backtest(**inputs)
    quarter = result.quarters[0]
    assert result.status == "SKIPPED"
    assert quarter.status == "PARTIAL"
    assert quarter.selected_symbols == ["BBB.NS", "CCC.NS"]
    assert quarter.n_priced == 1
    assert quarter.missing_exit_symbols == ["CCC.NS"]
    assert quarter.avg_return == pytest.approx(0.20)
    assert quarter.portfolio_return is None
    assert result.avg_return is None


def test_immature_horizon_overwrites_old_report(inputs):
    assert run_portfolio_backtest(**inputs).status == "OK"
    result = run_portfolio_backtest(**(inputs | {"as_of_date": "2024-04-15"}))
    assert result.status == "SKIPPED"
    assert result.quarters[0].reason == "Holding period has not elapsed"
    assert json.loads(inputs["report_path"].read_text())["status"] == "SKIPPED"


def test_min_quarters_counts_only_complete_holdings(inputs):
    result = run_portfolio_backtest(**(inputs | {"min_quarters": 2}))
    assert result.status == "SKIPPED"
    assert result.total_quarters == 1
    assert result.avg_return is None


def test_price_refresh_seeds_benchmark_and_each_new_ticker(tmp_path, monkeypatch):
    db = tmp_path / "pit_store.db"
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(price_history._DDL)
        conn.execute("INSERT INTO price_history VALUES ('AAA.NS','2024-04-01',100)")
    monkeypatch.setattr(price_history, "_universe", lambda: (["AAA.NS", "BBB.NS"], date(2024, 1, 1)))
    monkeypatch.setattr(price_history, "get_db_connection", lambda _: sqlite3.connect(db))
    calls = []

    def download(symbols, **kwargs):
        calls.append((symbols, kwargs["start"], kwargs["auto_adjust"]))
        if symbols == ["AAA.NS"]:
            closes = pd.DataFrame({"AAA.NS": [100, 101]}, index=pd.to_datetime(["2024-04-01", "2024-04-02"]))
        else:
            closes = pd.DataFrame({s: [101] for s in symbols}, index=pd.to_datetime(["2024-04-02"]))
        return pd.concat({"Close": closes}, axis=1)

    monkeypatch.setattr("yfinance.download", download)
    assert price_history.update_price_history() == 4
    assert calls == [
        (["BBB.NS", "^NSEI"], "2024-01-01", True),
        (["AAA.NS"], "2024-04-01", True),
    ]
    assert set(price_history.load_closes(str(db)).symbol) == {"AAA.NS", "BBB.NS", "^NSEI"}


def test_price_refresh_rebuilds_adjustment_basis_after_split(tmp_path, monkeypatch):
    db = tmp_path / "pit_store.db"
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(price_history._DDL)
        conn.executemany("INSERT INTO price_history VALUES (?,?,?)", [
            ("AAA.NS", "2024-01-01", 100), ("AAA.NS", "2024-01-02", 110),
        ])
    monkeypatch.setattr(price_history, "_universe", lambda: (["AAA.NS"], date(2024, 1, 1)))
    monkeypatch.setattr(price_history, "get_db_connection", lambda _: sqlite3.connect(db))
    starts = []

    def download(symbols, **kwargs):
        starts.append(kwargs["start"])
        dates = ["2024-01-01", "2024-01-02", "2024-01-03"]
        adjusted = pd.DataFrame({"AAA.NS": [50, 55, 60]}, index=pd.to_datetime(dates))
        return pd.concat({"Close": adjusted.loc[kwargs["start"]:]}, axis=1)

    monkeypatch.setattr("yfinance.download", download)
    assert price_history.update_price_history(symbols=["AAA.NS"]) == 3
    assert starts == ["2024-01-02", "2024-01-01"]
    closes = price_history.load_closes(str(db)).sort_values("date")
    assert closes["close"].tolist() == [50, 55, 60]


def test_current_picks_report_is_trailing_and_requires_full_coverage(tmp_path, monkeypatch, capsys):
    from scripts.internal.backtest_picks import backtest_picks

    (tmp_path / "screener_results.csv").write_text(
        "Symbol,Score\nAAA.NS,80\nBBB.NS,95\nBBB.NS,90\n", encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)

    def download(symbols, **kwargs):
        assert symbols == ["BBB.NS", "AAA.NS", "^NSEI"]
        assert kwargs["auto_adjust"] is True
        closes = pd.DataFrame(
            {"AAA.NS": [100, 110], "BBB.NS": [100, None], "^NSEI": [200, 210]},
            index=pd.to_datetime(["2024-01-01", "2024-12-31"]),
        )
        return pd.concat({"Close": closes}, axis=1)

    monkeypatch.setattr("yfinance.download", download)
    backtest_picks()
    output = capsys.readouterr().out
    assert "Retrospective selection" in output
    assert "Price coverage: 1/2 picks" in output
    assert "Portfolio return: unavailable" in output
