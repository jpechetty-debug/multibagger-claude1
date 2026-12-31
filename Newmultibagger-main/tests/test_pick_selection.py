from datetime import date

import pandas as pd
import pytest

from modules.pick_selection import evaluate_pick, rank_current_picks


TODAY = date(2026, 12, 21)


@pytest.fixture
def candidate():
    return {
        "symbol": "GROW.NS", "sector": "Tech", "price": 100, "atr": 2, "score": 76, "rating": "Buy",
        "as_of_date": "2026-11-14", "updated_at": "2026-12-21",
        "ret_3m": 0.18, "ret_6m": 0.40, "rs_rating": 1.25,
        "sales_growth": 30, "roe": 20, "debt_equity": 0.4, "cfo_pat_ratio": 1.1,
        "market_cap_cr": 2000, "pe_ratio": 30, "peg_ratio": 1.1,
        "data_confidence": 95, "pledge_pct": 0, "rsi": 60, "technical_signal": "Bullish",
        "pledge_report_date": "2026-09-30", "pledge_published_date": "2026-10-21",
        "pledge_source": "nse_pledge_disclosure", "price_history_source": "nse_bhavcopy",
        "last_price_date": "2026-12-18", "history_bars_1y": 250, "avg_volume_10d": 1_000_000,
        "sma_20": 98, "sma_50": 94, "sma_200": 80, "sma_50_change_20d": 5,
        "prior_high_20d": 103, "prior_low_5d": 97, "volume_ratio_20d": 1.3, "previous_close": 99,
        "quarter_end": "2026-09-30", "quarterly_as_of_date": "2026-11-14",
        "quarterly_source": "screener_in", "quarterly_date_estimated": True,
        "quarterly_sales_yoy": 20, "quarterly_sales_yoy_prev": 15,
        "earnings_velocity_yoy": 30, "quarterly_pat_yoy_prev": 20,
        "quarterly_pat_cr": 130, "quarterly_pat_year_ago_cr": 100,
        "quarterly_operating_margin": 16, "quarterly_operating_margin_year_ago": 15,
        "quarterly_net_margin": 12, "quarterly_net_margin_year_ago": 11,
    }


@pytest.fixture
def universe(monkeypatch):
    peers = [{"symbol": f"P{i}.NS", "sector": "Tech" if i < 5 else "Finance"} for i in range(30)]
    prices = pd.DataFrame({"close": 100, "r3": [0.1] * 5 + [0.0] * 25, "r6": [0.2] * 5 + [0.0] * 25},
                          index=[f"P{i}" for i in range(30)])
    prices.loc["GROW"] = [100, 0.18, 0.40]
    prices["prior_low_20d"] = 89.0
    monkeypatch.setattr("modules.leadership.market_returns", lambda day: (date(2026, 12, 18), prices))
    return peers, prices


def test_momentum_growth_prioritized_over_raw_score(candidate, universe):
    weak = {**candidate, "symbol": "WEAK.NS", "score": 97, "ret_3m": -0.1}
    ranked = rank_current_picks([weak, candidate, *universe[0]], reference_date=TODAY)[:2]
    assert [row["symbol"] for row in ranked] == ["GROW.NS", "WEAK.NS"]
    assert [row["pick_rank"] for row in ranked] == [1, 2]
    assert ranked[0]["pick_status"] == "READY"
    assert ranked[0]["signal_action"] == "BUY"
    assert ranked[1]["pick_status"] == "OUTSIDE_SCREEN"
    assert ranked[1]["signal_action"] == "WATCH"


@pytest.mark.parametrize("field, value", [
    ("pledge_pct", None), ("avg_volume_10d", None), ("last_price_date", None),
    ("last_price_date", "2026-12-01"), ("last_price_date", "2026-12-22"),
    ("history_bars_1y", 40), ("rsi", 85), ("as_of_date", None),
    ("pledge_source", None), ("pledge_report_date", "2026-06-30"), ("price_history_source", None),
    ("price_history_source", "nse_bhavcopy_sparse"),
    ("quarter_end", None), ("quarterly_source", None), ("quarterly_as_of_date", "2026-12-22"),
    ("quarterly_sales_yoy_prev", None), ("quarterly_operating_margin", None),
    ("quarterly_operating_margin", 13), ("quarterly_net_margin", 9),
    ("sma_200", None), ("volume_ratio_20d", None), ("prior_low_5d", None),
])
def test_missing_evidence_or_overextended_entry_is_watch(candidate, field, value):
    result = evaluate_pick({**candidate, field: value}, TODAY)
    assert result["pick_status"] == "WATCH"
    assert result["signal_action"] == "WATCH"
    assert result["pick_score"] is not None


@pytest.mark.parametrize("changes", [
    {"avg_volume_10d": 1000}, {"pledge_pct": 3}, {"pe_ratio": 90},
    {"pe_ratio": 45, "peg_ratio": None}, {"pe_ratio": 0}, {"rs_rating": None},
    {"data_quality_flags": "mock_history"}, {"data_confidence": 60},
    {"data_quality_flags": "pe_ratio_clamped_high"}, {"price": None},
    {"earnings_velocity_yoy": -20}, {"quarterly_sales_yoy": 5}, {"quarterly_pat_cr": -10},
])
def test_known_quality_failure_rejects_shortlist(candidate, changes):
    result = evaluate_pick({**candidate, **changes}, TODAY)
    assert result["pick_status"] == "OUTSIDE_SCREEN"
    assert result["signal_action"] != "BUY"
    assert result["pick_score"] is None


def test_ranking_consistent_when_input_order_changes(candidate):
    first = {**candidate, "symbol": "AAA.NS"}
    second = {**candidate, "symbol": "ZZZ.NS", "ml_rank_score": 100}
    ranked = rank_current_picks([second, first], reference_date=TODAY)
    assert [item["symbol"] for item in ranked] == ["AAA.NS", "ZZZ.NS"]


def test_fresh_candidate_with_better_entry_timing_precedes_overextended(candidate):
    first = {**candidate, "symbol": "TIMELY.NS", "pledge_pct": None}
    second = {**first, "symbol": "STRETCHED.NS", "ret_3m": 0.5, "rsi": 88}
    ranked = rank_current_picks([second, first], reference_date=TODAY)
    assert [item["symbol"] for item in ranked] == ["TIMELY.NS", "STRETCHED.NS"]


def test_unavailable_benchmark_and_valuation_are_not_fabricated():
    from scripts.internal.screener import rating_for_score, relative_strength

    assert relative_strength(20, None) is None
    assert rating_for_score(90, None) == "Buy"


@pytest.mark.parametrize("flag", ["0", "1", 0, 1])
def test_quarterly_flags_match_across_sqlite_and_duckdb(candidate, universe, flag):
    peers, _ = universe
    stock = {**candidate, "quarterly_date_estimated": flag}
    ready = rank_current_picks([stock, *peers], reference_date=TODAY)[0]
    assert ready["pick_status"] == "READY"
    assert ready["remaining_checks"] == []
    weak = {**stock, "earnings_velocity_yoy": 5}
    assert evaluate_pick(weak, TODAY)["pick_status"] == "OUTSIDE_SCREEN"
    unknown = evaluate_pick({**stock, "quarterly_date_estimated": "maybe"}, TODAY)
    assert "earnings" in unknown["remaining_checks"]


def test_verified_watch_precedes_a_higher_scoring_unverified_setup(candidate, universe):
    peers, prices = universe
    prices.loc["PENDING"] = [100, 0.18, 0.40, 89]
    verified = {**candidate, "score": 65, "rsi": 80}
    pending = {**candidate, "symbol": "PENDING.NS", "score": 95, "pledge_source": None}
    first, second = rank_current_picks([pending, verified, *peers], reference_date=TODAY)[:2]
    assert first["pick_score"] < second["pick_score"]
    assert first["pick_evidence_ok"] and not second["pick_evidence_ok"]
    assert first["remaining_checks"] == ["entry"]
    assert second["remaining_checks"] == ["screen"]
    assert first["pick_status"] == second["pick_status"] == "WATCH"
    assert first["signal_action"] == second["signal_action"] == "WATCH"


def test_quarterly_acceleration_and_margin_expansion_improve_rank(candidate, universe):
    stronger = {**candidate, "symbol": "ACCEL.NS", "quarterly_sales_yoy": 30,
                "earnings_velocity_yoy": 40, "quarterly_operating_margin": 18}
    slower = {**candidate, "symbol": "SLOW.NS", "quarterly_sales_yoy_prev": 30,
              "quarterly_pat_yoy_prev": 40}
    peers, prices = universe
    prices.drop(index="GROW", inplace=True)
    prices.loc["ACCEL"] = prices.loc["SLOW"] = [100, 0.18, 0.40, 89]
    ranked = rank_current_picks([slower, stronger, *peers], reference_date=TODAY)
    assert ranked[0]["symbol"] == "ACCEL.NS"
    assert ranked[0]["pick_status"] == "READY"
    assert ranked[1]["pick_status"] == "WATCH"
    assert ranked[0]["quarterly_growth_score"] > ranked[1]["quarterly_growth_score"]
    assert ranked[0]["quarterly_operating_margin_delta"] == 3


def test_turnaround_needs_verification_instead_of_manufactured_growth(candidate):
    result = evaluate_pick({**candidate, "earnings_velocity_yoy": None, "quarterly_pat_year_ago_cr": -10}, TODAY)
    assert result["pick_status"] == "WATCH"
    assert "Non-positive prior-year PAT requires turnaround review" in result["pick_reasons"]


@pytest.mark.parametrize("changes,setup,ready", [
    ({}, "CONFIRMED_PULLBACK", True),
    ({"prior_high_20d": 99, "volume_ratio_20d": 1.6}, "CONFIRMED_BREAKOUT", True),
    ({"prior_high_20d": 99, "volume_ratio_20d": 1.2}, "WAIT_FOR_VOLUME", False),
    ({"volume_ratio_20d": 0.8}, "WAIT_FOR_VOLUME", False),
    ({"rsi": 80}, "WAIT_FOR_PULLBACK", False),
    ({"price": 110}, "WAIT_FOR_PULLBACK", False),
    ({"sma_50_change_20d": -1}, "WAIT_FOR_TREND", False),
    ({"previous_close": 101}, "WAIT_FOR_CONFIRMATION", False),
    ({"sma_200": None}, "DATA_INCOMPLETE", False),
])
def test_entry_requires_confirmed_setup(candidate, changes, setup, ready, universe):
    from modules.leadership import universe_leadership

    context = universe_leadership([candidate, *universe[0]], TODAY)
    result = evaluate_pick({**candidate, **changes}, TODAY, leadership=context)
    assert result["entry_setup"] == setup
    assert result["pick_timing_ok"] is ready
    assert result["pick_status"] == ("READY" if ready else "WATCH")


def test_entry_features_exclude_latest_bar_from_resistance_and_volume_baselines():
    import pandas as pd
    from modules.technicals import calculate_entry_features

    history = pd.DataFrame({"Close": [100.0] * 200 + [105.0], "High": [101.0] * 200 + [106.0],
                            "Low": [99.0] * 201, "Volume": [1000.0] * 200 + [3000.0]})
    features = calculate_entry_features(history)
    assert features["Prior_High_20D"] == 101
    assert features["Prior_Low_5D"] == 99
    assert features["Volume_Ratio_20D"] == 3
    assert features["Previous_Close"] == 100
    assert calculate_entry_features(history.tail(199))["SMA_200"] is None
    assert calculate_entry_features(history.drop(columns="Volume"))["Volume_Ratio_20D"] is None


def test_sector_leader_uses_full_universe_and_excludes_own_return(candidate, universe):
    peers, prices = universe
    leader = rank_current_picks([candidate, *peers, peers[0]], reference_date=TODAY)[0]
    assert leader["sector_peer_count"] == 5
    assert leader["market_sample_size"] == 31
    assert leader["leadership_score"] == 100
    assert leader["sector_excess_3m_pp"] == 10
    assert leader["sector_excess_6m_pp"] == 20
    assert leader["pick_status"] == "READY"
    prices.loc["P0":"P4", ["r3", "r6"]] = -0.1
    lagging = rank_current_picks([candidate, *peers], reference_date=TODAY)[0]
    assert lagging["pick_status"] == lagging["signal_action"] == "WATCH"
    assert lagging["leadership_ok"] is False
    assert any("Sector peers" in reason for reason in lagging["pick_reasons"])


def test_ties_and_lagging_market_rank_block_entry(candidate, universe):
    peers, prices = universe
    prices.loc[:, ["r3", "r6"]] = 0.4
    prices.loc["GROW"] = [100, 0.4, 0.4, 89]
    tied = rank_current_picks([candidate, *peers], reference_date=TODAY)[0]
    assert tied["sector_rs_percentile"] == tied["market_rs_percentile"] == 50
    assert tied["pick_status"] == "WATCH"
    prices.loc["P0":"P4", ["r3", "r6"]] = 0.1
    weak = rank_current_picks([candidate, *peers], reference_date=TODAY)[0]
    assert weak["sector_rs_percentile"] == 100
    assert weak["market_rs_percentile"] < 70
    assert weak["pick_score"] > tied["pick_score"]
    assert weak["signal_action"] == "WATCH"


@pytest.mark.parametrize("changes", [
    {"sector": "Unknown"}, {"sector": "tiny"}, {"price": 101}, {"last_price_date": "2026-12-17"},
])
def test_insufficient_or_mismatched_sector_data_blocks_ready(candidate, universe, changes):
    result = rank_current_picks([{**candidate, **changes}, *universe[0]], reference_date=TODAY)[0]
    assert result["pick_status"] == result["signal_action"] == "WATCH"
    assert result.get("leadership_score") is None


def test_missing_universe_cannot_promote_candidate(candidate):
    assert evaluate_pick(candidate, TODAY)["pick_status"] == "WATCH"


def test_sector_confirmation_prioritized_at_equal_entry_timing(candidate, universe):
    peers, prices = universe
    prices.loc["P0":"P4", ["r3", "r6"]] = -0.1
    prices.loc["P5":"P9", ["r3", "r6"]] = 0.1
    for peer in peers[5:10]:
        peer["sector"] = "Energy"
    prices.loc["SECOND"] = [100, 0.16, 0.32, 89]
    first = {**candidate, "rsi": 80}
    second = {**first, "symbol": "SECOND.NS", "sector": "Energy", "score": 70}
    confirmed, pending = rank_current_picks([first, second, *peers], reference_date=TODAY)[:2]
    assert confirmed["pick_status"] == pending["pick_status"] == "WATCH"
    assert confirmed["pick_score"] < pending["pick_score"]
    assert confirmed["leadership_ok"] and not pending["leadership_ok"]


def test_unreadable_archive_keeps_watchlist_available(candidate, universe, monkeypatch):
    def unreadable(day):
        raise OSError("unavailable")

    monkeypatch.setattr("modules.leadership.market_returns", unreadable)
    result = rank_current_picks([candidate, *universe[0]], reference_date=TODAY)[0]
    assert result["pick_status"] == "WATCH"
    assert result["signal_action"] == "WATCH"
    assert any("Sector comparison" in reason for reason in result["pick_reasons"])


@pytest.mark.parametrize("atr,low,expected_stop,ratio,passes", [
    (2, 89, 96, 4.25, True),
    (4, 90, 92, 2.00, True),
    (4.01, 89, 91.98, 2.12, False),
    (3, 96, 94, 1.67, False),
])
def test_scenario_gates_ready_independently_of_entry(candidate, universe, atr, low, expected_stop, ratio, passes):
    peers, prices = universe
    prices.loc["GROW", "prior_low_20d"] = low
    record = {**candidate, "atr": atr, "target_1": 9999, "stop_loss": 99.99}
    row = rank_current_picks([record, *peers], reference_date=TODAY)[0]
    assert row["setup_stop"] == expected_stop
    assert row["setup_reward_risk"] == ratio
    assert row["setup_downside_pct"] == pytest.approx(100 - expected_stop)
    assert row["breakout_scenario"] == 206 - low
    assert row["setup_risk_ok"] is passes
    assert row["pick_timing_ok"] and row["leadership_ok"]
    assert row["pick_status"] == ("READY" if passes else "WATCH")
    assert row["signal_action"] == ("BUY" if passes else "WATCH")
    if not passes:
        assert any("Stop distance" in reason or "Breakout scenario" in reason for reason in row["pick_reasons"])


@pytest.mark.parametrize("atr,low", [(None, 89), (0, 89), (float("inf"), 89), (55, 89), (2, None), (2, 99)])
def test_unverified_risk_cannot_unlock_entry(candidate, universe, atr, low):
    peers, prices = universe
    prices.loc["GROW", "prior_low_20d"] = low
    row = rank_current_picks([{**candidate, "atr": atr}, *peers], reference_date=TODAY)[0]
    assert row["leadership_ok"] and row["pick_timing_ok"]
    assert row["setup_reward_risk"] is None
    assert row["setup_risk_ok"] is None
    assert row["pick_status"] == row["signal_action"] == "WATCH"


def test_stop_accounts_for_deep_swing_low(candidate):
    from modules.pick_selection import evaluate_setup_risk

    risk, reasons = evaluate_setup_risk({**candidate, "prior_low_5d": 91}, 89)
    assert risk["setup_stop"] == 90
    assert risk["setup_downside_pct"] == 10
    assert not risk["setup_risk_ok"] and len(reasons) == 2


def test_risk_pass_prioritized_after_entry_and_leadership(candidate, universe):
    peers, prices = universe
    prices.loc["SECOND"] = [100, 0.18, 0.40, 89]
    wider = {**candidate, "rsi": 80, "atr": 5}
    narrower = {**wider, "symbol": "SECOND.NS", "atr": 2, "score": 70}
    first, second = rank_current_picks([wider, narrower, *peers], reference_date=TODAY)[:2]
    assert first["pick_status"] == second["pick_status"] == "WATCH"
    assert first["pick_score"] < second["pick_score"]
    assert first["setup_risk_ok"] and not second["setup_risk_ok"]


def test_walk_forward_replays_real_selector_at_capture_date(candidate, universe):
    import json
    import sqlite3
    from contextlib import closing
    from datetime import datetime

    from backtest.shortlist_replay import decisions
    from db import repository

    peers, _ = universe
    record = {**candidate, "source_as_of_date": candidate["as_of_date"], "report_date": candidate["quarter_end"]}
    with closing(sqlite3.connect(":memory:")) as conn:
        records, metrics = repository._prepare_snapshot(
            pd.DataFrame([record]), "scan", observed_at=datetime.combine(TODAY, datetime.min.time())
        )
        repository._persist_snapshot(conn, records, metrics, "scan")
        sectors = {row["symbol"]: row["sector"] for row in [record, *peers]}
        conn.execute("INSERT INTO shortlist_universe VALUES (?,?)", (TODAY.isoformat(), json.dumps(sectors)))
        assert decisions(conn, date(2026, 12, 20))[1] == []
        audit, signals = decisions(conn, TODAY)
        assert audit["READY"] == len(signals) == 1
        assert signals[0]["symbol"] == candidate["symbol"]
        expected = rank_current_picks([candidate, *peers], reference_date=TODAY)[0]
        assert signals[0]["score"] == expected["pick_score"]
        conn.execute("UPDATE fundamentals_pit SET atr=5")
        assert decisions(conn, TODAY)[1][0]["status"] == "WATCH"
        conn.execute("UPDATE fundamentals_pit SET atr=2, rsi=85")
        replay, picks = decisions(conn, TODAY)
        assert replay["WATCH"] == 1 and replay["watch_entries"] == {"WAIT_FOR_PULLBACK": 1}
        assert picks == []
        conn.execute("UPDATE fundamentals_pit SET screen_version=NULL")
        assert decisions(conn, TODAY)[1] == []
