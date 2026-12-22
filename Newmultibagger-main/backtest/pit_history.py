"""Normalize snapshot availability before any historical selection."""

from __future__ import annotations

import pandas as pd

from db.date_utils import strict_normalize_date


def _date(value):
    try:
        return pd.Timestamp(strict_normalize_date(value))
    except (ValueError, TypeError, OverflowError):
        return pd.NaT


def prepare_pit_history(frame: pd.DataFrame) -> pd.DataFrame:
    """Apply the repository's capture boundary to old and new snapshots.

    Legacy rows with a capture before their purported availability are
    ambiguous. New batches carry independent source dates and validation.
    Historical imports without a capture timestamp retain their explicit date.
    """
    history = frame.copy()
    if history.empty:
        return history
    history["snapshot_date"] = history["as_of_date"].map(_date)
    valid = history["snapshot_date"].notna()
    history["as_of_date"] = history["snapshot_date"]
    if "source_updated_at" in history:
        captured = history["source_updated_at"].map(_date)
        has_capture = history["source_updated_at"].notna()
        validated = history.get("batch_id", pd.Series(None, index=history.index, dtype=object)).notna()
        valid &= ~has_capture | (captured.notna() & (validated | (captured >= history["snapshot_date"])))
        history["as_of_date"] = history[["snapshot_date"]].assign(capture=captured).max(axis=1)
    return history.loc[valid].sort_values(["as_of_date", "snapshot_date"], kind="stable")
