"""Offline tests for bhavcopy-based price history (modules/adapters/bhavcopy_history.py)."""

from datetime import date, timedelta

import pandas as pd
import pytest

import modules.adapters.bhavcopy_history as bh


def _day(d: date, rows: list[tuple]) -> None:
    pd.DataFrame(
        rows, columns=["symbol", "series", "Open", "High", "Low", "Close", "PrevClose", "Volume"]
    ).to_csv(bh._day_file(d), index=False)


@pytest.fixture
def cache(tmp_path, monkeypatch):
    monkeypatch.setattr(bh, "HISTORY_DIR", tmp_path)
    monkeypatch.setattr(bh, "_panel", None)
    monkeypatch.setattr(bh, "_panel_files", frozenset())
    today = date(2026, 10, 6)
    monkeypatch.setattr(bh, "_today_ist", lambda: today)
    days = [today - timedelta(days=i) for i in range(30, 0, -1) if (today - timedelta(days=i)).weekday() < 5]
    monkeypatch.setattr(bh, "_trading_days", lambda s, e: [d for d in days if s <= d <= e])
    return days


def test_back_adjust_bonus_keeps_series_continuous():
    idx = pd.date_range("2026-01-01", periods=4)
    df = pd.DataFrame(
        {"Open": [200, 210, 105, 110], "High": [200, 210, 105, 110], "Low": [200, 210, 105, 110],
         "Close": [200.0, 210.0, 105.0, 110.0], "PrevClose": [195, 200, 105, 105],  # 1:1 bonus on day 3
         "Volume": [100.0, 100.0, 200.0, 200.0]},
        index=idx,
    )
    out = bh._back_adjust(df)
    assert list(out["Close"]) == pytest.approx([100.0, 105.0, 105.0, 110.0])
    assert list(out["Volume"]) == pytest.approx([200.0, 200.0, 200.0, 200.0])


def test_back_adjust_ignores_rounding_noise():
    idx = pd.date_range("2026-01-01", periods=3)
    df = pd.DataFrame(
        {"Open": [100, 101, 102], "High": [100, 101, 102], "Low": [100, 101, 102],
         "Close": [100.0, 101.0, 102.0], "PrevClose": [99.0, 100.05, 101.0], "Volume": [1.0, 1.0, 1.0]},
        index=idx,
    )
    assert list(bh._back_adjust(df)["Close"]) == [100.0, 101.0, 102.0]


def test_get_history_shape_and_filters(cache):
    for i, d in enumerate(cache):
        _day(d, [
            ("TCS", "EQ", 100 + i, 101 + i, 99 + i, 100.0 + i, 99.0 + i, 1000),
            ("SGBJUN28", "GB", 1, 1, 1, 1.0, 1.0, 1),  # non-equity series dropped
        ])
    hist = bh.get_history("TCS.NS", period="1mo")
    assert list(hist.columns) == ["Open", "High", "Low", "Close", "Volume"]
    assert isinstance(hist.index, pd.DatetimeIndex) and hist.index.is_monotonic_increasing
    assert hist["Close"].iloc[-1] == 100.0 + len(cache) - 1
    assert bh.get_history("SGBJUN28", period="1mo").empty
    assert bh.get_history("TCS.BO").empty and bh.get_history("^NSEI").empty


def test_market_wide_prev_close_jump_is_a_gap_not_a_split(cache):
    """A missing session file makes every symbol's PrevClose disagree on one date."""
    gap_day = cache[10]
    for i, d in enumerate(cache):
        rows = []
        for n in range(60):
            # Market moved +5 in an uncached session just before gap_day, so on
            # gap_day NSE's PrevClose (that session's close) != our cached close.
            close = 100.0 + n + (5 if i >= 10 else 0)
            rows.append((f"S{n}", "EQ", close, close, close, close, close, 10))
        _day(d, rows)
    hist = bh.get_history("S0.NS", period="1mo")
    assert hist["Close"].iloc[0] == pytest.approx(100.0)  # not rescaled by a fake split
    assert pd.Timestamp(gap_day) in bh._gap_dates


def test_get_history_empty_when_stale(cache):
    for d in cache[:5]:  # cache stops ~3 weeks before "today"
        _day(d, [("TCS", "EQ", 1, 1, 1, 1.0, 1.0, 1)])
    assert bh.get_history("TCS.NS", period="1mo").empty


def test_get_history_empty_when_window_not_covered(cache):
    for d in cache:
        _day(d, [("TCS", "EQ", 1, 1, 1, 1.0, 1.0, 1)])
    assert bh.get_history("TCS.NS", period="1y").empty  # only ~1 month cached


def test_fresh_market_cache_does_not_verify_a_stock_missing_recent_sessions(cache):
    for d in cache:
        rows = [("OTHER", "EQ", 10, 11, 9, 10, 10, 100)]
        if d != cache[-2]:
            rows.append(("TCS", "EQ", 10, 11, 9, 10, 10, 100))
        _day(d, rows)
    assert bh.get_history("OTHER.NS", period="1mo").shape[0] == len(cache)
    assert bh.get_history("TCS.NS", period="1mo").empty


def test_new_listing_can_use_complete_history_since_listing(cache, monkeypatch):
    listed = cache[8]
    monkeypatch.setattr(bh, "_listing_dates", lambda: {"IPO": pd.Timestamp(listed)})
    for d in cache:
        rows = [("OTHER", "EQ", 10, 11, 9, 10, 10, 100)]
        if d >= listed:
            rows.append(("IPO", "EQ", 10, 11, 9, 10, 10, 100))
        _day(d, rows)
    result = bh.get_history("IPO.NS", period="1y")
    assert len(result) == len(cache) - 8
    assert result.index[0].date() == listed


def test_market_returns_align_and_adjust_without_future_prices(monkeypatch):
    sessions = pd.bdate_range("2026-01-01", periods=127)
    frame = pd.DataFrame({"Date": sessions, "symbol": "ABC", "Close": [200] * 70 + [100] * 55 + [110, 550],
                          "PrevClose": [200] * 70 + [100] * 56 + [110]})
    frame["Low"] = frame["Close"] - 2
    frame.loc[105, "Low"] = 85
    frame.loc[125, "Low"] = 65
    incomplete = frame.drop(index=12).assign(symbol="GAP")
    panel = pd.concat([frame, incomplete])
    monkeypatch.setattr(bh, "_load_panel", lambda: panel)
    monkeypatch.setattr(bh, "_gap_dates", frozenset())
    monkeypatch.setattr(bh, "_trading_days", lambda start, end: sessions[:126].date)
    reference = sessions[-2].date()
    end, returns = bh.market_returns(reference)
    assert end == reference
    assert list(returns.index) == ["ABC"]
    assert list(returns.loc["ABC"]) == pytest.approx([110, 0.1, 0.1, 85])
    # A missing low invalidates the range without changing the relative ranks.
    panel.loc[panel["Date"] == sessions[114], "Low"] = float("nan")
    _, missing = bh.market_returns(reference)
    assert pd.isna(missing.at["ABC", "prior_low_20d"])
    assert missing.at["ABC", "r3"] == pytest.approx(0.1)
    assert bh.market_returns(reference + timedelta(days=10))[1].empty
    monkeypatch.setattr(bh, "_gap_dates", frozenset([sessions[65]]))
    assert bh.market_returns(reference)[1].empty


def test_sparse_coverage_keeps_actual_sessions_and_requires_recent_quotes(cache, monkeypatch):
    days = [cache[-1] - timedelta(days=i) for i in range(89, -1, -1)]
    monkeypatch.setattr(bh, "_trading_days", lambda s, e: [d for d in days if s <= d <= e])
    for i, d in enumerate(days):
        rows = [("INDEXCO", "EQ", 50, 51, 49, 50, 50, 200)]
        if i % 3:
            rows.append(("THIN", "SM", 10, 12, 9, 10, 10, 20))
        if i < 75:
            rows.append(("OLD", "SM", 10, 12, 9, 10, 10, 20))
        _day(d, rows)
    assert bh.get_history("THIN.NS", "3mo").empty
    tape = bh.get_history("THIN.NS", "3mo", observed_only=True)
    assert len(tape) == 60
    assert tape.attrs["source"] == "nse_bhavcopy_sparse"
    assert bh.get_history("OLD.NS", "3mo", observed_only=True).empty
    panel = bh._load_panel().copy()
    monkeypatch.setattr(bh, "_load_panel", lambda: panel)
    last = (panel["symbol"] == "THIN") & (panel["Date"] == pd.Timestamp(days[-1]))
    panel.loc[last, "Volume"] = 0
    assert bh.get_history("THIN.NS", "3mo", observed_only=True).empty
    panel.loc[last, ["Volume", "High"]] = [20, 9]
    assert bh.get_history("THIN.NS", "3mo", observed_only=True).empty


def test_active_symbols_preserve_merger_history_and_deduplicate_renames(monkeypatch):
    import ticker_list
    from modules import symbol_utils

    monkeypatch.setattr(ticker_list, "STOCK_LIST", [
        "AKZOINDIA.NS", "JSWDULUX.NS", "HDFC.NS", "HDFC.BO", "HDFCBANK.NS",
        "GSPL.NS", "CIGNITITEC.NS", "JBCHEPHARM.NS", "DRAGARWQ.NS",
        "IBULHSGFIN.NS", "SAMMAANCAP.NS", "FOCE.NS", "SURANI.NS",
    ])
    assert symbol_utils.active_scan_symbols() == [
        "JSWDULUX.NS", "HDFC.BO", "HDFCBANK.NS", "SAMMAANCAP.NS", "FOCE.NS", "SINGLON.NS",
    ]
    assert symbol_utils.canonical_symbol("HDFC.NS") == "HDFC.NS"


def test_rename_joins_only_verified_nonoverlapping_price_history(cache, monkeypatch):
    from modules import symbol_utils
    import ticker_list

    monkeypatch.setattr(symbol_utils, "NSE_RENAMES", {"OLD": ("NEW", cache[10].isoformat())})
    monkeypatch.setattr(ticker_list, "STOCK_LIST", ["OLD.NS", "NEW.NS", "OLD.BO"])
    assert symbol_utils.active_scan_symbols() == ["NEW.NS", "OLD.BO"]
    for i, d in enumerate(cache):
        actual = "OLD" if i < 10 else "NEW"
        other = "NEW" if i < 10 else "OLD"
        _day(d, [(actual, "EQ", 20, 21, 19, 20, 20, 500), (other, "EQ", 100, 101, 99, 100, 100, 500)])
    history = bh.get_history("NEW.NS", "1mo")
    assert history["Close"].tolist() == [20] * len(cache)
