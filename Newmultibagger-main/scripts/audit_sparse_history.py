"""Reconcile stored sparse quotes against the local NSE archive, without downloads.

Run from the application root with python -m scripts.audit_sparse_history.
"""

import csv
import math
import sqlite3
import sys
from contextlib import closing
from datetime import timedelta

import pandas as pd

from modules.adapters import bhavcopy_history as bh
from modules.data_layer import data_freshness as freshness
from modules.symbol_utils import NSE_RENAMES, active_scan_symbols


def audit_record(record, sessions, bars, reference):
    """Reproduce the scan window up to its quote and also report current gaps."""
    symbol = record["symbol"]
    last = pd.to_datetime(record.get("last_price_date"), errors="coerce")
    capture = pd.to_datetime(record.get("updated_at"), errors="coerce")
    scan_day = reference if pd.isna(capture) else capture.date()
    start = pd.Timestamp(scan_day - timedelta(days=bh.PERIOD_DAYS["1y"]))
    listing = bh._listing_dates().get(symbol.removesuffix(".NS"))
    if listing is not None and listing <= pd.Timestamp(reference):
        start = max(start, listing)
    expected = sessions[sessions >= start]
    observed = bars.loc[start:]
    snapshot = observed.loc[observed.index <= last]
    issues = []
    if snapshot.empty or snapshot.index[-1] != last:
        issues.append("quote date unavailable")
    elif not math.isclose(snapshot.iloc[-1]["Close"], float(record.get("price") or 0), abs_tol=0.005):
        issues.append("close mismatch")
    if len(snapshot) != record.get("history_bars_1y"):
        issues.append("bar count mismatch")
    if not bh.valid_traded_bars(observed).all():
        issues.append("invalid OHLC or volume")
    fields = freshness.stock_signal_fields(record, reference_date=reference)
    if fields["buy_eligible"] or fields["signal_action"] == "BUY":
        issues.append("sparse history passed signal gate")
    return {
        "symbol": symbol,
        "session_end": sessions[-1].date(),
        "stored_quote": record.get("last_price_date"),
        "stored_price": record.get("price"),
        "exchange_close_at_quote": snapshot.iloc[-1]["Close"] if len(snapshot) else None,
        "latest_trade": observed.index[-1].date() if len(observed) else None,
        "stored_bars": record.get("history_bars_1y"),
        "archive_bars": len(snapshot),
        "expected_sessions": len(expected),
        "missing_sessions": len(expected.difference(observed.index)),
        "missing_last_10": len(expected[-10:].difference(observed.index)),
        "signal_action": fields["signal_action"],
        "buy_eligible": fields["buy_eligible"],
        "issues": " | ".join(issues),
    }


def main():
    reference = freshness._market_today()
    active = set(active_scan_symbols())
    with closing(freshness._get_stocks_connection()) as conn:
        conn.row_factory = sqlite3.Row
        records = [dict(row) for row in conn.execute(
            "SELECT * FROM multibaggers WHERE price_history_source='nse_bhavcopy_sparse' ORDER BY symbol"
        ) if row["symbol"] in active]
    if not records:
        return 0
    panel = bh._load_panel()
    if panel.empty:
        raise RuntimeError("NSE archive unavailable")
    panel = panel.loc[panel["Date"] <= pd.Timestamp(reference)]
    sessions = pd.DatetimeIndex(panel["Date"].unique()).sort_values()
    targets = {row["symbol"].removesuffix(".NS") for row in records}
    targets.update(old for old, (new, _) in NSE_RENAMES.items() if new in targets)
    subset = panel[panel["symbol"].isin(targets)]
    failed = 0
    writer = None
    for record in records:
        tape = bh.symbol_tape(subset, record["symbol"].removesuffix(".NS"), reference)
        result = audit_record(record, sessions, tape, reference)
        if writer is None:
            writer = csv.DictWriter(sys.stdout, fieldnames=result, lineterminator="\n")
            writer.writeheader()
        writer.writerow(result)
        failed += bool(result["issues"])
    return int(failed > 0)


if __name__ == "__main__":
    sys.exit(main())
