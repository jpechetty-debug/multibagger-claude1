"""
Daily adjusted closes for every symbol that has PIT feature snapshots.

ML training labels each snapshot with its forward return. Those prices must come
from a full price history, not from later snapshots: later snapshots only hold
stocks that are still picks, so labelling from them would only ever see survivors.

Stored in pit_store.db table ``price_history``. Updated incrementally:
    python -m modules.data_layer.price_history
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from contextlib import closing
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

from core.observability.logger import get_logger
from modules.data_layer.db_utils import get_db_connection, resolve_db_path

_log = get_logger("modules.data_layer.price_history")

CHUNK = 100
BENCHMARK_SYMBOL = "^NSEI"
_DDL = "CREATE TABLE IF NOT EXISTS price_history (symbol TEXT, date TEXT, close REAL, PRIMARY KEY (symbol, date))"


def _ensure(conn: sqlite3.Connection) -> None:
    conn.execute(_DDL)


def store_closes(closes: pd.DataFrame) -> int:
    """Upsert a wide frame of closes (index = dates, columns = symbols). Returns rows written."""
    if closes.empty:
        return 0
    long = closes.stack().dropna().reset_index()
    long.columns = ["date", "symbol", "close"]
    long["close"] = pd.to_numeric(long["close"], errors="coerce")
    long = long[np.isfinite(long["close"]) & (long["close"] > 0)]
    if long.empty:
        return 0
    long["date"] = pd.to_datetime(long["date"]).dt.strftime("%Y-%m-%d")
    with closing(get_db_connection("pit_store.db")) as conn, conn:
        _ensure(conn)
        conn.executemany(
            "INSERT OR REPLACE INTO price_history (symbol, date, close) VALUES (?, ?, ?)",
            long[["symbol", "date", "close"]].itertuples(index=False, name=None),
        )
        conn.commit()
    return len(long)


def load_closes(db_name: str = "pit_store.db") -> pd.DataFrame:
    """Read adjusted closes, including a benchmark when stored, without writes."""
    path = Path(resolve_db_path(db_name))
    if not path.is_file():
        return pd.DataFrame(columns=["symbol", "date", "close"])
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='price_history'").fetchone():
            return pd.DataFrame(columns=["symbol", "date", "close"])
        df = pd.read_sql("SELECT symbol, date, close FROM price_history", conn)
    df["date"] = pd.to_datetime(df["date"], errors="coerce")
    return df


def _universe() -> tuple[list[str], date | None]:
    with closing(get_db_connection("stocks.db")) as conn:
        rows = conn.execute("SELECT DISTINCT symbol FROM fundamentals_pit").fetchall()
        first = conn.execute("SELECT MIN(as_of_date) FROM fundamentals_pit").fetchone()[0]
    return sorted(r[0] for r in rows if r[0]), (date.fromisoformat(first[:10]) if first else None)


def _download_closes(symbols: list[str], start: date) -> pd.DataFrame:
    import yfinance as yf

    data = yf.download(symbols, start=start.isoformat(), auto_adjust=True, progress=False, threads=True)
    if data is None or data.empty:
        return pd.DataFrame()
    closes = data["Close"]
    if isinstance(closes, pd.Series):
        if len(symbols) != 1:
            return pd.DataFrame()
        closes = closes.to_frame(symbols[0])
    closes.index = pd.to_datetime(closes.index)
    if closes.index.tz is not None:
        closes.index = closes.index.tz_localize(None)
    return closes


def update_price_history(symbols: list[str] | None = None, start: date | None = None) -> int:
    """Refresh adjusted closes per ticker, including Nifty 50 by default.

    An explicit start date backfills the requested interval. Otherwise each
    ticker resumes from its own last available date, including newly added
    symbols and the benchmark that have no stored price history yet.
    """
    universe, first_pit = ([], None) if symbols is not None and start is not None else _universe()
    symbols = list(dict.fromkeys(symbols if symbols is not None else [*universe, BENCHMARK_SYMBOL]))
    stored = {}
    if symbols:
        with closing(get_db_connection("pit_store.db")) as conn:
            _ensure(conn)
            stored = {
                symbol: (first, last, close)
                for symbol, first, last, close in conn.execute("""
                    WITH bounds AS (
                        SELECT symbol, MIN(date) AS first_date, MAX(date) AS last_date
                        FROM price_history GROUP BY symbol
                    )
                    SELECT b.symbol, b.first_date, b.last_date, p.close
                    FROM bounds b JOIN price_history p
                    ON p.symbol = b.symbol AND p.date = b.last_date
                """)
            }

    batches = defaultdict(list)
    for symbol in symbols:
        last = stored.get(symbol, (None, None, None))[1]
        # Re-fetch the last day too, since the previous download may have
        # been made before market close.
        start_day = start or (date.fromisoformat(last) if last else first_pit)
        if start_day is not None and start_day <= date.today():
            batches[start_day].append(symbol)
    written = 0
    for start_day, group in sorted(batches.items()):
        for i in range(0, len(group), CHUNK):
            batch = group[i : i + CHUNK]
            try:
                closes = _download_closes(batch, start_day)
                if closes.empty:
                    continue

                # Adjusted historical closes can be revised after a split or
                # dividend. Compare the overlap before appending, and rebuild
                # that ticker's entire stored range if its adjustment changed.
                for symbol in batch:
                    if symbol not in stored or symbol not in closes:
                        continue
                    first, last, prior_close = stored[symbol]
                    if not closes[symbol].notna().any():
                        continue
                    overlap = pd.to_numeric(closes[symbol], errors="coerce").get(pd.Timestamp(last))
                    if pd.notna(overlap) and pd.notna(prior_close) and np.isclose(overlap, prior_close, rtol=1e-4, atol=1e-8):
                        continue
                    closes = closes.drop(columns=[symbol])
                    try:
                        rebuild = _download_closes([symbol], min(start_day, date.fromisoformat(first)))
                        series = pd.to_numeric(rebuild[symbol], errors="coerce") if symbol in rebuild else pd.Series(dtype=float)
                        available = series[np.isfinite(series) & (series > 0)]
                        if available.empty:
                            continue
                        with closing(get_db_connection("pit_store.db")) as conn:
                            old_dates = {row[0] for row in conn.execute(
                                "SELECT date FROM price_history WHERE symbol = ?", (symbol,)
                            )}
                        if not old_dates.issubset(set(available.index.strftime("%Y-%m-%d"))):
                            _log.warning("Adjusted price rebuild incomplete; preserving existing series", symbol=symbol)
                            continue
                        written += store_closes(available.to_frame(symbol))
                    except Exception as exc:
                        _log.warning("Adjusted price rebuild failed", symbol=symbol, error=str(exc))
                written += store_closes(closes)
            except Exception as exc:
                _log.warning("Price history batch failed", chunk=i, error=str(exc))
    _log.info("Price history updated", symbols=len(symbols), rows=written)
    return written


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Refresh stored adjusted daily closes")
    parser.add_argument("--symbols", nargs="+", help="Tickers to refresh; default is the PIT universe plus Nifty 50")
    parser.add_argument("--start", type=date.fromisoformat, help="Explicit historical backfill start (YYYY-MM-DD)")
    args = parser.parse_args()
    print(f"rows written: {update_price_history(symbols=args.symbols, start=args.start)}")
