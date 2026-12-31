"""
Target Engineering
===================
Compute forward returns and binary multibagger classification targets
for the ML training pipeline.

Replaces the yfinance-based forward price fetcher with DB-only lookups.
Prices come from the full-universe price_history table (pit_store.db).
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from core.observability.logger import get_logger

_log = get_logger("modules.target_engineering")

# Multibagger thresholds per forward horizon (months). 3M ~ the 6M pace compounded.
MULTIBAGGER_THRESHOLDS = {3: 0.15, 6: 0.30, 12: 0.50}
MULTIBAGGER_6M_THRESHOLD = MULTIBAGGER_THRESHOLDS[6]
MULTIBAGGER_12M_THRESHOLD = MULTIBAGGER_THRESHOLDS[12]

ENTRY_TOLERANCE_DAYS = 7
EXIT_TOLERANCE_DAYS = 10


def _clean_symbol(symbol) -> str:
    from modules.symbol_utils import canonical_symbol

    return canonical_symbol(symbol) if isinstance(symbol, str) and symbol.strip() else ""


def _price_observations(df, when, prices, tolerance_days):
    """Return the first valid adjusted close and its actual session on/after each date."""
    out = pd.DataFrame({"close": np.nan, "date": pd.NaT}, index=range(len(df)))
    if df.empty or prices.empty:
        return out
    quotes = prices[["symbol", "date", "close"]].copy()
    quotes["key"] = quotes["symbol"].map(_clean_symbol)
    quotes["date"] = pd.to_datetime(quotes["date"], errors="coerce").dt.normalize().astype("datetime64[ns]")
    quotes["close"] = pd.to_numeric(quotes["close"], errors="coerce")
    quotes = quotes[quotes["key"].ne("") & np.isfinite(quotes["close"]) & quotes["close"].gt(0)]
    quotes = quotes.dropna(subset=["date"]).drop_duplicates(["key", "date", "close"])
    # Conflicting prices for the same exchange and date are ambiguous.
    quotes = quotes.drop_duplicates(["key", "date"], keep=False)
    left = pd.DataFrame({"key": df["symbol"].map(_clean_symbol).to_numpy(),
                         "when": pd.to_datetime(when, errors="coerce").to_numpy(dtype="datetime64[ns]"),
                         "row": range(len(df))})
    left = left[left["key"].ne("")].dropna(subset=["when"]).sort_values("when")
    if left.empty or quotes.empty:
        return out
    merged = pd.merge_asof(left, quotes[["key", "date", "close"]].sort_values("date"),
                           left_on="when", right_on="date", by="key", direction="forward",
                           tolerance=pd.Timedelta(days=tolerance_days))
    out.loc[merged["row"], "close"] = merged["close"].to_numpy(dtype=float)
    out.loc[merged["row"], "date"] = merged["date"].to_numpy(dtype="datetime64[ns]")
    return out


def _label_prices(df, months, prices):
    # Snapshot features are known only after observation; trade on the next session.
    next_day = pd.to_datetime(df["as_of_date"], errors="coerce").dt.normalize() + pd.Timedelta(days=1)
    entry = _price_observations(df, next_day, prices, ENTRY_TOLERANCE_DAYS)
    exit = _price_observations(df, entry["date"] + pd.DateOffset(months=months), prices, EXIT_TOLERANCE_DAYS)
    return entry, exit


def fetch_forward_prices_db(df: pd.DataFrame, months: int = 6) -> pd.Series:
    """Adjusted close after the actual entry plus the requested horizon."""
    from modules.data_layer.price_history import load_closes

    _, exit = _label_prices(df, months, load_closes())
    return pd.Series(exit["close"].to_numpy(), index=df.index, dtype=float)


def fetch_entry_prices_db(df: pd.DataFrame) -> pd.Series:
    """Adjusted close on the first trading session strictly after observation."""
    from modules.data_layer.price_history import load_closes

    entry, _ = _label_prices(df, 1, load_closes())
    return pd.Series(entry["close"].to_numpy(), index=df.index, dtype=float)


def build_training_targets(df: pd.DataFrame, horizon_months: int = 3, *,
                           prices: pd.DataFrame | None = None) -> pd.DataFrame:
    """Attach actual entry/exit dates and adjusted forward returns to eligible snapshots."""
    from modules.data_layer.price_history import load_closes

    if horizon_months <= 0:
        raise ValueError("horizon_months must be positive")
    out = df.copy().reset_index(drop=True)
    if prices is None:
        prices = load_closes()
    entry, exit = _label_prices(out, horizon_months, prices)
    out["entry_price"], out["entry_date"] = entry["close"], entry["date"]
    out["forward_price"], out["label_end_date"] = exit["close"], exit["date"]
    out["forward_return"] = (out["forward_price"] - out["entry_price"]) / out["entry_price"]
    out = out.loc[np.isfinite(out["forward_return"])].copy()
    threshold = MULTIBAGGER_THRESHOLDS.get(horizon_months, MULTIBAGGER_THRESHOLDS[12])
    out["is_multibagger"] = (out["forward_return"] > threshold).astype(int)
    def date_bound(values, method):
        value = getattr(pd.to_datetime(values, errors="coerce"), method)()
        return value.strftime("%Y-%m-%d") if pd.notna(value) else None

    cutoff = pd.to_datetime(prices["date"], errors="coerce").max()
    captures = pd.to_datetime(df["as_of_date"], errors="coerce").reset_index(drop=True)
    entry_deadline = captures + pd.Timedelta(days=1 + ENTRY_TOLERANCE_DAYS)
    due = entry["date"] + pd.DateOffset(months=horizon_months)
    out.attrs["coverage"] = {
        "first_snapshot": date_bound(df["as_of_date"], "min"),
        "last_snapshot": date_bound(df["as_of_date"], "max"),
        "first_price_session": date_bound(prices["date"], "min"),
        "last_price_session": date_bound(prices["date"], "max"),
        "missing_entry": int(entry["close"].isna().sum()),
        "missing_exit_after_entry": int((entry["close"].notna() & exit["close"].isna()).sum()),
        "entry_window_open": int((entry["close"].isna() & entry_deadline.gt(cutoff)).sum()),
        "entry_window_elapsed": int((entry["close"].isna() & entry_deadline.le(cutoff)).sum()),
        "earliest_exit_due": date_bound(due, "min"),
        "pending_horizon": int((due.gt(cutoff) & exit["close"].isna()).sum()),
    }
    _log.info("Training targets built", rows=len(out), eligible=len(df), horizon=f"{horizon_months}M")
    return out


def _screen_snapshots(pit: pd.DataFrame) -> tuple[pd.DataFrame, dict[str, int]]:
    """Apply evidence checks at capture time, before computing peer features."""
    from config import MAX_FUNDAMENTAL_AGE_DAYS

    exclusions = {}
    available = pd.to_datetime(pit["as_of_date"])
    source = pd.to_datetime(pit.get("source_as_of_date", pd.Series(pd.NaT, index=pit.index)), errors="coerce")
    checks = {
        "missing_or_future_source": source.isna() | source.gt(available),
        "expired_source": (available - source).dt.days.gt(MAX_FUNDAMENTAL_AGE_DAYS),
    }
    if "report_date" in pit:
        report = pd.to_datetime(pit["report_date"], errors="coerce")
        checks["invalid_report"] = pit["report_date"].notna() & (
            report.isna() | report.gt(source) | (available - report).dt.days.gt(135)
        )
    if "price_history_source" in pit:
        checks["sparse_history"] = pit["price_history_source"].eq("nse_bhavcopy_sparse")
    if "last_price_date" in pit:
        quote = pd.to_datetime(pit["last_price_date"], errors="coerce")
        checks["invalid_quote_date"] = pit["last_price_date"].notna() & ~(
            (available - quote).dt.days.between(0, 7)
        )
    price = pd.to_numeric(pit["price"], errors="coerce")
    checks["invalid_price"] = ~np.isfinite(price) | price.le(0)
    keep = pd.Series(True, index=pit.index)
    for reason, rejected in checks.items():
        exclusions[reason] = int((keep & rejected).sum())
        keep &= ~rejected
    return pit.loc[keep].copy(), exclusions


def load_pit_with_features(db_name: str = "stocks.db", *, reconciled: bool = False) -> pd.DataFrame:
    """Read validated captures or independently corroborated legacy observations.

    The Phase 1 review database can be selected explicitly. Live legacy rows are
    accepted only with the same capture, price and score evidence used by reconciliation.
    """
    import sqlite3
    from contextlib import closing
    from pathlib import Path

    from backtest.pit_history import prepare_pit_history
    from modules.data_layer.db_utils import resolve_db_path
    from modules.feature_factory import compute_features_batch

    path = Path(resolve_db_path(db_name))
    table = "fundamentals_pit_reconciled" if reconciled else "fundamentals_pit"
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as conn:
        pit = pd.read_sql(f"SELECT * FROM {table}", conn)
        raw_count = conn.execute("SELECT COUNT(*) FROM fundamentals_pit").fetchone()[0] if reconciled else len(pit)
        if not reconciled:
            batch = pit.get("batch_id", pd.Series(None, index=pit.index, dtype=object))
            validated = pit[batch.notna()].copy()
            matches = pd.read_sql("""
                SELECT p.*, m.as_of_date AS verified_source_date
                FROM fundamentals_pit p JOIN multibaggers m
                  ON p.symbol = m.symbol AND DATETIME(p.source_updated_at) = DATETIME(m.updated_at)
                 AND p.price = m.price AND p.score = m.score
                WHERE DATE(m.as_of_date) = m.as_of_date
                  AND DATE(m.as_of_date, '+0 days') = m.as_of_date
                  AND DATE(m.as_of_date) <= DATE(p.source_updated_at)
            """, conn)
            if "batch_id" in matches:
                matches = matches[matches["batch_id"].isna()]
            matches["as_of_date"] = pd.to_datetime(matches["source_updated_at"], errors="coerce").dt.normalize()
            matches["source_as_of_date"] = matches.pop("verified_source_date")
            pit = pd.concat([validated, matches], ignore_index=True)

    verified_count = len(pit)
    pit = prepare_pit_history(pit)
    if not pit.empty:
        pit["symbol"] = pit["symbol"].map(_clean_symbol)
        pit = pit[pit["symbol"].ne("")].drop_duplicates(["symbol", "as_of_date"], keep=False)
    unique_count = len(pit)
    pit, excluded = _screen_snapshots(pit)
    pit = pit.sort_values(["as_of_date", "symbol"], kind="stable").reset_index(drop=True)
    pit["as_of_date"] = pd.to_datetime(pit["as_of_date"], errors="coerce")
    pit = pit.rename(columns={"price": "pit_price"})
    if "snapshot_date" not in pit:
        pit["snapshot_date"] = pd.Series(dtype="datetime64[ns]")
    features = compute_features_batch(pit)
    evidence = ["symbol", "as_of_date", "snapshot_date", "pit_price", "source_as_of_date",
                "report_date", "batch_id", "last_price_date", "price_history_source"]
    result = pd.concat([pit.reindex(columns=evidence), features], axis=1)
    result.attrs["snapshot_exclusions"] = {
        "unverified": raw_count - verified_count,
        "invalid_capture_or_duplicate": verified_count - unique_count,
        **excluded,
    }
    result.attrs["source_rows"] = raw_count
    result.attrs["eligible_rows"] = len(result)
    return result
