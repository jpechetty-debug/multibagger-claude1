from itertools import pairwise

import pytest

from modules.scoring import calculate_institutional_score  # noqa: E402


@pytest.mark.slow
def test_cliffs():
    print("Verifying Institutional Checklist Spline...")
    base_data = {
        "Symbol": "TEST.NS",
        "Market_Cap_Cr": 2000,
        "PE_Ratio": 20,
        "Avg_ROE_5Y%": 20,
        "Debt_Equity": 0.5,
        "CFO_PAT_Ratio": 1.1,
        "Down_From_52W_High%": 10,
        "Sales_Growth_5Y%": 20,
        "EPS_Growth%": 15,
        "Promoter_Holding%": 55,
        "F_Score": 7,
        "Earnings_Inflection_Score": 0,
        "Sector": "Technology",
        "Value_Gap%": 10,
        "Technical_Signal": "Neutral",
    }

    results = []
    metrics_to_fail = [
        "Market_Cap_Cr",
        "PE_Ratio",
        "Avg_ROE_5Y%",
        "Debt_Equity",
        "CFO_PAT_Ratio",
        "Down_From_52W_High%",
        "Sales_Growth_5Y%",
        "EPS_Growth%",
        "Promoter_Holding%",
        "F_Score",
        "Earnings_Inflection_Score",
        "Value_Gap%",
    ]

    for i in range(13):
        test_data = base_data.copy()
        # To fail i metrics
        for j in range(i):
            key = metrics_to_fail[j]
            if key == "PE_Ratio":
                test_data[key] = 100
            elif key == "Debt_Equity":
                test_data[key] = 5
            elif key == "CFO_PAT_Ratio":
                test_data[key] = -1
            elif key == "Down_From_52W_High%":
                test_data[key] = 80
            elif key == "F_Score":
                test_data[key] = 1
            elif key == "Market_Cap_Cr":
                test_data[key] = 100
            else:
                test_data[key] = -10

        score_info = calculate_institutional_score(test_data)
        pass_count = int(score_info["checklist_score"].split("/")[0])
        results.append((pass_count, score_info["total_score"], score_info["raw_score"]))

    results.sort()
    print("Passes | Final Score | Raw Score")
    print("-------|-------------|-----------")
    for p, fs, rs in results:
        print(f"{p:6} | {fs:11.3f} | {rs:9.1f}")

    assert all(0 <= final <= 100 for _, final, _ in results)
    for previous, current in pairwise(results):
        assert current[1] >= previous[1], (
            f"Score decreased between {previous[0]} and {current[0]} passed criteria"
        )

    # Verify tie-breaker
    print("\nVerifying Deterministic Tie-Breaker...")
    s1 = calculate_institutional_score({"Symbol": "AAA", "F_Score": 7, "Sector": "Tech"})[
        "total_score"
    ]
    s2 = calculate_institutional_score({"Symbol": "BBB", "F_Score": 7, "Sector": "Tech"})[
        "total_score"
    ]
    print(f"AAA Score: {s1:.5f}")
    print(f"BBB Score: {s2:.5f}")
    assert 0 <= s1 <= 100 and 0 <= s2 <= 100
    assert s1 == calculate_institutional_score({"Symbol": "AAA", "F_Score": 7, "Sector": "Tech"})["total_score"]
    assert s2 == calculate_institutional_score({"Symbol": "BBB", "F_Score": 7, "Sector": "Tech"})["total_score"]
