"""Offline outcomes use a fixed known decision and matched NSE sessions."""

import pandas as pd
import pytest

from backtest.shortlist_replay import BENCHMARK_SYMBOL, forward_returns, summarize

DAYS = list(pd.bdate_range("2025-01-01", periods=255).date)
SIGNAL = {"symbol": "ABC.NS", "date": DAYS[0].isoformat(), "status": "READY"}


def closes():
    return pd.DataFrame([
        (symbol, DAYS[i], price) for symbol, quotes in {
            "ABC.NS": {0: 50, 1: 100, 64: 120, 65: 999, 127: 150, 253: 110},
            BENCHMARK_SYMBOL: {0: 1000, 1: 2000, 64: 2200, 65: 5000, 127: 2300, 253: 2400},
        }.items() for i, price in quotes.items()
    ], columns=["symbol", "date", "close"])


def test_next_session_matched_horizons_and_two_sided_friction():
    results = forward_returns([SIGNAL], closes(), DAYS, cutoff=DAYS[-1], cost_bps=10)
    assert [row["entry"] for row in results] == [DAYS[1].isoformat()] * 3
    assert [row["exit"] for row in results] == [DAYS[i].isoformat() for i in (64, 127, 253)]
    assert results[0]["net_pct"] == pytest.approx((1.2 * 0.999 / 1.001 - 1) * 100)
    assert results[0]["benchmark_pct"] == pytest.approx(10)
    assert results[0]["excess_pp"] == pytest.approx(results[0]["net_pct"] - 10)
    assert results[-1]["excess_pp"] < 0


def test_ready_tracks_drawdown_stop_and_benchmark_only_at_available_sessions():
    from backtest.shortlist_replay import ready_progress

    # A split-adjusted decision price of 50 and an original stop 8% below
    # the decision close imply a comparable adjusted threshold of 46.
    signal = {**SIGNAL, "quote_date": SIGNAL["date"], "stop_fraction": 0.92}
    prices = pd.DataFrame([
        (symbol, day, value)
        for symbol, series in {
            "ABC.NS": [50, 50, 60, 45] + [55] * 61,
            BENCHMARK_SYMBOL: [100] * 64 + [120],
        }.items() for day, value in zip(DAYS, series, strict=False)
    ], columns=["symbol", "date", "close"])

    def track(end, tape=prices, cost_bps=0):
        states = forward_returns([signal], tape, DAYS, cutoff=end, cost_bps=cost_bps)
        return ready_progress(states, tape, DAYS, end, cost_bps=cost_bps)[0]

    before = track(DAYS[0])
    assert before["mark"] is None
    assert before["entry"] is None and not before["entry_priced"]
    assert not before["benchmark_entry_priced"] and not before["latest_close_missing"]
    matched = track(DAYS[1])
    assert matched["mark"]["stock_entry"] == 50 and "net_pct" not in matched["mark"]
    mark = track(DAYS[2], cost_bps=15)["mark"]
    assert mark["as_of"] == DAYS[2].isoformat()
    assert mark["stock_close"] == 60 and mark["benchmark_close"] == 100
    assert mark["net_pct"] == pytest.approx(100 * (1.2 * 0.9985 / 1.0015 - 1))
    assert mark["benchmark_pct"] == 0 and mark["excess_pp"] == mark["net_pct"]
    missing = track(DAYS[2], prices.drop(index=2))["mark"]
    assert missing["as_of"] == DAYS[2].isoformat() and missing["stock_close"] is None
    assert "net_pct" not in missing
    no_benchmark = prices[~((prices["symbol"] == BENCHMARK_SYMBOL) & (prices["date"] == DAYS[2]))]
    assert "net_pct" not in track(DAYS[2], no_benchmark)["mark"]
    assert "net_pct" not in track(DAYS[2], prices.drop(index=1))["mark"]
    assert track(DAYS[253])["mark"] is None
    assert matched["entry_priced"] and matched["benchmark_entry_priced"]
    no_index = track(DAYS[1], prices[prices["symbol"] != BENCHMARK_SYMBOL])
    assert no_index["entry_priced"] and not no_index["benchmark_entry_priced"]
    assert not no_index["latest_close_missing"]
    assert track(DAYS[2], prices.drop(index=2))["latest_close_missing"]
    assert before["windows"][0]["drawdown_pct"] is None
    partial = track(DAYS[2])["windows"][0]
    assert partial["elapsed"] == 1 and partial["stop_breach"] is None
    assert "net_pct" not in partial and "loss" not in partial
    done, pending, _ = track(DAYS[64])["windows"]
    assert done["drawdown_pct"] == -25 and done["stop_breach"] == DAYS[3].isoformat()
    assert done["lagged"] and not done["loss"]
    assert done["net_pct"] == pytest.approx(10) and done["benchmark_pct"] == pytest.approx(20)
    assert pending["status"] == "pending" and "excess_pp" not in pending
    gap = track(DAYS[64], prices.drop(index=2))["windows"][0]
    assert gap["missing_closes"] == 1
    assert gap["drawdown_pct"] is None and gap["stop_breach"] is None
    assert gap["status"] == "complete"
    missing_entry = track(DAYS[64], prices.drop(index=1))
    assert not missing_entry["entry_priced"] and missing_entry["windows"][0]["status"] == "incomplete"
    assert "loss" not in missing_entry["windows"][0]


def test_no_lookahead_for_unfinished_exits_or_future_signals():
    future = {**SIGNAL, "date": DAYS[-1].isoformat()}
    results = forward_returns([SIGNAL, future], closes(), DAYS, cutoff=DAYS[63])
    assert len(results) == 3
    assert all(row["outcome"] == "pending" and "net_pct" not in row for row in results)
    assert all(row["net_pct"] is None for row in summarize(results))


@pytest.mark.parametrize("symbol", ["ABC.NS", BENCHMARK_SYMBOL])
def test_missing_exact_exit_invalidates_entire_cohort(symbol):
    data = closes()
    data = data.loc[~((data.symbol == symbol) & (data.date == DAYS[64]))]
    other = {**SIGNAL, "symbol": "OTHER.NS"}
    data = pd.concat([data, closes().loc[lambda x: x.symbol == "ABC.NS"].assign(symbol="OTHER.NS")])
    results = forward_returns([SIGNAL, other], data, DAYS, cutoff=DAYS[64])
    assert results[0]["outcome"] == "incomplete"
    assert results[0]["missing_benchmark"] is (symbol == BENCHMARK_SYMBOL)
    cohort = summarize(results)[1]
    assert cohort["incomplete_dates"] == 1 and cohort["complete_dates"] == 0
    assert cohort["net_pct"] is None


def test_phase_11_comparison_excludes_watch_from_ready():
    filtered = {**SIGNAL, "symbol": "FILTERED.NS", "status": "WATCH"}
    data = closes()
    data = pd.concat([data, data.loc[data.symbol == "ABC.NS"].assign(symbol="FILTERED.NS", close=50)])
    outcomes = forward_returns([SIGNAL, filtered], data, DAYS, cutoff=DAYS[64], cost_bps=0)
    from backtest.shortlist_replay import paired_risk_comparison

    comparison = paired_risk_comparison(outcomes)
    assert comparison[0]["mean_risk_filter_delta_pp"] == pytest.approx(10)
    assert comparison[1]["mean_risk_filter_delta_pp"] is None
    before, ready = summarize(outcomes)[:2]
    assert before["signals"] == 2 and before["net_pct"] == 10
    assert ready["signals"] == 1 and ready["net_pct"] == 20
    assert ready["excess_pp"] == 10 and ready["beat_benchmark_pct"] == 100


def test_raw_score_diagnostic_honors_capture_and_ties():
    import sqlite3
    from contextlib import closing

    from backtest.shortlist_replay import score_baseline
    from db.repository import _ensure_fundamentals_pit_table

    with closing(sqlite3.connect(":memory:")) as conn:
        _ensure_fundamentals_pit_table(conn)
        conn.executemany("""
            INSERT INTO fundamentals_pit (symbol, score, as_of_date, source_updated_at)
            VALUES (?, ?, ?, ?)
        """, [(f"S{i:04}", 75, "2025-01-02", "2025-01-02") for i in range(1000)]
             + [("LATER", 100, "2025-01-02", "2025-01-07"), ("PARTIAL", 90, "2025-01-03", "2025-01-03")])
        assert score_baseline(conn, DAYS[0]) == []
        selection = score_baseline(conn, DAYS[10])
        assert [row["symbol"] for row in selection] == [f"S{i:04}" for i in range(10)]
        assert all(row["status"] == "SCORE_ONLY" for row in selection)
        conn.execute("UPDATE fundamentals_pit SET score=0 WHERE symbol LIKE 'S%'")
        assert score_baseline(conn, DAYS[10]) == []  # No ranking evidence on an all-zero capture.


def test_auto_replay_preserves_prior_files_on_late_index_or_partial_tape(tmp_path, monkeypatch):
    from backtest import shortlist_replay as replay

    directory = tmp_path / "models"
    directory.mkdir()
    cache = directory / "shortlist_closes.csv"
    saved = directory / "shortlist_replay.json"
    prior = "date,symbol,close\n2025-01-02,ABC.NS,100\n"
    cache.write_text(prior)
    saved.write_text("{}")
    result = {"last_benchmark_close": "2025-01-02"}

    def partial(*args, cache, **kwargs):
        cache.write_text("date,symbol,close\n2025-01-03,ABC.NS,110\n")
        return result

    monkeypatch.setattr(replay, "report", partial)
    for session, error in (("2025-01-02", "Nifty"), ("2025-01-03", "lost prior")):
        result["last_benchmark_close"] = session
        with pytest.raises(ValueError, match=error):
            replay.save_report(tmp_path / "stocks.db", DAYS[2], refresh=True, require_session=True)
        assert cache.read_text() == prior and saved.read_text() == "{}"


def test_price_cache_preserves_adjustment_basis_and_historical_cutoff(tmp_path, monkeypatch):
    from backtest import shortlist_replay as replay

    cache = tmp_path / "closes.csv"
    wide = closes().pivot(index="date", columns="symbol", values="close")
    wide.index = pd.to_datetime(wide.index)
    monkeypatch.setattr(replay, "_download_closes", lambda tickers, start: wide)
    prices = replay.evaluation_prices([SIGNAL], DAYS[-1], refresh=True, cache=cache)
    assert prices.date.max().date() == DAYS[253]
    earlier = replay.evaluation_prices([SIGNAL], DAYS[64], refresh=False, cache=cache)
    assert earlier.date.max().date() == DAYS[64]
    prior = cache.read_bytes()
    monkeypatch.setattr(replay, "_download_closes", lambda tickers, start: pd.DataFrame())
    with pytest.raises(ValueError, match="Benchmark"):
        replay.evaluation_prices([SIGNAL], DAYS[64], refresh=True, cache=cache)
    assert cache.read_bytes() == prior


def test_watch_tracker_keeps_prior_evidence_across_partial_scans(monkeypatch):
    from backtest import shortlist_replay as replay

    def observed(status, quote, reasons):
        return {"symbol": "ABC.NS", "pick_status": status, "last_price_date": quote, "pick_reasons": reasons,
                "entry_setup": "WAIT_FOR_VOLUME" if reasons else "CONFIRMED_BREAKOUT",
                "pick_timing_ok": not reasons, "pre_risk_ready": status == "READY", "pick_score": 75,
                "setup_risk_ok": True}

    days = DAYS[:5]
    watch = observed("WATCH", days[0].isoformat(), ["Low volume"])
    ready = observed("READY", days[3].isoformat(), ["All checks passed"])
    failed = observed("OUTSIDE_SCREEN", days[4].isoformat(), ["Sales declined"])
    peer = {"symbol": "PEER.NS", "pick_status": "WATCH"}
    scans = [
        (days[0], [watch, peer], {watch["symbol"]: {"updated_at": str(days[0])}}, 1),
        (days[1], [watch], {watch["symbol"]: {"updated_at": str(days[1])}}, 1),
        (days[2], [peer], {"OTHER.NS": {"updated_at": str(days[2])}}, 1),
        (days[3], [ready], {ready["symbol"]: {"updated_at": str(days[3])}}, 1),
        (days[4], [failed], {failed["symbol"]: {"updated_at": str(days[4])}}, 1),
    ]
    monkeypatch.setattr(replay, "capture_days", lambda conn, cutoff: (item for item in scans if item[0] <= cutoff))
    monkeypatch.setattr(replay, "rank_current_picks", lambda universe, reference_date: universe)
    start, _ = replay.decisions(None, days[2])
    first, = start["watch_progress"]
    assert first["quote_count"] == 1 and first["scan_count"] == 2
    assert first["first_ready"] is None and first["latest"]["scan_date"] == str(days[1])
    confirmed, trades = replay.decisions(None, days[3])
    stock, = confirmed["watch_progress"]
    assert stock["first_ready"] == str(days[3])
    assert stock["latest"]["checks"] == [] and stock["previous"]["checks"] == ["Low volume"]
    assert len(trades) == 1
    end, trades = replay.decisions(None, days[4])
    final, = end["watch_progress"]
    assert final["first_ready"] == str(days[3])
    assert final["previous"]["status"] == "READY" and final["latest"]["status"] == "OUTSIDE_SCREEN"
    assert final["scan_count"] == 4 and final["quote_count"] == 3
    assert len(trades) == 1
