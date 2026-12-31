"""Explainable 3–12 month momentum-growth screen for current observations.

Thresholds are research heuristics. The ranking has no fitted return target
and must be evaluated out of sample before interpreting it as predictive.
"""

from datetime import date, datetime
from math import isclose, isfinite
from zoneinfo import ZoneInfo

from db.date_utils import strict_normalize_date
from modules.adapters.nse_pledge import verified_pledge
from modules.data_layer.data_freshness import stock_signal_fields
from modules.leadership import evaluate_leadership, universe_leadership
from modules.liquidity import analyze_liquidity

_BLOCKING_FLAGS = ("mock_history", "stale_data", "fraud", "governance", "auditor_resignation",
                   "pledge_rising", "promoter_selling", "red_flag")
_SCREEN_METRICS = ("pe_ratio", "peg_ratio", "debt_equity", "roe", "sales_growth", "cfo_pat_ratio")
MIN_SCREEN_SCORE = 65
MIN_RETURN_3M = 0.05
MIN_RETURN_6M = 0.10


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
    # DuckDB's SQLite extension can expose INTEGER flags as text. Accept
    # only the two documented encodings, without truth-testing strings.
    if (record.get("quarterly_source") not in {"screener_in", "screener_in_standalone", "screener_in_consolidated"}
            or record.get("quarterly_date_estimated") not in (0, 1, "0", "1")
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


def evaluate_entry(record: dict) -> tuple[dict, list[str]]:
    """Require an established trend and a confirmed, reasonably priced entry setup."""
    result = {"entry_setup": "DATA_INCOMPLETE", "entry_score": None,
              "entry_breakout_distance_pct": None, "entry_extension_20d_pct": None,
              "entry_extension_50d_pct": None}
    price, sma20, sma50, sma200, slope, high, low, volume, previous, rsi = (
        number(record, field) for field in ("price", "sma_20", "sma_50", "sma_200", "sma_50_change_20d",
                                            "prior_high_20d", "prior_low_5d", "volume_ratio_20d", "previous_close", "rsi")
    )
    if (any(value is None for value in (price, sma20, sma50, sma200, slope, high, low, volume, previous, rsi))
            or min(price, sma20, sma50, sma200, high, low, previous) <= 0 or volume < 0
            or not 0 <= rsi <= 100 or record.get("price_history_source") not in {"nse_bhavcopy", "yfinance"}):
        return result, ["Complete 20/50/200-session moving averages, resistance and volume evidence required"]

    extension20 = (price / sma20 - 1) * 100
    extension50 = (price / sma50 - 1) * 100
    breakout_distance = (price / high - 1) * 100
    result.update(entry_extension_20d_pct=round(extension20, 2),
                  entry_extension_50d_pct=round(extension50, 2),
                  entry_breakout_distance_pct=round(breakout_distance, 2))
    trend_checks = (price >= sma50, sma50 > sma200, sma20 >= sma50, slope > 0)
    trend_ok = all(trend_checks)
    momentum_ok = 50 <= rsi <= 75 and str(record.get("technical_signal") or "").lower() in {"bullish", "neutral"}
    extended = extension20 > 8 or extension50 > 15 or rsi > 75 or breakout_distance > 5
    breakout = price > high
    near_support = any(0 <= price / ma - 1 <= 0.05 and 0.94 <= low / ma <= 1.02 for ma in (sma20, sma50))
    rebound = near_support and price > previous and not breakout

    result["entry_score"] = round(
        10 * sum(trend_checks) + (35 if not extended and (breakout or rebound) else 0)
        + 15 * min(volume / 1.5, 1) + (10 if momentum_ok else 0), 2,
    )
    if not trend_ok:
        result["entry_setup"] = "WAIT_FOR_TREND"
        return result, ["Wait for price above the 50-day average, rising 50-day average and aligned 20/50/200-day trend"]
    if extended:
        result["entry_setup"] = "WAIT_FOR_PULLBACK"
        return result, ["Price or RSI is extended; wait for a controlled pullback"]
    if not momentum_ok:
        result["entry_setup"] = "WAIT_FOR_CONFIRMATION"
        return result, ["Wait for entry confirmation (RSI 50–75, non-bearish trend)"]
    if breakout or rebound:
        required_volume = 1.5 if breakout else 1.0
        if volume < required_volume:
            result["entry_setup"] = "WAIT_FOR_VOLUME"
            return result, [f"{'Breakout' if breakout else 'Pullback rebound'} needs volume of at least {required_volume:.1f}× the prior 20-session average"]
        result["entry_setup"] = "CONFIRMED_BREAKOUT" if breakout else "CONFIRMED_PULLBACK"
        return result, []
    if near_support:
        result["entry_setup"] = "WAIT_FOR_CONFIRMATION"
        return result, ["Wait for a rising close to confirm the pullback rebound"]
    result["entry_setup"] = "WAIT_FOR_SETUP"
    return result, ["Wait for a 20-session resistance breakout or a supported moving-average pullback"]


MAX_DOWNSIDE_PCT = 8
MIN_REWARD_RISK = 2


def evaluate_setup_risk(record: dict, prior_low_20d: float | None) -> tuple[dict, list[str]]:
    """Screen a conditional one-range move above resistance at the observed close."""
    result = {"setup_stop": None, "setup_downside_pct": None, "breakout_scenario": None,
              "setup_reward_risk": None, "setup_risk_ok": None}
    price, atr, high, support = (number(record, field) for field in
                                 ("price", "atr", "prior_high_20d", "prior_low_5d"))
    low = prior_low_20d
    if (record.get("price_history_source") != "nse_bhavcopy"
            or any(v is None or not isfinite(v) or v <= 0 for v in (price, atr, high, support, low))
            or not low <= support <= high):
        return result, ["Aligned NSE trading range and positive ATR required for risk review"]

    # Allow for normal volatility and a break below the recent swing low.
    stop = round(min(price - 2 * atr, support - 0.5 * atr), 2)
    scenario = round(high + (high - low), 2)
    if not 0 < stop < price or high <= low or not isfinite(scenario):
        return result, ["Invalid stop or trading range requires review"]

    downside = price - stop
    risk_pct = 100 * downside / price
    multiple = (scenario - price) / downside
    reasons = []
    if risk_pct > MAX_DOWNSIDE_PCT and not isclose(risk_pct, MAX_DOWNSIDE_PCT):
        reasons.append(f"Stop distance exceeds {MAX_DOWNSIDE_PCT}% of close")
    if multiple < MIN_REWARD_RISK and not isclose(multiple, MIN_REWARD_RISK):
        reasons.append(f"Breakout scenario offers less than {MIN_REWARD_RISK}× downside")
    result.update(setup_stop=stop, setup_downside_pct=round(risk_pct, 2),
                  breakout_scenario=scenario, setup_reward_risk=round(multiple, 2),
                  setup_risk_ok=not reasons)
    return result, reasons


def evaluate_pick(record: dict, reference_date: date, *, leadership: dict | None = None) -> dict:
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
    pledge = number(record, "pledge_pct")

    price = number(record, "price")
    if price is None or price <= 0:
        failures.append("Valid positive price unavailable")

    for value, minimum, label in (
        (score, MIN_SCREEN_SCORE, "Nexus score below 65"), (confidence, 70, "Data confidence below 70%"),
        (ret3, MIN_RETURN_3M, "3-month return below 5%"), (ret6, MIN_RETURN_6M, "6-month return below 10%"),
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
    entry, entry_pending = evaluate_entry(record)
    timing_ok = not entry_pending
    if fields["signal_action"] != "BUY" and fields["buy_eligible"]:
        pending.append("Underlying score rating requires review")

    quarterly, quarterly_failures, quarterly_pending = evaluate_quarterly_growth(record, reference_date)
    failures.extend(quarterly_failures)

    relative, leadership_pending = evaluate_leadership(record, leadership or {})
    risk, risk_pending = evaluate_setup_risk(record, number(relative, "prior_low_20d"))
    # Keep each check independent. A breakout alone cannot clear a filing or pledge review.
    checks = {"screen": pending, "earnings": quarterly_pending, "entry": entry_pending,
              "leadership": leadership_pending, "risk": risk_pending}
    remaining = [name for name, reasons in checks.items() if reasons] if not failures else []
    evidence_ok = not failures and not pending and not quarterly_pending
    pre_risk_ready = evidence_ok and timing_ok and not leadership_pending
    pending = [reason for reasons in checks.values() for reason in reasons] if not failures else []

    pick_score = None
    if failures:
        status = "OUTSIDE_SCREEN"
    else:
        status = "WATCH" if pending else "READY"
        # Cap extreme price moves so a single exceptional rally cannot dominate.
        momentum = 100 * (0.4 * min(ret3 / 0.30, 1) + 0.4 * min(ret6 / 0.60, 1)
                          + 0.2 * min((rs - 1) / 0.40, 1))
        valuation = 100 * min(20 / pe, 1)
        # Reallocate ten points of momentum to cross-sectional leadership.
        pick_score = round(0.20 * momentum + 0.21 * score + 0.09 * valuation
                           + 0.25 * (quarterly["quarterly_growth_score"] or 0)
                           + 0.15 * (entry["entry_score"] or 0)
                           + 0.10 * (relative.get("leadership_score") or 0), 2)

    if status != "READY" and fields["signal_action"] == "BUY":
        fields["signal_action"] = "WATCH"
    return {**fields, **quarterly, **entry, **relative, **risk, "pick_status": status, "pick_score": pick_score,
            "pick_reasons": failures + pending if failures or pending else ["All screen, leadership, entry and risk checks passed"],
            "remaining_checks": remaining, "pick_evidence_ok": evidence_ok,
            "pre_risk_ready": pre_risk_ready, "pick_timing_ok": timing_ok, "liquidity_score": liquidity}


def rank_current_picks(records: list[dict], *, reference_date: date | None = None) -> list[dict]:
    """Evaluate the entire current universe before truncating the display list."""
    reference = reference_date or datetime.now(ZoneInfo("Asia/Kolkata")).date()
    leadership = universe_leadership(records, reference)
    ranked = [{**record, **evaluate_pick(record, reference, leadership=leadership)} for record in records]
    priority = {"READY": 0, "WATCH": 1, "OUTSIDE_SCREEN": 2}
    def rank_key(row):
        candidate = row["pick_status"] != "OUTSIDE_SCREEN"
        return (priority[row["pick_status"]], candidate and not row["buy_eligible"],
                candidate and not row["pick_evidence_ok"],
                candidate and not row["pick_timing_ok"], candidate and not row.get("leadership_ok"),
                candidate and not row.get("setup_risk_ok"), -(row["pick_score"] or 0),
                -(number(row, "score") or 0), str(row.get("symbol") or ""))

    ranked.sort(key=rank_key)
    for rank, record in enumerate(ranked, 1):
        record["pick_rank"] = rank
    return ranked
