# modules/data_freshness.py
"""
Sovereign AI — Data Freshness & Quality Engine

Provides hard freshness rules:
  - Dashboard badges: FRESH / STALE / EXPIRED
  - BUY label blocking when data exceeds age threshold
  - Provider failure tracking (yfinance / NSE / pnsea)
  - Universe staleness alerting (>20% stale triggers alert)
"""

from __future__ import annotations

import time
import hashlib
import math
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime
from zoneinfo import ZoneInfo
from enum import StrEnum
from typing import Any

from core.observability.logger import get_logger
from config import MAX_FUNDAMENTAL_AGE_DAYS, STALE_DATA_WARNING_DAYS
from modules.db_utils import get_db_connection
from db.date_utils import strict_normalize_date
from modules.symbol_utils import active_scan_symbols, canonical_symbol

_log = get_logger(__name__)


# Quarterly fundamentals follow the same age limits as the scoring engine.
# A scan timestamp is distinct from the availability date of a filing.
FRESH_MAX_DAYS = min(STALE_DATA_WARNING_DAYS, MAX_FUNDAMENTAL_AGE_DAYS)
STALE_MAX_DAYS = MAX_FUNDAMENTAL_AGE_DAYS
BUY_BLOCK_AGE_DAYS = MAX_FUNDAMENTAL_AGE_DAYS

UNIVERSE_STALE_ALERT_PCT = 20.0  # Alert if >20% universe is stale


class FreshnessStatus(StrEnum):
    FRESH = "FRESH"
    STALE = "STALE"
    EXPIRED = "EXPIRED"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True)
class FreshnessReport:
    status: FreshnessStatus
    latest_as_of_date: str | None
    age_days: int | None
    source: str
    data_quality: float  # 0-100
    scheduled_refresh: dict[str, Any]
    universe_counts: dict[str, int | None]
    universe_version: str
    alert_message: str | None
    buy_block_age_days: int = BUY_BLOCK_AGE_DAYS
    available: bool = True
    fresh_max_days: int = FRESH_MAX_DAYS
    stale_max_days: int = STALE_MAX_DAYS


@dataclass(frozen=True)
class ProviderHealth:
    name: str
    success_rate: float
    total_calls: int
    last_success: str | None
    last_failure: str | None
    status: str  # "healthy", "degraded", "down"


@dataclass(frozen=True)
class UniverseQuality:
    total_stocks: int
    fresh_count: int
    stale_count: int
    expired_count: int
    incomplete_count: int
    stale_pct: float | None
    alert_active: bool
    alert_message: str | None
    universe_version: str
    observed_count: int
    missing_count: int | None
    buy_eligible_count: int
    available: bool = True


@dataclass(frozen=True)
class StockFreshness:
    status: FreshnessStatus
    source_date: str | None
    age_days: int | None
    buy_eligible: bool
    reason: str
    complete: bool


# ── Internal DB helpers ──────────────────────────────────────────────────────

def _get_stocks_connection():
    from db.db_core import DB_PATH

    return get_db_connection(DB_PATH)

def _get_cache_connection():
    return get_db_connection("data_cache.db")


# ── Phase 4.5: Actual Provider Call Tracking ─────────────────────────────────

class ProviderCallTracker:
    """Tracks actual per-provider success/failure counts in SQLite.

    Usage:
        tracker = ProviderCallTracker()
        tracker.record("yfinance", success=True)
        tracker.record("yfinance", success=False, error="401 Unauthorized")
    """

    _instance = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._initialized = False  # type: ignore
        return cls._instance

    def __init__(self):
        if self._initialized:  # type: ignore
            return
        self._initialized = True
        self._init_db()

    def _init_db(self):
        try:
            with _get_cache_connection() as conn:
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS provider_call_log (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        provider TEXT NOT NULL,
                        success INTEGER NOT NULL,
                        error_message TEXT,
                        recorded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                """)
                conn.execute("""
                    CREATE INDEX IF NOT EXISTS idx_provider_call_provider
                    ON provider_call_log (provider, recorded_at)
                """)
                conn.commit()
        except Exception as e:
            _log.error(f"Caught unhandled exception: {e}", exc_info=True)

    def record(self, provider: str, success: bool, error: str | None = None):
        """Record a single provider call outcome."""
        try:
            with _get_cache_connection() as conn:
                conn.execute(
                    "INSERT INTO provider_call_log (provider, success, error_message) VALUES (?, ?, ?)",
                    (provider, 1 if success else 0, error),
                )
                conn.commit()
        except Exception as e:
            _log.error(f"Caught unhandled exception: {e}", exc_info=True)

    def get_stats(self, provider: str, window_hours: int = 24) -> dict:
        """Get success/failure stats for a provider within a time window."""
        try:
            with _get_cache_connection() as conn:
                import sqlite3 as _sqlite3
                conn.row_factory = _sqlite3.Row
                cutoff = time.time() - (window_hours * 3600)
                row = conn.execute(
                    """SELECT
                        COUNT(*) as total,
                        SUM(CASE WHEN success = 1 THEN 1 ELSE 0 END) as successes,
                        MAX(CASE WHEN success = 1 THEN recorded_at END) as last_success,
                        MAX(CASE WHEN success = 0 THEN recorded_at END) as last_failure
                    FROM provider_call_log
                    WHERE provider = ? AND recorded_at > datetime(?, 'unixepoch')""",
                    (provider, cutoff),
                ).fetchone()
                total = row["total"] or 0
                successes = row["successes"] or 0
                return {
                    "total": total,
                    "successes": successes,
                    "success_rate": round((successes / total) * 100, 1) if total > 0 else 0.0,
                    "last_success": row["last_success"],
                    "last_failure": row["last_failure"],
                }
        except Exception as e:
            _log.error(f"Caught unhandled exception: {e}", exc_info=True)
            return {"total": 0, "successes": 0, "success_rate": 0.0, "last_success": None, "last_failure": None}

    def prune(self, keep_hours: int = 168):
        """Remove entries older than keep_hours (default: 7 days)."""
        try:
            with _get_cache_connection() as conn:
                cutoff = time.time() - (keep_hours * 3600)
                conn.execute(
                    "DELETE FROM provider_call_log WHERE recorded_at < datetime(?, 'unixepoch')",
                    (cutoff,),
                )
                conn.commit()
        except Exception as e:
            _log.error(f"Caught unhandled exception: {e}", exc_info=True)


# Module-level singleton for easy import
provider_tracker = ProviderCallTracker()




def _market_today() -> date:
    return datetime.now(ZoneInfo("Asia/Kolkata")).date()


def classify_freshness(age_days: int | None) -> FreshnessStatus:
    if age_days is None or age_days < 0:
        return FreshnessStatus.UNKNOWN
    if age_days <= FRESH_MAX_DAYS:
        return FreshnessStatus.FRESH
    if age_days <= STALE_MAX_DAYS:
        return FreshnessStatus.STALE
    return FreshnessStatus.EXPIRED


def should_block_buy_label(age_days: int | None) -> bool:
    return age_days is None or age_days < 0 or age_days > BUY_BLOCK_AGE_DAYS


def _valid_score_price(record: dict) -> bool:
    try:
        score, price = float(record.get("score")), float(record.get("price"))
        return math.isfinite(score) and 0 <= score <= 100 and math.isfinite(price) and price > 0
    except (ValueError, TypeError):
        return False


def assess_stock_freshness(record: dict, *, reference_date: date | None = None,
                           historical: bool = False) -> StockFreshness:
    """Assess source age and provenance using one market-local calendar."""
    reference = reference_date or _market_today()
    source = record.get("source_as_of_date") if historical and record.get("batch_id") else record.get("as_of_date")
    capture = record.get("source_updated_at") if historical else record.get("updated_at")

    def unknown(reason, normalized=None):
        return StockFreshness(FreshnessStatus.UNKNOWN, normalized, None, False, reason, False)

    flags = str(record.get("data_quality_flags") or "").upper()
    if "PIT_GATE_SKIPPED_MISSING_DATES" in flags:
        return unknown("Fundamental source or report date missing")
    if "UNPARSEABLE_AS_OF_DATE" in flags:
        return unknown("Source date invalid")
    if source is None or (isinstance(source, str) and not source.strip()):
        return unknown("Source date missing")
    try:
        normalized = strict_normalize_date(source)
        source_day = date.fromisoformat(normalized)
    except (ValueError, TypeError, OverflowError):
        return unknown("Source date invalid")
    if source_day > reference:
        return unknown("Source date is in the future", normalized)
    if capture is not None and capture != "":
        try:
            capture_day = date.fromisoformat(strict_normalize_date(capture))
        except (ValueError, TypeError, OverflowError):
            return unknown("Capture date invalid", normalized)
        if capture_day > reference:
            return unknown("Capture date is in the future", normalized)
        if source_day > capture_day:
            return unknown("Source date is after capture", normalized)

    age = (reference - source_day).days
    status = classify_freshness(age)
    complete = _valid_score_price(record)
    if not complete:
        return StockFreshness(status, normalized, age, False, "Score or price missing or invalid", False)
    blocked = should_block_buy_label(age)
    if not blocked and record.get("price_history_source") == "nse_bhavcopy_sparse":
        return StockFreshness(status, normalized, age, False, "Incomplete NSE trading sessions", True)
    reason = f"Source data is {age} days old" if blocked else f"Source data within {BUY_BLOCK_AGE_DAYS}-day BUY window"
    return StockFreshness(status, normalized, age, not blocked, reason, True)


def _date_age_days(date_str: str | None) -> int | None:
    """Compatibility helper for callers that only need the source date age."""
    result = assess_stock_freshness({"as_of_date": date_str, "score": 0, "price": 1})
    return result.age_days


def stock_signal_fields(record: dict, *, reference_date: date | None = None,
                        historical: bool = False) -> dict:
    """Normalize the persisted rating and enforce freshness for all BUY paths."""
    freshness = assess_stock_freshness(record, reference_date=reference_date, historical=historical)
    rating = str(record.get("rating") or "").strip().upper()
    actions = {"BUY": "BUY", "STRONG BUY": "BUY", "STRONG BUY (ELITE)": "BUY",
               "WATCH": "WATCH", "HOLD": "WATCH", "REJECT": "REJECT",
               "AVOID": "REJECT", "DISQUALIFIED": "DISQUALIFIED"}
    action = actions.get(rating)
    if action is None:
        try:
            score = float(record.get("score") or 0)
        except (ValueError, TypeError):
            score = 0
        action = "BUY" if score >= 92 else "WATCH" if score >= 80 else "REJECT" if score >= 60 else "DISQUALIFIED"
    if action == "BUY" and not freshness.buy_eligible:
        action = "WATCH"
    return {
        "signal_action": action,
        "freshness_status": freshness.status,
        "freshness_source_date": freshness.source_date,
        "freshness_age_days": freshness.age_days,
        "freshness_reason": freshness.reason,
        "buy_eligible": freshness.buy_eligible,
    }


def _universe_version(symbols: list[str]) -> str:
    return hashlib.sha256("\n".join(sorted(symbols)).encode()).hexdigest()[:16]


def _read_active_records(conn, symbols: list[str]) -> dict[str, dict]:
    """Use current picks, including older records retained after partial scans."""
    conn.row_factory = sqlite3.Row
    active = set(symbols)
    records = {}
    columns = {row[1] for row in conn.execute("PRAGMA table_info(multibaggers)")}
    quality_flags = "data_quality_flags" if "data_quality_flags" in columns else "NULL AS data_quality_flags"
    quote_date = "last_price_date" if "last_price_date" in columns else "NULL AS last_price_date"
    report = "quarter_end" if "quarter_end" in columns else "NULL AS quarter_end"
    history = "price_history_source" if "price_history_source" in columns else "NULL AS price_history_source"
    momentum = ", ".join(name if name in columns else f"NULL AS {name}" for name in ("ret_3m", "ret_6m"))
    for row in conn.execute(
        f"SELECT symbol, score, price, as_of_date, updated_at, {quality_flags}, {quote_date}, {report}, {history}, {momentum} "
        "FROM multibaggers ORDER BY updated_at DESC, symbol"
    ):
        record = dict(row)
        symbol = canonical_symbol(record["symbol"] or "")
        if symbol in active and (symbol not in records or record["symbol"] == symbol):
            records[symbol] = record
    return records


def _momentum_refresh(records: list[dict], today: date) -> list[str]:
    """Prioritize lagging quotes on existing leaders using the scanner's session windows."""
    from modules.adapters.bhavcopy_history import market_returns
    from modules.pick_selection import MIN_RETURN_3M, MIN_RETURN_6M, MIN_SCREEN_SCORE, number

    pool = [row for row in records if row["symbol"].endswith(".NS") and float(row["score"]) >= MIN_SCREEN_SCORE]
    if not pool:
        return []
    try:
        session, market = market_returns(today)
        if session is None or not 0 <= (today - session).days <= 7:
            return []
        leaders = market.loc[(market.r3 >= MIN_RETURN_3M) & (market.r6 >= MIN_RETURN_6M)]
    except (OSError, KeyError, ValueError, TypeError) as exc:
        _log.warning("shortlist.market_unavailable", error=str(exc))
        return []
    pending = []
    for row in pool:
        symbol = row["symbol"]
        # Also revisit former leaders after reversals so yesterday's WATCH
        # cannot stay on the shortlist simply because the stock lost momentum.
        previously_strong = ((number(row, "ret_3m") or 0) >= MIN_RETURN_3M
                             and (number(row, "ret_6m") or 0) >= MIN_RETURN_6M)
        if symbol[:-3] not in market.index or (symbol[:-3] not in leaders.index and not previously_strong):
            continue
        previous = str(row.get("last_price_date") or "")[:10]
        if previous < session.isoformat():
            pending.append((not previous, -float(row["score"]), symbol))
    return [symbol for _, _, symbol in sorted(pending)]


def refresh_candidates() -> list[str]:
    """Interleave filing repairs with newer NSE quotes for momentum candidates."""
    symbols = active_scan_symbols()
    with closing(_get_stocks_connection()) as conn:
        records = _read_active_records(conn, symbols)
    today = _market_today()
    groups = [[], [], [], []]
    fresh = []
    for symbol in symbols:
        if symbol not in records:
            groups[2].append(symbol)
            continue
        evidence = assess_stock_freshness(records[symbol], reference_date=today)
        if not evidence.complete:
            groups[1].append(symbol)
        elif evidence.status == FreshnessStatus.EXPIRED:
            groups[0].append(symbol)
        elif evidence.status == FreshnessStatus.STALE:
            groups[3].append(symbol)
        elif evidence.buy_eligible:
            fresh.append({**records[symbol], "symbol": symbol})
    groups.append(_momentum_refresh(fresh, today))
    # Interleave categories so one unavailable source cannot starve the others.
    from itertools import zip_longest

    return [symbol for batch in zip_longest(*groups) for symbol in batch if symbol]


def _summarize_universe(symbols: list[str], assessments: dict[str, StockFreshness]) -> UniverseQuality:
    total = len(symbols)
    missing = total - len(assessments)
    complete = [item for item in assessments.values() if item.complete]
    fresh = sum(item.status == FreshnessStatus.FRESH for item in complete)
    stale = sum(item.status == FreshnessStatus.STALE for item in complete)
    expired = sum(item.status == FreshnessStatus.EXPIRED for item in complete)
    incomplete = total - len(complete)
    stale_pct = 100 * (stale + expired + incomplete) / total if total else 0.0
    alert = stale_pct > UNIVERSE_STALE_ALERT_PCT
    return UniverseQuality(
        total_stocks=total, fresh_count=fresh, stale_count=stale, expired_count=expired,
        incomplete_count=incomplete, stale_pct=round(stale_pct, 1), alert_active=alert,
        alert_message=(f"{stale_pct:.0f}% of the active universe ({stale + expired + incomplete}/{total}) "
                       "has stale, expired or incomplete data." if alert else None),
        universe_version=_universe_version(symbols), observed_count=len(assessments),
        missing_count=missing, buy_eligible_count=sum(item.buy_eligible for item in complete),
    )


def _unavailable_quality(symbols: list[str]) -> UniverseQuality:
    return UniverseQuality(
        total_stocks=len(symbols), fresh_count=0, stale_count=0, expired_count=0, incomplete_count=0,
        stale_pct=None, alert_active=True, alert_message="Universe quality unavailable",
        universe_version=_universe_version(symbols), observed_count=0, missing_count=None,
        buy_eligible_count=0, available=False,
    )


def _universe_counts(quality: UniverseQuality) -> dict[str, int | None]:
    return {"fresh": quality.fresh_count, "stale": quality.stale_count, "expired": quality.expired_count,
            "incomplete": quality.incomplete_count, "total": quality.total_stocks,
            "observed": quality.observed_count, "missing": quality.missing_count,
            "buy_eligible": quality.buy_eligible_count}


def get_freshness_report() -> FreshnessReport:
    """Report latest valid source date and full active-universe coverage."""
    symbols = active_scan_symbols()
    try:
        with closing(_get_stocks_connection()) as conn:
            records = _read_active_records(conn, symbols)
            reference = _market_today()
            assessments = {s: assess_stock_freshness(row, reference_date=reference) for s, row in records.items()}
            quality = _summarize_universe(symbols, assessments)
            latest = min((item for item in assessments.values() if item.complete and item.age_days is not None),
                         key=lambda item: item.age_days, default=None)
            return FreshnessReport(
                status=latest.status if latest else FreshnessStatus.UNKNOWN,
                latest_as_of_date=latest.source_date if latest else None,
                age_days=latest.age_days if latest else None,
                source="multibaggers", data_quality=round(100 * (quality.total_stocks - quality.incomplete_count)
                                                         / quality.total_stocks, 1) if quality.total_stocks else 0.0,
                scheduled_refresh=_get_scheduled_refresh_status(conn),
                universe_counts=_universe_counts(quality), universe_version=quality.universe_version,
                alert_message=quality.alert_message,
            )
    except Exception as exc:
        _log.error("Freshness report unavailable", error=str(exc))
        quality = _unavailable_quality(symbols)
        return FreshnessReport(
            status=FreshnessStatus.UNKNOWN, latest_as_of_date=None, age_days=None,
            source="error", data_quality=0.0, scheduled_refresh={"status": "unavailable"},
            universe_counts=_universe_counts(quality), universe_version=quality.universe_version,
            alert_message=quality.alert_message, available=False,
        )


def _get_scheduled_refresh_status(conn) -> dict[str, Any]:
    """Report the last persisted capture and the latest tracked scan outcome."""
    market_zone = ZoneInfo("Asia/Kolkata")
    summary: dict[str, Any] = {"status": "unknown", "last_scan": None}
    last_dt = None
    try:
        row = conn.execute("SELECT MAX(updated_at) as last_update FROM multibaggers").fetchone()
        last_update = row["last_update"] if row else None
        if last_update:
            last_dt = datetime.fromisoformat(str(last_update))
            if last_dt.tzinfo is None:
                last_dt = last_dt.replace(tzinfo=market_zone)
            age_hours = (datetime.now(market_zone) - last_dt).total_seconds() / 3600
            summary.update(
                last_scan=str(last_update),
                age_hours=round(age_hours, 1) if age_hours >= 0 else None,
                status="invalid_date" if age_hours < 0 else "recent" if age_hours < 24 else "overdue",
            )
    except (ValueError, TypeError):
        summary["status"] = "invalid_date"
    except Exception as exc:
        _log.warning("Scan capture time unavailable", error=str(exc))
        summary["status"] = "unavailable"

    try:
        from worker.auto_refresh import dashboard_status

        summary["automatic"] = dashboard_status()
    except Exception as exc:
        _log.warning("Automatic refresh status unavailable", error=str(exc))

    # The scan may have failed after updating some, all, or none of the rows.
    # Use the job registry to distinguish that outcome from capture age.
    try:
        from worker.jobs import ACTIVE_STATES, latest_scan_job

        latest = latest_scan_job()
        if latest is not None:
            when = latest.get("finished_at") or latest["created_at"]
            job_dt = datetime.fromisoformat(when)
            if latest["status"] in ACTIVE_STATES or last_dt is None or job_dt >= last_dt:
                summary["job_status"] = latest["status"]
                summary["job_progress"] = {
                    key: latest["progress"][key] for key in ("total", "processed", "succeeded", "failed")
                }
                summary["job_timestamp"] = when
                if latest["status"] != "completed":
                    summary["status"] = latest["status"]
    except Exception as exc:
        _log.warning("Scan job status unavailable", error=str(exc))

    return summary


def get_provider_health() -> list[ProviderHealth]:
    """
    Phase 4.5: Return actual measured provider health from call log.
    Falls back to legacy cache-inference if no call log data exists.
    """
    providers_result = []
    tracker = ProviderCallTracker()

    for pname in ["yfinance", "pnsea", "nsepython"]:
        stats = tracker.get_stats(pname, window_hours=24)

        if stats["total"] > 0:
            # Actual measured data available
            rate = stats["success_rate"]
            status = "healthy" if rate > 70 else "degraded" if rate > 30 else "down"

            providers_result.append(
                ProviderHealth(
                    name=pname,
                    success_rate=rate,
                    total_calls=stats["total"],
                    last_success=stats["last_success"],
                    last_failure=stats["last_failure"],
                    status=status,
                )
            )
        else:
            # No call log data — fall back to cache-based inference
            try:
                with _get_cache_connection() as conn:
                    conn.row_factory = __import__("sqlite3").Row
                    now = time.time()
                    one_day_ago = now - 86400

                    total_row = conn.execute(
                        "SELECT COUNT(*) as cnt FROM cache WHERE key LIKE 'fund_%'"
                    ).fetchone()
                    total = total_row["cnt"] if total_row else 0

                    recent_row = conn.execute(
                        "SELECT COUNT(*) as cnt FROM cache WHERE key LIKE 'fund_%' AND timestamp > ?",
                        (one_day_ago,),
                    ).fetchone()
                    recent = recent_row["cnt"] if recent_row else 0

                    fresh_pct = (recent / max(total, 1)) * 100
                    # Conservative estimate from cache
                    rate = min(100.0, fresh_pct * 0.8)
                    status = "healthy" if rate > 70 else "degraded" if rate > 30 else "down"

                    providers_result.append(
                        ProviderHealth(
                            name=pname,
                            success_rate=round(rate, 1),
                            total_calls=total if pname == "yfinance" else total // 3,
                            last_success=datetime.fromtimestamp(now).isoformat() if rate > 50 else None,
                            last_failure=None,
                            status=f"{status} (inferred)",
                        )
                    )
            except Exception as e:
                _log.error(f"Caught unhandled exception: {e}", exc_info=True)
                providers_result.append(
                    ProviderHealth(pname, 0.0, 0, None, None, "unknown")
                )

    return providers_result


def _default_provider_health() -> list[ProviderHealth]:
    return [
        ProviderHealth("yfinance", 0.0, 0, None, None, "unknown"),
        ProviderHealth("pnsea", 0.0, 0, None, None, "unknown"),
        ProviderHealth("nsepython", 0.0, 0, None, None, "unknown"),
    ]



def get_universe_quality() -> UniverseQuality:
    """Measure freshness against the same configured symbols used by the scanner."""
    symbols = active_scan_symbols()
    try:
        with closing(_get_stocks_connection()) as conn:
            records = _read_active_records(conn, symbols)
            reference = _market_today()
            return _summarize_universe(symbols, {
                s: assess_stock_freshness(row, reference_date=reference) for s, row in records.items()
            })
    except Exception as exc:
        _log.error("Universe quality unavailable", error=str(exc))
        return _unavailable_quality(symbols)
