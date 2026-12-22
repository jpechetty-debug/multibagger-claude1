"""Explainable 3–12 month momentum-growth screen for current observations.

Thresholds are research heuristics. The ranking has no fitted return target
and must be evaluated out of sample before interpreting it as predictive.
"""

from datetime import date, datetime
from math import isfinite
from zoneinfo import ZoneInfo

from db.date_utils import strict_normalize_date
from modules.adapters.nse_pledge import verified_pledge
from modules.data_layer.data_freshness import stock_signal_fields
from modules.liquidity import analyze_liquidity

_BLOCKING_FLAGS = ("mock_history", "stale_data", "fraud", "governance", "auditor_resignation",
                   "pledge_rising", "promoter_selling", "red_flag")
_SCREEN_METRICS = ("pe_ratio", "peg_ratio", "debt_equity", "roe", "sales_growth", "cfo_pat_ratio")


def number(record: dict, field: str) -> float | None:
    try:
        result = float(record.get(field))
        return result if isfinite(result) else None
    except (ValueError, TypeError):
        return None


def liquidity_evidence(record: dict) -> tuple[float | None, str | None]:
    """Use measured average volume and price, preserving missing evidence."""
    volume, price = number(record, "avg_volume_10d"), number(record, "price")
    if volume is None or volume < 0 or price is None or price <= 0:
        return None, "Liquidity evidence unavailable"
    score, risk, reason = analyze_liquidity({"Price": price, "Avg_Volume_10D": volume,
                                             "ATR": number(record, "atr")})
    return float(score), reason if risk else None


def evaluate_quarterly_growth(record: dict, reference_date: date) -> tuple[dict, list[str], list[str]]:
    """Score seasonally comparable reported growth and margin evidence."""
    result = {"quarterly_growth_score": None, "quarterly_sales_acceleration": None,
              "quarterly_pat_acceleration": None, "quarterly_operating_margin_delta": None,
              "quarterly_net_margin_delta": None}
    failures, pending = [], []
    try:
        period = date.fromisoformat(strict_normalize_date(record.get("quarter_end") or record.get("report_date")))
        available = date.fromisoformat(strict_normalize_date(record.get("quarterly_as_of_date")))
        capture_value = record.get("source_updated_at") or record.get("updated_at")
        captured = date.fromisoformat(strict_normalize_date(capture_value)) if capture_value else reference_date
    except (ValueError, TypeError, OverflowError):
        return result, failures, ["Dated quarterly earnings evidence unavailable"]
    if (record.get("quarterly_source") not in {"screener_in", "screener_in_standalone", "screener_in_consolidated"}
            or record.get("quarterly_date_estimated") not in (0, 1)
            or not period <= available <= captured <= reference_date or (reference_date - period).days > 135):
        return result, failures, ["Quarterly earnings source or reporting period requires verification"]

    sales = number(record, "quarterly_sales_yoy")
    pat = number(record, "earnings_velocity_yoy")
    profit = number(record, "quarterly_pat_cr")
    profit_base = number(record, "quarterly_pat_year_ago_cr")
    opm = number(record, "quarterly_operating_margin")
    npm = number(record, "quarterly_net_margin")

    for value, label in ((sales, "Quarterly sales"), (pat, "Quarterly PAT")):
        if value is None:
            pending.append(f"{label} YoY growth unavailable")
        elif value < 10:
            failures.append(f"{label} YoY growth below 10%")
    if profit is None:
        pending.append("Latest quarterly PAT unavailable")
    elif profit <= 0:
        failures.append("Latest quarter was loss-making or break-even")
    if profit_base is None:
        pending.append("Prior-year quarterly PAT unavailable")
    elif profit_base <= 0:
        pending.append("Non-positive prior-year PAT requires turnaround review")

    for current, earlier_key, result_key, label in (
        (sales, "quarterly_sales_yoy_prev", "quarterly_sales_acceleration", "Sales acceleration"),
        (pat, "quarterly_pat_yoy_prev", "quarterly_pat_acceleration", "PAT acceleration"),
        (opm, "quarterly_operating_margin_year_ago", "quarterly_operating_margin_delta", "Operating margin comparison"),
        (npm, "quarterly_net_margin_year_ago", "quarterly_net_margin_delta", "Net margin comparison"),
    ):
        earlier = number(record, earlier_key)
        if current is None or earlier is None:
            pending.append(f"{label} unavailable")
        else:
            result[result_key] = round(current - earlier, 2)

    sales_accel, pat_accel = result["quarterly_sales_acceleration"], result["quarterly_pat_acceleration"]
    opm_delta, npm_delta = result["quarterly_operating_margin_delta"], result["quarterly_net_margin_delta"]
    if sales_accel is not None and pat_accel is not None and sales_accel < 0 and pat_accel < 0:
        pending.append("Sales and PAT YoY growth are both decelerating")
    if opm is not None and opm <= 0:
        failures.append("Latest quarterly operating margin is non-positive")
    if opm_delta is not None and opm_delta < -0.5:
        pending.append("Quarterly operating margin contracted by more than 0.5 percentage points YoY")
    if npm is not None and npm <= 0:
        failures.append("Latest quarterly net margin is non-positive")
    if npm_delta is not None and npm_delta < -1:
        pending.append("Quarterly net margin contracted by more than 1 percentage point YoY")

    def points(value, low, high, weight):
        return weight * max(0, min((value - low) / (high - low), 1)) if value is not None else 0

    if any(value is not None for value in (pat, sales, pat_accel, sales_accel, opm_delta, npm_delta)):
        result["quarterly_growth_score"] = round(sum((
            points(pat, 0, 40, 30), points(sales, 0, 30, 20),
            points(pat_accel, -10, 10, 15), points(sales_accel, -10, 10, 10),
            points(opm_delta, -1, 2, 15), points(npm_delta, -1, 2, 10),
        )), 2)
    return result, failures, pending


def evaluate_pick(record: dict, reference_date: date) -> dict:
    """Return screening state, evidence, and entry-readiness without mutating inputs."""
    fields = stock_signal_fields(record, reference_date=reference_date)
    failures, pending = [], []
    score = number(record, "score")
    confidence = number(record, "data_confidence")
    ret3, ret6 = number(record, "ret_3m"), number(record, "ret_6m")
    rs = number(record, "rs_rating")
    growth = number(record, "sales_growth")
    roe = number(record, "roe")
    pe, peg = number(record, "pe_ratio"), number(record, "peg_ratio")
    debt, cash = number(record, "debt_equity"), number(record, "cfo_pat_ratio")
    cap = number(record, "market_cap_cr")
    rsi = number(record, "rsi")
    pledge = number(record, "pledge_pct")

    price = number(record, "price")
    if price is None or price <= 0:
        failures.append("Valid positive price unavailable")

    for value, minimum, label in (
        (score, 65, "Nexus score below 65"), (confidence, 70, "Data confidence below 70%"),
        (ret3, 0.05, "3-month return below 5%"), (ret6, 0.10, "6-month return below 10%"),
        (rs, 1.05, "6-month relative strength below 1.05"),
        (growth, 10, "Sales growth below 10%"), (roe, 12, "ROE below 12%"),
        (cash, 0.8, "Cash conversion below 0.8"), (cap, 100, "Market cap below ₹100 crore"),
    ):
        if value is None:
            failures.append(label.split(" below")[0] + " unavailable")
        elif value < minimum:
            failures.append(label)

    if debt is None or not 0 <= debt <= 1.5:
        failures.append("Debt/equity unavailable or above 1.5")
    if pe is None or pe <= 0 or pe > 60 or (pe > 35 and (peg is None or not 0 < peg <= 2.5)):
        failures.append("Valuation requires positive P/E ≤35 or P/E ≤60 with PEG ≤2.5")
    if fields["freshness_status"] == "EXPIRED":
        failures.append("Fundamental data expired")
    elif not fields["buy_eligible"]:
        pending.append(fields["freshness_reason"])

    flags = str(record.get("data_quality_flags") or "").lower()
    if any(flag in flags for flag in _BLOCKING_FLAGS):
        failures.append("Material data-quality or governance flag")
    if any(f"{metric}_clamped" in flags or f"{metric}_invalid" in flags for metric in _SCREEN_METRICS):
        failures.append("Screening metric was clamped or invalid; verify the original value")
    if pledge is not None and pledge != 0:
        failures.append("Promoter pledge present or invalid")
    elif verified_pledge(record, reference_date) is None:
        pending.append("Promoter pledge not verified by a recent NSE disclosure")

    liquidity, risk_reason = liquidity_evidence(record)
    if liquidity is None:
        pending.append("10-session traded volume unavailable")
    elif liquidity < 70 or risk_reason:
        failures.append("Average daily traded value below ₹5 crore")

    quote = record.get("last_price_date")
    try:
        quote_age = (reference_date - date.fromisoformat(strict_normalize_date(quote))).days
    except (ValueError, TypeError, OverflowError):
        quote_age = None
    if quote_age is None:
        pending.append("Quote date unavailable")
    elif quote_age < 0 or quote_age > 7:
        pending.append("Quote outside 7-day window")

    history_bars = number(record, "history_bars_1y")
    if (history_bars is None or history_bars <= 126
            or record.get("price_history_source") not in {"nse_bhavcopy", "yfinance"}):
        pending.append("6-month price history not verified")
    timing_ok = (rsi is not None and 50 <= rsi <= 75
                 and str(record.get("technical_signal") or "").lower() in {"bullish", "neutral"})
    if not timing_ok:
        pending.insert(0, "Wait for entry confirmation (RSI 50–75, non-bearish trend)")
    if fields["signal_action"] != "BUY" and fields["buy_eligible"]:
        pending.append("Underlying score rating requires review")

    quarterly, quarterly_failures, quarterly_pending = evaluate_quarterly_growth(record, reference_date)
    failures.extend(quarterly_failures)
    pending.extend(quarterly_pending)

    pick_score = None
    if failures:
        status = "OUTSIDE_SCREEN"
    else:
        status = "WATCH" if pending else "READY"
        # Cap extreme price moves so a single exceptional rally cannot dominate.
        momentum = 100 * (0.4 * min(ret3 / 0.30, 1) + 0.4 * min(ret6 / 0.60, 1)
                          + 0.2 * min((rs - 1) / 0.40, 1))
        valuation = 100 * min(20 / pe, 1)
        # Allocate 25% to quarterly evidence and retain the previous relative
        # weights across the remaining factors. Missing evidence earns no points.
        previous_score = 0.5 * momentum + 0.35 * score + 0.15 * valuation
        pick_score = round(0.75 * previous_score + 0.25 * (quarterly["quarterly_growth_score"] or 0), 2)

    if status != "READY" and fields["signal_action"] == "BUY":
        fields["signal_action"] = "WATCH"
    return {**fields, **quarterly, "pick_status": status, "pick_score": pick_score,
            "pick_reasons": failures + pending if failures or pending else ["All screen and entry checks passed"],
            "pick_timing_ok": timing_ok, "liquidity_score": liquidity}


def rank_current_picks(records: list[dict], *, reference_date: date | None = None) -> list[dict]:
    """Evaluate the entire current universe before truncating the display list."""
    reference = reference_date or datetime.now(ZoneInfo("Asia/Kolkata")).date()
    ranked = [{**record, **evaluate_pick(record, reference)} for record in records]
    priority = {"READY": 0, "WATCH": 1, "OUTSIDE_SCREEN": 2}
    def rank_key(row):
        candidate = row["pick_status"] != "OUTSIDE_SCREEN"
        return (priority[row["pick_status"]], candidate and not row["buy_eligible"],
                candidate and not row["pick_timing_ok"], -(row["pick_score"] or 0),
                -(number(row, "score") or 0), str(row.get("symbol") or ""))

    ranked.sort(key=rank_key)
    for rank, record in enumerate(ranked, 1):
        record["pick_rank"] = rank
    return ranked
