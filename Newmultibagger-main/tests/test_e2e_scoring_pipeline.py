# tests/test_e2e_scoring_pipeline.py
"""
Sovereign Terminal — End-to-End Integration Test
Verifies the full pipeline: Data Fetch -> Scoring -> Result Construction.
Uses a mock DataManager to avoid live API calls during CI.

The integration fixture supplies deterministic fundamentals and price history.
Provider backfill, the market benchmark and optional scoring intelligence are
mocked so the same test can run in the offline CI suite.
"""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from modules.data_service import DataManager
from modules.scoring import calculate_institutional_score
from scripts.internal.screener import get_stock_data

pytestmark = [pytest.mark.integration, pytest.mark.timeout(30)]


class MockDataManager(DataManager):
    """Overrides DataManager to return deterministic mock data."""

    async def async_fetch_fundamentals(self, symbol: str):
        today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
        quarter = (pd.Timestamp(today - timedelta(days=60)) - pd.offsets.QuarterEnd()).date()
        lag = 60 if quarter.month == 3 else 45
        published = max(quarter + timedelta(days=lag - 10), today - timedelta(days=30))
        return {
            "symbol": symbol,
            "source": "mock",
            "price": 100.0,
            "info": {
                "marketCap": 10000000000,
                "trailingPE": 20.0,
                "returnOnEquity": 0.15,
                "debtToEquity": 0.5,
                "revenueGrowth": 0.20,
                "sector": "Technology",
                "industry": "Software",
            },
            "financials": pd.DataFrame(),
            "balance_sheet": pd.DataFrame(),
            "cash_flow": pd.DataFrame(),
            "Quarter_End": quarter.isoformat(), "As_Of_Date": published.isoformat(),
            "Quarterly_As_Of_Date": published.isoformat(), "Quarterly_Source": "screener_in", "Quarterly_Date_Estimated": False,
            "Qtr_Sales_YoY%": 20, "Qtr_Sales_YoY_Prev%": 15, "Qtr_PAT_YoY%": 30, "Qtr_PAT_YoY_Prev%": 20,
            "Qtr_PAT_Cr": 130, "Qtr_PAT_Year_Ago_Cr": 100, "Qtr_NPM%": 13, "Qtr_NPM_Year_Ago%": 12,
            "Qtr_OPM%": 20, "Qtr_OPM_Year_Ago%": 18, "Margin_Expansion_Slope": 0.75,
        }

    async def async_fetch_history(self, symbol: str, period: str = "1y"):
        # Create 252 days of mock history
        dates = pd.date_range(end=datetime.now(), periods=252)
        df = pd.DataFrame(
            {
                "Close": [100.0 + i * 0.1 for i in range(252)],
                "High": [101.0 + i * 0.1 for i in range(252)],
                "Low": [99.0 + i * 0.1 for i in range(252)],
                "Volume": [1000000 for _ in range(252)],
            },
            index=dates,
        )
        return df


@pytest.mark.asyncio
async def test_full_scoring_pipeline_e2e(monkeypatch):
    """Verify that a symbol can pass through the entire fetch-and-score pipe."""
    symbol = "TCS.NS"
    mock_dm = MockDataManager(max_concurrency=1)
    monkeypatch.setattr("scripts.internal.screener._needs_info_backfill", lambda _info: False)
    monkeypatch.setattr("scripts.internal.screener.get_benchmark_return", lambda *_: 0.0)
    monkeypatch.setattr("scripts.internal.screener.get_estimate_data", lambda *_args, **_kwargs: {})

    # 1. Fetch
    stock_data = await get_stock_data(symbol, dm=mock_dm, include_quarterly=False)

    assert "_fetch_error" not in stock_data, stock_data
    assert stock_data["Symbol"] == symbol
    assert stock_data["Price"] > 0
    assert stock_data["Data_Source"] == "mock"
    assert stock_data["Avg_Volume_10D"] == 1_000_000
    assert stock_data["History_Bars_1Y"] == 252
    assert stock_data["Last_Price_Date"]
    assert stock_data["SMA_20"] > stock_data["SMA_50"] > stock_data["SMA_200"]
    assert stock_data["SMA_50_Change_20D%"] > 0
    assert stock_data["Volume_Ratio_20D"] == 1.0
    assert stock_data["Previous_Close"] < stock_data["Price"]
    observed = await mock_dm.async_fetch_fundamentals(symbol)
    quarter = pd.Timestamp(observed["Quarter_End"]).date()
    lag = 60 if quarter.month == 3 else 45
    expected_availability = max(pd.Timestamp(observed["Quarterly_As_Of_Date"]).date(), quarter + timedelta(days=lag))
    assert stock_data["Quarterly_As_Of_Date"] == observed["Quarterly_As_Of_Date"]
    assert stock_data["As_Of_Date"] == expected_availability.isoformat()
    assert stock_data["Qtr_OPM%"] == 20
    assert stock_data["Earnings_Velocity_YoY%"] == 30
    assert stock_data["Margin_Expansion_Slope"] == 0.75

    # 2. Score
    score_payload = calculate_institutional_score(stock_data, market_regime="BULL")

    assert "total_score" in score_payload
    assert "checklist_score" in score_payload
    assert score_payload["total_score"] > 0

    # 3. Final Result construction
    score = float(score_payload.get("total_score", 0.0))
    assert 0 <= score <= 100

    print(f"\nE2E Pipeline Success for {symbol}: Score={score}")
