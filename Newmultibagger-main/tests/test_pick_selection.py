from datetime import date

import pytest

from modules.pick_selection import evaluate_pick, rank_current_picks


TODAY = date(2026, 12, 21)


@pytest.fixture
def candidate():
    return {
        "symbol": "GROW.NS", "price": 100, "score": 76, "rating": "Buy",
        "as_of_date": "2026-11-14", "updated_at": "2026-12-21",
        "ret_3m": 0.18, "ret_6m": 0.40, "rs_rating": 1.25,
        "sales_growth": 30, "roe": 20, "debt_equity": 0.4, "cfo_pat_ratio": 1.1,
        "market_cap_cr": 2000, "pe_ratio": 30, "peg_ratio": 1.1,
        "data_confidence": 95, "pledge_pct": 0, "rsi": 60, "technical_signal": "Bullish",
        "pledge_report_date": "2026-09-30", "pledge_published_date": "2026-10-21",
        "pledge_source": "nse_pledge_disclosure", "price_history_source": "nse_bhavcopy",
        "last_price_date": "2026-12-18", "history_bars_1y": 250, "avg_volume_10d": 1_000_000,
        "quarter_end": "2026-09-30", "quarterly_as_of_date": "2026-11-14",
        "quarterly_source": "screener_in", "quarterly_date_estimated": True,
        "quarterly_sales_yoy": 20, "quarterly_sales_yoy_prev": 15,
        "earnings_velocity_yoy": 30, "quarterly_pat_yoy_prev": 20,
        "quarterly_pat_cr": 130, "quarterly_pat_year_ago_cr": 100,
        "quarterly_operating_margin": 16, "quarterly_operating_margin_year_ago": 15,
        "quarterly_net_margin": 12, "quarterly_net_margin_year_ago": 11,
    }


def test_momentum_growth_prioritized_over_raw_score(candidate):
    weak = {**candidate, "symbol": "WEAK.NS", "score": 97, "ret_3m": -0.1}
    ranked = rank_current_picks([weak, candidate], reference_date=TODAY)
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
    ("quarter_end", None), ("quarterly_source", None), ("quarterly_as_of_date", "2026-12-22"),
    ("quarterly_sales_yoy_prev", None), ("quarterly_operating_margin", None),
    ("quarterly_operating_margin", 13), ("quarterly_net_margin", 9),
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


def test_quarterly_acceleration_and_margin_expansion_improve_rank(candidate):
    stronger = {**candidate, "symbol": "ACCEL.NS", "quarterly_sales_yoy": 30,
                "earnings_velocity_yoy": 40, "quarterly_operating_margin": 18}
    slower = {**candidate, "symbol": "SLOW.NS", "quarterly_sales_yoy_prev": 30,
              "quarterly_pat_yoy_prev": 40}
    ranked = rank_current_picks([slower, stronger], reference_date=TODAY)
    assert ranked[0]["symbol"] == "ACCEL.NS"
    assert ranked[0]["pick_status"] == "READY"
    assert ranked[1]["pick_status"] == "WATCH"
    assert ranked[0]["quarterly_growth_score"] > ranked[1]["quarterly_growth_score"]
    assert ranked[0]["quarterly_operating_margin_delta"] == 3


def test_turnaround_needs_verification_instead_of_manufactured_growth(candidate):
    result = evaluate_pick({**candidate, "earnings_velocity_yoy": None, "quarterly_pat_year_ago_cr": -10}, TODAY)
    assert result["pick_status"] == "WATCH"
    assert "Non-positive prior-year PAT requires turnaround review" in result["pick_reasons"]
