# db/repository.py
"""
Sovereign AI Trading Engine — Database Repository Layer (v4.0)

Consolidation of the legacy database.py into the modern db/ package.
Uses SQLAlchemy engine from db/engine.py for connection management
while preserving the pandas-based data pipeline interface.

All public functions maintain identical signatures to the legacy module
for backwards compatibility.
"""

import json
import math
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

import pandas as pd

from core.observability.logger import get_logger
from db.date_utils import normalize_as_of_date, strict_normalize_date
from db.engine import IS_SQLITE, engine
from modules.db_utils import get_db_connection, resolve_db_path
from modules.runtime_settings import runtime_settings

_log = get_logger("db.repository")

# ── Constants ─────────────────────────────────────────────────────────────────
_db_raw = str(getattr(engine.url, "database", "stocks.db") or "stocks.db")
DB_NAME = resolve_db_path(_db_raw)
DB_BUSY_TIMEOUT_MS = runtime_settings.sqlite_busy_timeout_ms
SQLITE_WRITE_RETRIES = runtime_settings.sqlite_write_retries
SQLITE_RETRY_BASE_SECONDS = runtime_settings.sqlite_retry_base_seconds
PIT_RETENTION_DAYS = 365 * 3


# ── Internal Utilities ────────────────────────────────────────────────────────


def _normalize_as_of_date(value=None):
    """Compatibility wrapper for the shared DB date normalizer."""
    return normalize_as_of_date(value)


def _is_sqlite_lock_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return "database is locked" in msg or "database table is locked" in msg


def _run_sqlite_write_with_retry(write_fn, operation_name):
    """Retry wrapper for SQLite write operations with exponential backoff."""
    if not IS_SQLITE:
        # PostgreSQL handles concurrency natively; skip retry logic
        return write_fn()

    for attempt in range(SQLITE_WRITE_RETRIES):
        try:
            return write_fn()
        except Exception as exc:
            if _is_sqlite_lock_error(exc) and attempt < SQLITE_WRITE_RETRIES - 1:
                wait = SQLITE_RETRY_BASE_SECONDS * (2**attempt)
                _log.warning(f"SQLite lock during {operation_name}; retrying in {wait:.2f}s.")
                time.sleep(wait)
                continue
            raise


# ── Connection Factory ────────────────────────────────────────────────────────


def get_connection():
    """
    Return a raw DBAPI connection from the SQLAlchemy engine pool.

    For SQLite: applies WAL mode and busy_timeout pragmas via db_utils.
    For PostgreSQL: returns a pooled psycopg connection.

    Callers are responsible for closing the connection.
    """
    if IS_SQLITE:
        return get_db_connection(DB_NAME)

    return engine.raw_connection()


# ── Schema Introspection (SQLite-specific) ────────────────────────────────────


def _table_columns(conn, table_name):
    """Return set of column names for a table (SQLite PRAGMA)."""
    rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    return {row[1] for row in rows}


def _table_exists(conn, table_name):
    """Check if a table exists (SQLite sqlite_master)."""
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone()
    return row is not None


def _ensure_column(conn, table_name, column_name, column_type):
    """Add a column if it doesn't exist (SQLite ALTER TABLE)."""
    columns = _table_columns(conn, table_name)
    if column_name not in columns:
        conn.execute(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_type}")


# ── PIT Table DDL ─────────────────────────────────────────────────────────────

_QUARTERLY_COLUMNS = {
    "quarterly_as_of_date": "DATE", "quarterly_source": "TEXT", "quarterly_date_estimated": "INTEGER",
    "quarterly_sales_yoy": "REAL", "quarterly_sales_yoy_prev": "REAL", "quarterly_pat_yoy_prev": "REAL",
    "quarterly_pat_cr": "REAL", "quarterly_pat_year_ago_cr": "REAL", "quarterly_net_margin": "REAL",
    "quarterly_net_margin_year_ago": "REAL", "quarterly_operating_margin": "REAL",
    "quarterly_operating_margin_year_ago": "REAL", "margin_expansion_slope": "REAL",
}

_ENTRY_COLUMNS = ("sma_20", "sma_50", "sma_200", "sma_50_change_20d", "prior_high_20d",
                  "prior_low_5d", "volume_ratio_20d", "previous_close")


# Inputs used by the current shortlist that legacy snapshots did not retain.
_SHORTLIST_COLUMNS = {
    "rating": "TEXT", "sales_growth": "REAL", "roe": "REAL", "peg_ratio": "REAL",
    "data_confidence": "REAL", "data_quality_flags": "TEXT", "technical_signal": "TEXT",
    "atr": "REAL", "rsi": "REAL", "screen_version": "INTEGER",
}


def _ensure_fundamentals_pit_table(conn):
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS fundamentals_pit (
            symbol TEXT NOT NULL,
            as_of_date DATE NOT NULL,
            price REAL,
            sector TEXT,
            score REAL,
            sales_cagr_5y REAL,
            avg_roe_5y REAL,
            pe_ratio REAL,
            debt_equity REAL,
            market_cap_cr REAL,
            cfo_pat_ratio REAL,
            high_52w REAL,
            low_52w REAL,
            roce REAL,
            median_pat_growth REAL,
            ret_1m REAL,
            ret_3m REAL,
            ret_6m REAL,
            vol_breakout REAL,
            dist_from_52w_high REAL,
            ml_rank_score REAL,
            source_updated_at TEXT,
            PRIMARY KEY (symbol, as_of_date)
        )
        """
    )
    _ensure_column(conn, "fundamentals_pit", "promoter_holding", "REAL")
    _ensure_column(conn, "fundamentals_pit", "fii_holding", "REAL")
    _ensure_column(conn, "fundamentals_pit", "dii_holding", "REAL")
    _ensure_column(conn, "fundamentals_pit", "net_margin_pct", "REAL")
    _ensure_column(conn, "fundamentals_pit", "asset_turnover", "REAL")
    _ensure_column(conn, "fundamentals_pit", "financial_leverage", "REAL")
    _ensure_column(conn, "fundamentals_pit", "roa_pct", "REAL")
    _ensure_column(conn, "fundamentals_pit", "ocf_yield", "REAL")
    _ensure_column(conn, "fundamentals_pit", "earnings_velocity_qoq", "REAL")
    _ensure_column(conn, "fundamentals_pit", "earnings_velocity_yoy", "REAL")
    _ensure_column(conn, "fundamentals_pit", "source_as_of_date", "DATE")
    _ensure_column(conn, "fundamentals_pit", "report_date", "DATE")
    _ensure_column(conn, "fundamentals_pit", "batch_id", "TEXT")
    for field, kind in _QUARTERLY_COLUMNS.items():
        _ensure_column(conn, "fundamentals_pit", field, kind)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS shortlist_universe (
            capture_day DATE PRIMARY KEY,
            sectors_json TEXT NOT NULL
        )
    """)
    for field, kind in _SHORTLIST_COLUMNS.items():
        _ensure_column(conn, "fundamentals_pit", field, kind)
    for field in _ENTRY_COLUMNS:
        _ensure_column(conn, "fundamentals_pit", field, "REAL")
    for field, kind in (("pledge_pct", "REAL"), ("pledge_report_date", "DATE"),
                        ("pledge_published_date", "DATE"), ("pledge_source", "TEXT"),
                        ("last_price_date", "DATE"), ("price_history_source", "TEXT"),
                        ("avg_volume_10d", "REAL"), ("history_bars_1y", "INTEGER"),
                        ("rs_rating", "REAL")):
        _ensure_column(conn, "fundamentals_pit", field, kind)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS pit_sync_outbox (
            batch_id TEXT PRIMARY KEY,
            payload TEXT NOT NULL
        )
    """)
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_fundamentals_pit_as_of_date
        ON fundamentals_pit (as_of_date)
        """
    )


def _ensure_dq_sector_limits_table(conn):
    """Create the dq_sector_limits table if it does not exist (SQLite runtime path)."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS dq_sector_limits (
            sector TEXT NOT NULL,
            metric TEXT NOT NULL,
            min_val REAL NOT NULL,
            max_val REAL NOT NULL,
            auto_scale_threshold REAL,
            PRIMARY KEY (sector, metric)
        )
        """
    )


# ── Runtime Schema Migration ─────────────────────────────────────────────────


def _ensure_runtime_schema():
    """
    Ensure runtime schema is upgraded for point-in-time storage and
    all column additions across phases.
    """
    conn = get_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        if _table_exists(conn, "multibaggers"):
            _ensure_column(conn, "multibaggers", "as_of_date", "DATE")
            _ensure_column(conn, "multibaggers", "last_audited", "TIMESTAMP")
            _ensure_column(conn, "multibaggers", "down_from_52w_high", "REAL")
        if _table_exists(conn, "valuation_metrics"):
            _ensure_column(conn, "valuation_metrics", "as_of_date", "DATE")

        if _table_exists(conn, "multibaggers"):
            # Phase 10: Research Layer
            _ensure_column(conn, "multibaggers", "conviction_score", "REAL")
            _ensure_column(conn, "multibaggers", "conviction_boost", "REAL")
            _ensure_column(conn, "multibaggers", "institutional_interest", "INTEGER")
            _ensure_column(conn, "multibaggers", "super_investors", "TEXT")
            # V3.1 columns
            _ensure_column(conn, "multibaggers", "data_quality", "REAL")
            _ensure_column(conn, "multibaggers", "data_quality_flags", "TEXT")
            _ensure_column(conn, "multibaggers", "data_confidence", "REAL")
            _ensure_column(conn, "multibaggers", "f_score_method", "TEXT")
            _ensure_column(conn, "multibaggers", "f_score_max", "INTEGER")
            # Backtest columns
            _ensure_column(conn, "multibaggers", "backtest_cagr", "REAL")
            _ensure_column(conn, "multibaggers", "backtest_win_rate", "REAL")
            _ensure_column(conn, "multibaggers", "backtest_max_dd", "REAL")
            _ensure_column(conn, "multibaggers", "backtest_sharpe", "REAL")
            # Hybrid Scoring (ML) columns
            _ensure_column(conn, "multibaggers", "ml_predicted_return", "REAL")
            _ensure_column(conn, "multibaggers", "shap_breakdown", "TEXT")
            _ensure_column(conn, "multibaggers", "shap_top_drivers", "TEXT")
            _ensure_column(conn, "multibaggers", "ocf_yield", "REAL")
            _ensure_column(conn, "multibaggers", "earnings_velocity_qoq", "REAL")
            _ensure_column(conn, "multibaggers", "earnings_velocity_yoy", "REAL")
            _ensure_column(conn, "multibaggers", "quarter_end", "DATE")
            for field, kind in _QUARTERLY_COLUMNS.items():
                _ensure_column(conn, "multibaggers", field, kind)
            for field in _ENTRY_COLUMNS:
                _ensure_column(conn, "multibaggers", field, "REAL")
            # 52W Range columns
            _ensure_column(conn, "multibaggers", "high_52w", "REAL")
            _ensure_column(conn, "multibaggers", "low_52w", "REAL")
            # Multibagger Hunt columns
            _ensure_column(conn, "multibaggers", "pledge_pct", "REAL")
            _ensure_column(conn, "multibaggers", "pledge_report_date", "DATE")
            _ensure_column(conn, "multibaggers", "pledge_published_date", "DATE")
            _ensure_column(conn, "multibaggers", "pledge_source", "TEXT")
            _ensure_column(conn, "multibaggers", "data_source", "TEXT")
            _ensure_column(conn, "multibaggers", "data_freshness", "TEXT")
            _ensure_column(conn, "multibaggers", "piotroski_score", "INTEGER")
            # Momentum Features
            _ensure_column(conn, "multibaggers", "ret_1m", "REAL")
            _ensure_column(conn, "multibaggers", "ret_3m", "REAL")
            _ensure_column(conn, "multibaggers", "ret_6m", "REAL")
            _ensure_column(conn, "multibaggers", "avg_volume_10d", "REAL")
            _ensure_column(conn, "multibaggers", "last_price_date", "DATE")
            _ensure_column(conn, "multibaggers", "price_history_source", "TEXT")
            _ensure_column(conn, "multibaggers", "history_bars_1y", "INTEGER")
            _ensure_column(conn, "multibaggers", "vol_breakout", "REAL")
            _ensure_column(conn, "multibaggers", "dist_from_52w_high", "REAL")
            # New Fundamental Scores
            _ensure_column(conn, "multibaggers", "roce", "REAL")
            _ensure_column(conn, "multibaggers", "median_pat_growth", "REAL")
            # ML Rank Score
            _ensure_column(conn, "multibaggers", "ml_rank_score", "REAL")
            # Sprint 1: Compounding Lens columns
            _ensure_column(conn, "multibaggers", "revenue_cagr_3y", "REAL")
            _ensure_column(conn, "multibaggers", "revenue_cagr_5y", "REAL")
            _ensure_column(conn, "multibaggers", "pat_cagr_3y", "REAL")
            _ensure_column(conn, "multibaggers", "pat_cagr_5y", "REAL")
            _ensure_column(conn, "multibaggers", "eps_cagr_3y", "REAL")
            _ensure_column(conn, "multibaggers", "eps_cagr_5y", "REAL")
            _ensure_column(conn, "multibaggers", "cagr_consistency", "TEXT")
            _ensure_column(conn, "multibaggers", "dividend_yield", "REAL")
            _ensure_column(conn, "multibaggers", "dividend_payout", "REAL")
            _ensure_column(conn, "multibaggers", "cap_category", "TEXT")
            # DuPont ROE Decomposition
            _ensure_column(conn, "multibaggers", "net_margin_pct", "REAL")
            _ensure_column(conn, "multibaggers", "asset_turnover", "REAL")
            _ensure_column(conn, "multibaggers", "financial_leverage", "REAL")
            _ensure_column(conn, "multibaggers", "roa_pct", "REAL")

        _ensure_fundamentals_pit_table(conn)
        _ensure_dq_sector_limits_table(conn)
        conn.commit()
    finally:
        conn.close()


# ── PIT Snapshot Functions ────────────────────────────────────────────────────


_PIT_FIELDS = (
    "symbol", "as_of_date", "price", "sector", "score",
    "sales_cagr_5y", "avg_roe_5y", "pe_ratio", "debt_equity",
    "market_cap_cr", "cfo_pat_ratio", "high_52w", "low_52w",
    "roce", "median_pat_growth", "ret_1m", "ret_3m", "ret_6m",
    "vol_breakout", "dist_from_52w_high", "ml_rank_score",
    "promoter_holding", "fii_holding", "dii_holding",
    "net_margin_pct", "asset_turnover", "financial_leverage", "roa_pct",
    "ocf_yield", "earnings_velocity_qoq", "earnings_velocity_yoy",
    "source_updated_at", "source_as_of_date", "report_date", "batch_id",
    "pledge_pct", "pledge_report_date", "pledge_published_date", "pledge_source",
    "last_price_date", "price_history_source", "avg_volume_10d", "history_bars_1y", "rs_rating",
    *_QUARTERLY_COLUMNS,
    *_ENTRY_COLUMNS,
    *_SHORTLIST_COLUMNS,
)
_PIT_METRICS = (
    "score", "sales_cagr_5y", "avg_roe_5y", "pe_ratio", "debt_equity",
    "cfo_pat_ratio", "market_cap_cr", "promoter_holding", "fii_holding", "dii_holding",
)


def _sql_value(value):
    """Convert pandas scalars to DBAPI-compatible values, including NULL."""
    if pd.isna(value):
        return None
    if isinstance(value, datetime):
        return value.isoformat(sep=" ")
    if hasattr(value, "item"):
        return value.item()
    return value


def _prepare_snapshot(df_db, batch_id, *, observed_at=None):
    """Validate source dates and build records before opening a write transaction.

    A live scan supplies observed_at, since its score/price were only available
    at capture time. Explicit historical imports supply their own per-row
    as_of_date, which is the date the complete observation was known.
    """
    records = []
    metrics = []
    today = datetime.now(ZoneInfo("Asia/Kolkata")).date().isoformat()
    capture_day = observed_at.date().isoformat() if observed_at is not None else None
    for row in df_db.to_dict(orient="records"):
        symbol = row.get("symbol")
        if not isinstance(symbol, str) or not symbol.strip():
            raise ValueError("Snapshot requires a valid symbol")
        source_date = strict_normalize_date(row["as_of_date"])
        if source_date > (capture_day or today):
            raise ValueError(f"{symbol}: as_of_date {source_date} is after observation date")
        report_date = row.get("report_date")
        if pd.notna(report_date):
            from modules.pit_auditor import enforce_pit_gate

            report_date = strict_normalize_date(report_date)
            enforce_pit_gate(
                source_date, report_date, symbol=symbol,
                lag_days=60 if report_date[5:7] == "03" else 45,
            )
        else:
            report_date = None
        recorded_at = row.get("updated_at")
        recorded_day = strict_normalize_date(recorded_at) if pd.notna(recorded_at) else source_date
        decision_date = capture_day or max(source_date, recorded_day)
        if decision_date > today:
            raise ValueError(f"{symbol}: observation date is in the future")
        if pd.notna(row.get("quarterly_as_of_date")):
            quarterly_as_of = strict_normalize_date(row["quarterly_as_of_date"])
            if report_date is None or not report_date <= quarterly_as_of <= decision_date:
                raise ValueError(f"{symbol}: quarterly source date is inconsistent with the report and observation")
            row["quarterly_as_of_date"] = quarterly_as_of
        row.update(
            screen_version=12 if observed_at is not None else None,
            as_of_date=decision_date,
            source_as_of_date=row.get("source_as_of_date", source_date),
            report_date=report_date,
            source_updated_at=_sql_value(row.get("updated_at")),
            batch_id=batch_id,
        )
        for field in _PIT_FIELDS:
            if field not in {
                "symbol", "sector", "as_of_date", "source_updated_at", "rating", "technical_signal", "data_quality_flags",
                "source_as_of_date", "report_date", "batch_id",
                "pledge_report_date", "pledge_published_date", "pledge_source",
                "last_price_date", "price_history_source",
                "quarterly_as_of_date", "quarterly_source",
            } and pd.notna(row.get(field)):
                if not math.isfinite(float(row[field])):
                    raise ValueError(f"{symbol}: non-finite {field}")
        records.append(tuple(_sql_value(row.get(field)) for field in _PIT_FIELDS))
        for name in _PIT_METRICS:
            value = row.get(name)
            if pd.notna(value) and math.isfinite(float(value)):
                metrics.append((
                    symbol, name, float(value), report_date or "",
                    decision_date, _sql_value(row.get("data_source")) or "ScreenerLive",
                ))
    return records, metrics


def _persist_snapshot(conn, records, metrics, batch_id):
    _ensure_fundamentals_pit_table(conn)
    fields = ", ".join(_PIT_FIELDS)
    placeholders = ", ".join("?" for _ in _PIT_FIELDS)
    conn.executemany(
        f"INSERT OR REPLACE INTO fundamentals_pit ({fields}) VALUES ({placeholders})",
        records,
    )
    if metrics:
        conn.execute(
            "INSERT INTO pit_sync_outbox (batch_id, payload) VALUES (?, ?)",
            (batch_id, json.dumps(metrics, allow_nan=False)),
        )


def sync_pending_pit():
    """Replay durable mirror writes in commit order. Upserts make retries safe."""
    from modules.pit_auditor import PITDataStore

    def _sync():
        with closing(get_connection()) as conn, conn:
            # Serialize drains to prevent an older batch overwriting a newer one.
            conn.execute("BEGIN IMMEDIATE")
            pending = conn.execute(
                "SELECT batch_id, payload FROM pit_sync_outbox ORDER BY rowid"
            ).fetchall()
            if not pending:
                return
            pit_store = PITDataStore(db_name=str(Path(DB_NAME).with_name("pit_store.db")))
            try:
                for batch_id, payload in pending:
                    pit_store.insert_records(json.loads(payload))
                    conn.execute("DELETE FROM pit_sync_outbox WHERE batch_id = ?", (batch_id,))
            finally:
                pit_store.close()

    try:
        _run_sqlite_write_with_retry(_sync, "PIT mirror sync")
    except Exception as exc:
        # Primary data and pending batches are committed. The next save/startup
        # retries the mirror, even if the process died after a partial sync.
        _log.warning(f"PIT mirror sync pending: {exc}")


def _write_fundamentals_snapshot(df_db):
    """Persist explicitly dated historical observations and queue their mirror."""
    if df_db.empty:
        return
    batch_id = uuid4().hex
    records, metrics = _prepare_snapshot(df_db, batch_id)

    def _write():
        with closing(get_connection()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            _persist_snapshot(conn, records, metrics, batch_id)

    _run_sqlite_write_with_retry(_write, "fundamentals_pit snapshot upsert")
    sync_pending_pit()


def _backfill_fundamentals_pit_from_multibaggers():
    """Seed an empty history from current picks with recorded capture dates."""
    with closing(get_connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if not _table_exists(conn, "multibaggers"):
            return
        _ensure_fundamentals_pit_table(conn)
        if conn.execute("SELECT COUNT(*) FROM fundamentals_pit").fetchone()[0]:
            return

        source = pd.read_sql("SELECT * FROM multibaggers", conn)
        batch_id = uuid4().hex
        records = []
        metrics = []
        for row in source.to_dict(orient="records"):
            try:
                capture = strict_normalize_date(row.get("updated_at"))
                source_date = row.get("as_of_date")
                known_date = strict_normalize_date(source_date) if pd.notna(source_date) else capture
                if known_date > capture:
                    raise ValueError("source date after capture")
                row.update(
                    as_of_date=capture,
                    source_as_of_date=known_date if pd.notna(source_date) else None,
                )
                new_records, new_metrics = _prepare_snapshot(pd.DataFrame([row]), batch_id)
                records.extend(new_records)
                metrics.extend(new_metrics)
            except ValueError as exc:
                _log.warning(f"Skipping legacy history seed for {row.get('symbol')}: {exc}")
        if records:
            _persist_snapshot(conn, records, metrics, batch_id)


# Older snapshots may have used a filing date for live scores. The timestamp
# bounds availability of those rows until historical reconciliation is complete.
_PIT_AVAILABLE_DATE = "MAX(as_of_date, COALESCE(DATE(source_updated_at), as_of_date))"
_PIT_VALID_CAPTURE = """(
    source_updated_at IS NULL OR (
        DATE(source_updated_at) IS NOT NULL
        AND (batch_id IS NOT NULL OR DATE(source_updated_at) >= as_of_date)
    )
)"""


def get_fundamentals_snapshot_as_of(symbol, as_of_date=None):
    target_date = strict_normalize_date(as_of_date) if as_of_date is not None else _normalize_as_of_date()
    with closing(get_connection()) as conn, conn:
        _ensure_fundamentals_pit_table(conn)
        df = pd.read_sql(
            f"""SELECT * FROM fundamentals_pit
                WHERE symbol = ? AND {_PIT_VALID_CAPTURE}
                  AND {_PIT_AVAILABLE_DATE} <= ?
                ORDER BY {_PIT_AVAILABLE_DATE} DESC, as_of_date DESC
                LIMIT 1""",
            conn, params=(symbol, target_date),
        )
    return None if df.empty else df.iloc[0].to_dict()


def load_fundamentals_universe_as_of(as_of_date=None):
    """Latest available observation per symbol and latest availability date."""
    target_date = strict_normalize_date(as_of_date) if as_of_date is not None else _normalize_as_of_date()
    with closing(get_connection()) as conn, conn:
        _ensure_fundamentals_pit_table(conn)
        universe = pd.read_sql(
            f"""WITH ranked AS (
                    SELECT *, {_PIT_AVAILABLE_DATE} AS available_date,
                           ROW_NUMBER() OVER (
                               PARTITION BY symbol
                               ORDER BY {_PIT_AVAILABLE_DATE} DESC, as_of_date DESC
                           ) AS snapshot_rank
                    FROM fundamentals_pit
                    WHERE {_PIT_VALID_CAPTURE} AND {_PIT_AVAILABLE_DATE} <= ?
                )
                SELECT * FROM ranked WHERE snapshot_rank = 1 ORDER BY symbol""",
            conn, params=(target_date,),
        )
    if universe.empty:
        return universe.drop(columns=["snapshot_rank", "available_date"]), None
    snapshot_date = universe["available_date"].max()
    return universe.drop(columns=["snapshot_rank", "available_date"]), snapshot_date


def prune_fundamentals_pit_retention(keep_days=PIT_RETENTION_DAYS):
    """
    Retention policy for PIT snapshots.
    Issue #1 Fix: Never prune fundamentals_pit to preserve historical replay.
    Returns 0 deleted rows.
    """
    from core.observability.logger import get_logger
    _log = get_logger("repository")
    _log.info("PIT retention is infinite. Bypassing fundamentals_pit prune to preserve historical replay.")
    return 0



# ── Phase 4.1: Score Drift Detection ─────────────────────────────────────────

SCORE_DRIFT_THRESHOLD = 15.0  # Alert if score changes by more than this
_FUNDAMENTAL_FIELDS = [
    "sales_cagr_5y", "avg_roe_5y", "pe_ratio", "debt_equity", "cfo_pat_ratio",
    "ret_1m", "ret_3m", "ret_6m", "vol_breakout", "dist_from_52w_high"
]


def _detect_score_drift(df_new: "pd.DataFrame", conn):
    """Compare new scores against existing DB and log drift alerts.

    Triggered before save_multibaggers writes. Any stock whose score
    changes by >SCORE_DRIFT_THRESHOLD without a corresponding fundamental
    change is flagged as a potential regression or data corruption.
    """
    if "symbol" not in df_new.columns or "score" not in df_new.columns:
        return

    if not _table_exists(conn, "multibaggers"):
        return

    existing = pd.read_sql(
        f"SELECT symbol, score, {', '.join(_FUNDAMENTAL_FIELDS)} FROM multibaggers",
        conn,
    )
    if existing.empty:
        return

    # Ensure score_drift_alerts table exists
    conn.execute("""
        CREATE TABLE IF NOT EXISTS score_drift_alerts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol TEXT NOT NULL,
            old_score REAL,
            new_score REAL,
            drift_points REAL,
            fundamental_changed INTEGER DEFAULT 0,
            alert_status TEXT DEFAULT 'OPEN',
            detected_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    merged = df_new.merge(
        existing, on="symbol", how="inner", suffixes=("_new", "_old")
    )
    if merged.empty:
        return

    drift_records = []
    for _, row in merged.iterrows():
        old_score = row.get("score_old")
        new_score = row.get("score_new")
        if old_score is None or new_score is None:
            continue

        try:
            drift = abs(float(new_score) - float(old_score))
        except (TypeError, ValueError):
            continue

        if not math.isfinite(drift) or drift <= SCORE_DRIFT_THRESHOLD:
            continue

        # Check if any fundamental field changed significantly
        fundamental_changed = 0
        for f in _FUNDAMENTAL_FIELDS:
            old_val = row.get(f"{f}_old")
            new_val = row.get(f"{f}_new") if f"{f}_new" in row.index else row.get(f)
            if old_val is not None and new_val is not None:
                try:
                    if abs(float(new_val) - float(old_val)) > 0.01:
                        fundamental_changed = 1
                        break
                except (TypeError, ValueError):
                    continue

        drift_records.append((
            row["symbol"],
            float(old_score),
            float(new_score),
            round(drift, 2),
            fundamental_changed,
        ))

    if drift_records:
        conn.executemany(
            """INSERT INTO score_drift_alerts
               (symbol, old_score, new_score, drift_points, fundamental_changed)
               VALUES (?, ?, ?, ?, ?)""",
            drift_records,
        )
        unexplained = sum(1 for r in drift_records if r[4] == 0)
        _log.info(f"Score drift: {len(drift_records)} alerts "
            f"({unexplained} unexplained by fundamentals)")


# ── Database Initialization ──────────────────────────────────────────────────


def init_db():
    """Initialize the database tables."""
    conn = get_connection()
    cursor = conn.cursor()

    # Multibagger Table
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS multibaggers (
            symbol TEXT PRIMARY KEY,
            price REAL,
            sector TEXT,
            score INTEGER,
            f_score INTEGER,
            f_score_max INTEGER,
            rating TEXT,
            buy_below REAL,
            stop_loss REAL,
            target_1 REAL,
            target_2 REAL,
            sales_growth REAL,
            roe REAL,
            peg_ratio REAL,
            debt_equity REAL,
            rsi REAL,
            smart_money REAL,
            market_cap_cr REAL,
            cfo_pat_ratio REAL,
            sales_cagr_5y REAL,
            avg_roe_5y REAL,
            pe_ratio REAL,
            down_from_52w REAL,
            rs_rating REAL,
            earnings_accel INTEGER,
            sector_leader INTEGER,
            graham_number REAL,
            value_gap REAL,
            technical_signal TEXT,
            analyst_rating TEXT,
            analyst_upside REAL,
            promoter_holding REAL,
            inst_holding REAL,
            atr REAL,
            stop_loss_atr REAL,
            max_qty_1l REAL,
            as_of_date DATE,
            last_audited TIMESTAMP,
            updated_at TIMESTAMP,
            conviction_score REAL,
            conviction_boost REAL,
            institutional_interest INTEGER,
            super_investors TEXT,
            backtest_cagr REAL,
            backtest_win_rate REAL,
            backtest_max_dd REAL,
            backtest_sharpe REAL,
            high_52w REAL,
            low_52w REAL,
            pledge_pct REAL,
            piotroski_score INTEGER,
            data_quality REAL,
            data_quality_flags TEXT,
            net_margin_pct REAL,
            asset_turnover REAL,
            financial_leverage REAL,
            roa_pct REAL,
            CHECK(pe_ratio >= -100 AND pe_ratio <= 1000),
            CHECK(roe >= -500 AND roe <= 500),
            CHECK(score >= 0 AND score <= 100)
        )
    """)

    # Score History
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS score_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol TEXT,
            timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            total_score REAL,
            close_price REAL,
            pe_ratio REAL,
            FOREIGN KEY (symbol) REFERENCES multibaggers (symbol)
        )
    """)

    # Factor Penalties
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS factor_penalties (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol TEXT,
            timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            penalty_name TEXT,
            penalty_value REAL,
            FOREIGN KEY (symbol) REFERENCES multibaggers (symbol)
        )
    """)

    # Valuation Metrics
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS valuation_metrics (
            symbol TEXT PRIMARY KEY,
            dcf_value REAL,
            graham_value REAL,
            epv_value REAL,
            intrinsic_value REAL,
            margin_of_safety REAL,
            verdict TEXT,
            confidence_score INTEGER,
            as_of_date DATE,
            calculated_at TIMESTAMP,
            FOREIGN KEY (symbol) REFERENCES multibaggers (symbol)
        )
    """)

    # Microcap Table
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS microcaps (
            symbol TEXT PRIMARY KEY,
            price REAL,
            score INTEGER,
            market_cap REAL,
            sales_growth REAL,
            promoter_holding REAL,
            buy_zone TEXT,
            stop_loss REAL,
            target_1 REAL,
            target_2 REAL,
            updated_at TIMESTAMP
        )
    """)

    # Executions
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS executions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol TEXT,
            side TEXT,
            expected_price REAL,
            fill_price REAL,
            slippage_bps REAL,
            liquidity_tier TEXT,
            regime TEXT,
            vix REAL,
            timestamp TIMESTAMP,
            source TEXT
        )
    """)

    # Slippage Metrics
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS slippage_metrics (
            tier TEXT,
            time_window TEXT,
            regime TEXT,
            p50_bps REAL,
            p75_bps REAL,
            p95_bps REAL,
            count INTEGER,
            updated_at TIMESTAMP,
            PRIMARY KEY (tier, time_window, regime)
        )
    """)

    # PIT table
    _ensure_fundamentals_pit_table(conn)

    # DQ Sector Limits table
    _ensure_dq_sector_limits_table(conn)

    # Phase 4.1: Score Drift Detection
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS score_drift_alerts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol TEXT NOT NULL,
            old_score REAL,
            new_score REAL,
            drift_points REAL,
            fundamental_changed INTEGER DEFAULT 0,
            alert_status TEXT DEFAULT 'OPEN',
            detected_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_score_drift_symbol
        ON score_drift_alerts (symbol, detected_at)
    """)

    # Thesis Break Detection
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS buy_thesis (
            symbol TEXT PRIMARY KEY,
            buy_date TEXT,
            primary_driver TEXT,
            revenue_growth_min REAL,
            operating_margin_min REAL,
            score_at_buy REAL,
            checklist_passes_at_buy INTEGER,
            regime_at_buy TEXT,
            raw_thesis_json TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # API Keys
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS api_keys (
            key_hash TEXT PRIMARY KEY,
            consumer_name TEXT NOT NULL,
            is_active INTEGER NOT NULL DEFAULT 1,
            rate_limit_rpm INTEGER NOT NULL DEFAULT 60,
            total_usage INTEGER NOT NULL DEFAULT 0,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)

    conn.commit()
    conn.close()
    _run_sqlite_write_with_retry(_ensure_runtime_schema, "runtime schema")
    _backfill_fundamentals_pit_from_multibaggers()
    sync_pending_pit()
    prune_fundamentals_pit_retention()
    _log.info("Database initialized via db/repository.py.")


# ── Bulk Save Functions ──────────────────────────────────────────────────────


def save_multibaggers(df, *, replace_existing: bool = False):
    """Save Multibagger Screener results to DB."""
    if df.empty:
        return
    conn_exists = get_connection()
    try:
        has_multibaggers = _table_exists(conn_exists, "multibaggers")
    finally:
        conn_exists.close()
    if not has_multibaggers:
        init_db()
    _run_sqlite_write_with_retry(_ensure_runtime_schema, "runtime schema")

    df = df.copy().reset_index(drop=True)
    observed_at = datetime.now(ZoneInfo("Asia/Kolkata")).replace(tzinfo=None)
    capture_day = observed_at.date().isoformat()
    df["updated_at"] = observed_at
    # Missing provider dates retain NULL provenance. A supplied malformed
    # date must never silently become today's date.
    source_dates = df.get("As_Of_Date", pd.Series(None, index=df.index, dtype=object))
    source_dates = source_dates.map(
        lambda value: strict_normalize_date(value) if pd.notna(value) else None
    )
    df["As_Of_Date"] = source_dates.fillna(capture_day)

    # Select cols matching schema
    cols = [
        "Symbol",
        "Price",
        "Sector",
        "Score",
        "F_Score",
        "F_Score_Max",
        "Rating",
        "Buy_Below",
        "Stop_Loss",
        "Target_1",
        "Target_2",
        "Sales_Growth_TTM%",
        "ROE%",
        "PEG_Ratio",
        "Debt_Equity",
        "RSI",
        "Smart_Money%",
        "Market_Cap_Cr",
        "CFO_PAT_Ratio",
        "Sales_Growth_5Y%",
        "Avg_ROE_5Y%",
        "PE_Ratio",
        "Down_From_52W_High%",
        "RS_Rating",
        "Earnings_Accel",
        "Sector_Leader",
        "Graham_Number",
        "Value_Gap%",
        "Technical_Signal",
        "Analyst_Rating",
        "Analyst_Upside%",
        "Promoter_Holding%",
        "Inst_Holding%",
        "ATR",
        "Stop_Loss_ATR",
        "Max_Qty_1L",
        "As_Of_Date",
        "updated_at",
        "Conviction_Score",
        "Conviction_Boost",
        "Institutional_Interest",
        "Super_Investors",
        "Data_Quality",
        "Data_Confidence",
        "F_Score_Method",
        "Backtest_CAGR",
        "Backtest_Win_Rate",
        "Backtest_Max_DD",
        "Backtest_Sharpe",
        "ML_Predicted_Return",
        "SHAP_Breakdown",
        "High_52W",
        "Low_52W",
        "Pledge_Pct",
        "Pledge_Report_Date",
        "Pledge_Published_Date",
        "Pledge_Source",
        "Piotroski_Score",
        "SHAP_Top_Drivers",
        "OCF_Yield%",
        "Earnings_Velocity_QoQ%",
        "Earnings_Velocity_YoY%",
        "Quarter_End",
        "Quarterly_As_Of_Date",
        "Quarterly_Source",
        "Quarterly_Date_Estimated",
        "Qtr_Sales_YoY%",
        "Qtr_Sales_YoY_Prev%",
        "Qtr_PAT_YoY_Prev%",
        "Qtr_PAT_Cr",
        "Qtr_PAT_Year_Ago_Cr",
        "Qtr_NPM%",
        "Qtr_NPM_Year_Ago%",
        "Qtr_OPM%",
        "Qtr_OPM_Year_Ago%",
        "Margin_Expansion_Slope",
        "ROCE%",
        "Median_PAT_Growth_5Y%",
        "ml_rank_score",
        "Ret_1M",
        "Ret_3M",
        "Ret_6M",
        "Avg_Volume_10D",
        "Last_Price_Date",
        "Price_History_Source",
        "History_Bars_1Y",
        "SMA_20",
        "SMA_50",
        "SMA_200",
        "SMA_50_Change_20D%",
        "Prior_High_20D",
        "Prior_Low_5D",
        "Volume_Ratio_20D",
        "Previous_Close",
        "Vol_Breakout",
        "Dist_From_52W_High",
        "Revenue_CAGR_3Y",
        "Revenue_CAGR_5Y",
        "PAT_CAGR_3Y",
        "PAT_CAGR_5Y",
        "EPS_CAGR_3Y",
        "EPS_CAGR_5Y",
        "CAGR_Consistency",
        "Dividend_Yield",
        "Dividend_Payout",
        "Cap_Category",
        "Data_Quality_Flags",
        "Data_Source",
        "Data_Freshness",
        "Net_Margin%",
        "Asset_Turnover",
        "Financial_Leverage",
        "ROA%",
    ]

    available_cols = [c for c in cols if c in df.columns]
    _log.info(f"DEBUG DB: Saving {len(df)} stocks. Available cols: {available_cols}")
    df_db = df[available_cols].copy()

    # Mapping to DB names
    from modules.field_names import FIELD_MAPPING
    mapping = FIELD_MAPPING

    df_db.rename(columns=mapping, inplace=True)
    if "down_from_52w" in df_db.columns:  # legacy duplicate column read by older consumers
        df_db["down_from_52w_high"] = df_db["down_from_52w"]

    # Outlier protection before writing either the current or historical row.
    from modules.dq_gates import validate_dataframe as _validate_df

    df_db = _validate_df(df_db)
    df_db = df_db.drop_duplicates(subset=["symbol"], keep="first")
    batch_id = uuid4().hex
    snapshot = df_db.assign(
        source_as_of_date=source_dates.loc[df_db.index],
        report_date=df.get("Quarter_End", df.get("report_date")),
    )
    records, metrics = _prepare_snapshot(snapshot, batch_id, observed_at=observed_at)
    # Current rows expose provider availability. The historical snapshot
    # separately retains the observation day even when the source is unknown.
    df_db["as_of_date"] = source_dates.loc[df_db.index]

    # Collect penalties once, for the same rows we are actually persisting.
    penalty_records = []
    if "factor_penalties" in df.columns:
        import ast

        for index in df_db.index:
            penalties = df.loc[index, "factor_penalties"]
            if isinstance(penalties, str):
                try:
                    penalties = ast.literal_eval(penalties)
                except (ValueError, SyntaxError):
                    penalties = []
            if isinstance(penalties, list):
                penalty_records.extend(
                    (df_db.loc[index, "symbol"], p.get("name"), p.get("value"))
                    for p in penalties
                )

    def _write_all():
        with closing(get_connection()) as conn_write, conn_write:
            conn_write.execute("BEGIN IMMEDIATE")

            # Preserve audit marks and compare scores against the state locked
            # for this replacement, including when another scan saves at once.
            existing_audit = pd.read_sql("SELECT symbol, last_audited FROM multibaggers", conn_write)
            current = df_db.merge(existing_audit, on="symbol", how="left")
            _detect_score_drift(current, conn_write)

            symbols_to_update = current["symbol"].tolist()
            if replace_existing:
                conn_write.execute("DELETE FROM multibaggers")
            else:
                conn_write.executemany(
                    "DELETE FROM multibaggers WHERE symbol = ?",
                    [(symbol,) for symbol in symbols_to_update],
                )

            # pandas.to_sql commits internally when given a sqlite3 connection.
            # Execute inserts directly so every write rolls back together.
            columns = ", ".join(f'"{name}"' for name in current.columns)
            placeholders = ", ".join("?" for _ in current.columns)
            conn_write.executemany(
                f"INSERT INTO multibaggers ({columns}) VALUES ({placeholders})",
                [tuple(_sql_value(value) for value in row) for row in current.itertuples(index=False, name=None)],
            )

            if "score" in current.columns:
                history = [
                    (row["symbol"], _sql_value(row.get("score")),
                     _sql_value(row.get("price")), _sql_value(row.get("pe_ratio")))
                    for row in current.to_dict(orient="records")
                ]
                conn_write.executemany(
                    """INSERT INTO score_history (symbol, total_score, close_price, pe_ratio)
                       VALUES (?, ?, ?, ?)""",
                    history,
                )

            if penalty_records:
                conn_write.executemany(
                    """INSERT INTO factor_penalties (symbol, penalty_name, penalty_value)
                       VALUES (?, ?, ?)""",
                    penalty_records,
                )

            _persist_snapshot(conn_write, records, metrics, batch_id)
            # Freeze the peer set at decision time, including partial scans and removals.
            peers = dict(conn_write.execute("SELECT symbol, sector FROM multibaggers"))
            conn_write.execute(
                "INSERT OR REPLACE INTO shortlist_universe (capture_day, sectors_json) VALUES (?, ?)",
                (capture_day, json.dumps(peers, sort_keys=True)),
            )

    _run_sqlite_write_with_retry(_write_all, "save_multibaggers")
    sync_pending_pit()
    _log.info("Saved Multibaggers to DB (Schema Preserved).")


def save_microcaps(df):
    """Save Microcap Screener results to DB."""
    if df.empty:
        return

    conn = get_connection()
    df["updated_at"] = datetime.now()

    cols = [
        "Symbol",
        "Price",
        "Score",
        "MarketCap_Cr",
        "Sales_Growth%",
        "Promoter_Hol%",
        "Buy_Zone",
        "Stop_Loss",
        "Target_1",
        "Target_2",
        "updated_at",
    ]

    df_db = df[cols].copy()
    df_db.columns = [
        "symbol",
        "price",
        "score",
        "market_cap",
        "sales_growth",
        "promoter_holding",
        "buy_zone",
        "stop_loss",
        "target_1",
        "target_2",
        "updated_at",
    ]

    df_db.to_sql("microcaps", conn, if_exists="replace", index=False)
    conn.close()
    _log.info("Saved Microcaps to DB.")


if __name__ == "__main__":
    init_db()
