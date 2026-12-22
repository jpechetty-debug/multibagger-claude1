"""Quarter-end, point-in-time evaluation of equal-weight scored portfolios."""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from backtest.pit_history import prepare_pit_history
from backtest.survivorship_adjusted_loader import SurvivorshipAdjustedLoader
from core.observability.logger import get_logger
from db.date_utils import strict_normalize_date
from modules.data_layer.price_history import BENCHMARK_SYMBOL, load_closes
from modules.symbol_utils import canonical_symbol, db_symbol
from modules.target_engineering import ENTRY_TOLERANCE_DAYS, EXIT_TOLERANCE_DAYS

_log = get_logger("backtest.portfolio_backtest")
PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_REPORT = PROJECT_ROOT / "runtime" / "models" / "portfolio_backtest.json"
HISTORY_TABLES = ("fundamentals_pit", "fundamentals_pit_reconciled")


@dataclass
class QuarterResult:
    quarter: str
    decision_date: str
    status: str = "SKIPPED"
    reason: str = ""
    n_eligible: int = 0
    n_selected: int = 0
    n_priced: int = 0
    n_benchmark_matched: int = 0
    n_picks: int = 0  # compatibility: previously the number of priced picks
    selected_symbols: list[str] = field(default_factory=list)
    selected_observations: dict[str, dict] = field(default_factory=dict)
    priced_returns: dict[str, float] = field(default_factory=dict)
    missing_entry_symbols: list[str] = field(default_factory=list)
    missing_exit_symbols: list[str] = field(default_factory=list)
    entry_date: str | None = None
    exit_date: str | None = None
    avg_return: float | None = None  # return of priced picks, even if incomplete
    median_return: float | None = None
    hit_rate: float | None = None
    multibagger_rate: float | None = None
    max_return: float | None = None
    min_return: float | None = None
    portfolio_return: float | None = None  # only when every selected pick is priced
    benchmark_return: float | None = None
    benchmark_status: str = "NOT_EVALUATED"
    excess_return: float | None = None

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class BacktestReport:
    status: str = "SKIPPED"
    reason: str = ""
    as_of_date: str = ""
    top_n: int = 20
    forward_months: int = 6
    multibagger_threshold: float = 0.30
    min_quarters: int = 4
    benchmark_symbol: str = BENCHMARK_SYMBOL
    history_source: str = ""
    price_source: str = ""
    history_rows: int = 0
    eligible_history_rows: int = 0
    validated_history_rows: int = 0
    reconciled_candidate_rows: int = 0
    legacy_history_rows: int = 0
    universe_policy: str = "NSE historical listing metadata where available. BSE listing dates are unverified."
    return_basis: str = "Gross equal-weight adjusted-close returns with transaction costs excluded; benchmark uses identical sessions"
    latest_price_date: str | None = None
    total_quarters: int = 0  # complete portfolios with measured returns
    benchmark_matched_quarters: int = 0
    benchmark_status: str = "NOT_EVALUATED"
    avg_hit_rate: float | None = None
    avg_multibagger_rate: float | None = None
    avg_return: float | None = None
    avg_excess_return: float | None = None
    quarters: list[QuarterResult] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


def _load_pit_data(path: Path, table: str) -> pd.DataFrame:
    if table not in HISTORY_TABLES:
        raise ValueError(f"Unsupported history table: {table}")
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as conn:
        return pd.read_sql(
            f"SELECT * FROM {table} ORDER BY as_of_date, symbol", conn
        )


def _ticker(value) -> str:
    if not isinstance(value, str) or not value.strip():
        return ""
    symbol = value.strip().upper()
    if symbol in {"NIFTY50", "NIFTY 50", "^NSEI"}:
        return BENCHMARK_SYMBOL
    if symbol.startswith("^"):
        return symbol
    return canonical_symbol(symbol)


def _price_matrix(closes: pd.DataFrame, cutoff: pd.Timestamp) -> pd.DataFrame:
    if closes.empty:
        return pd.DataFrame()
    prices = closes.copy()
    prices["date"] = pd.to_datetime(prices["date"], errors="coerce").dt.normalize()
    prices["symbol"] = prices["symbol"].map(_ticker)
    prices["close"] = pd.to_numeric(prices["close"], errors="coerce")
    prices = prices[
        prices["date"].notna() & (prices["date"] <= cutoff) & prices["symbol"].ne("")
        & np.isfinite(prices["close"]) & (prices["close"] > 0)
    ]
    # Aliases with conflicting closes are ambiguous and cannot supply a fill.
    grouped = prices.groupby(["date", "symbol"])["close"]
    values = grouped.first().where(grouped.nunique().eq(1))
    return values.unstack("symbol").dropna(how="all").sort_index()


def _first_session(sessions: pd.DatetimeIndex, target: pd.Timestamp, tolerance: int):
    index = sessions.searchsorted(target)
    if index >= len(sessions):
        return None
    session = sessions[index]
    return session if session <= target + pd.Timedelta(days=tolerance) else None


def _evaluate_quarter(
    quarter, observations, prices, cutoff, loader, *, top_n, months, threshold, benchmark,
) -> QuarterResult:
    decision = quarter.end_time.normalize()
    result = QuarterResult(str(quarter), decision.date().isoformat())
    if decision > cutoff:
        result.reason = "Quarter-end decision has not been reached"
        return result

    # Only the most recent eligible observation for each symbol in the
    # quarter may participate. Ties in score have a deterministic ticker order.
    latest = observations.sort_values(["as_of_date", "snapshot_date"], kind="stable")
    latest = latest.drop_duplicates("symbol", keep="last")
    latest = latest[np.isfinite(latest["score"])]
    nse_symbols = latest.loc[latest["symbol"].str.endswith(".NS"), "symbol"]
    if not nse_symbols.empty:
        eligible_nse = set(loader.get_universe(
            result.decision_date, candidates=[db_symbol(s) for s in nse_symbols],
        ))
        latest = latest[
            ~latest["symbol"].str.endswith(".NS") | latest["symbol"].map(db_symbol).isin(eligible_nse)
        ]
    result.n_eligible = len(latest)
    if result.n_eligible < top_n:
        result.reason = f"Only {result.n_eligible} eligible unique stocks, need {top_n}"
        return result
    chosen = latest.sort_values(["score", "symbol"], ascending=[False, True]).head(top_n)
    result.selected_symbols = chosen["symbol"].tolist()
    result.selected_observations = {
        row.symbol: {"available_date": row.as_of_date.date().isoformat(), "score": float(row.score)}
        for row in chosen.itertuples()
    }
    result.n_selected = len(result.selected_symbols)

    if prices.empty:
        result.reason = "No adjusted price history available"
        return result
    # A signal observed at any time during the decision day can only trade
    # from the following session. All stocks and the benchmark use the same
    # entry and exit sessions, with no look-ahead substitution for missing bars.
    entry = _first_session(prices.index, decision + pd.Timedelta(days=1), ENTRY_TOLERANCE_DAYS)
    if entry is None:
        result.reason = "No market session within entry tolerance"
        return result
    result.entry_date = entry.date().isoformat()
    target = entry + pd.DateOffset(months=months)
    if target > cutoff:
        result.reason = "Holding period has not elapsed"
        return result
    exit_date = _first_session(prices.index, target, EXIT_TOLERANCE_DAYS)
    if exit_date is None:
        result.reason = "No market session within exit tolerance"
        return result
    result.exit_date = exit_date.date().isoformat()

    entry_prices = prices.loc[entry].reindex(result.selected_symbols)
    exit_prices = prices.loc[exit_date].reindex(result.selected_symbols)
    result.missing_entry_symbols = entry_prices[entry_prices.isna()].index.tolist()
    result.missing_exit_symbols = exit_prices[exit_prices.isna()].index.tolist()
    returns = (exit_prices / entry_prices - 1).dropna()
    returns = returns[np.isfinite(returns)]
    result.priced_returns = {symbol: float(value) for symbol, value in returns.items()}
    result.n_picks = result.n_priced = len(returns)
    if result.n_priced:
        result.avg_return = float(returns.mean())
        result.median_return = float(returns.median())
        result.hit_rate = float((returns > 0).mean() * 100)
        result.multibagger_rate = float((returns > threshold).mean() * 100)
        result.max_return = float(returns.max())
        result.min_return = float(returns.min())

    result.benchmark_status = "NO_DATA"
    if benchmark in prices.columns:
        benchmark_entry, benchmark_exit = prices.loc[[entry, exit_date], benchmark]
        if pd.notna(benchmark_entry) and pd.notna(benchmark_exit):
            result.benchmark_return = float(benchmark_exit / benchmark_entry - 1)
            result.n_benchmark_matched = result.n_priced
            result.benchmark_status = "OK"

    if result.n_priced < result.n_selected:
        result.status = "PARTIAL" if result.n_priced else "SKIPPED"
        result.reason = f"Only {result.n_priced}/{result.n_selected} picks have both session prices"
        return result

    result.portfolio_return = result.avg_return
    result.status = "OK"
    if result.benchmark_return is None:
        result.reason = "Benchmark missing on entry or exit session"
    else:
        result.excess_return = result.portfolio_return - result.benchmark_return
    return result


def run_portfolio_backtest(
    top_n: int = 20,
    forward_months: int = 6,
    multibagger_threshold: float = 0.30,
    min_quarters: int = 4,
    *,
    as_of_date: str | None = None,
    benchmark_symbol: str = BENCHMARK_SYMBOL,
    history_db: str | Path = PROJECT_ROOT / "runtime" / "stocks.db",
    history_table: str = "fundamentals_pit",
    price_db: str | Path = PROJECT_ROOT / "runtime" / "pit_store.db",
    listing_data_dir: str | Path = PROJECT_ROOT / "data",
    report_path: str | Path = DEFAULT_REPORT,
) -> BacktestReport:
    """Measure fixed quarter-end cohorts using daily adjusted close history.

    The report averages full equal-weight cohorts. Returns on priced subsets
    remain visible as diagnostics but cannot qualify as portfolio returns.
    """
    if min(top_n, forward_months, min_quarters) < 1 or not np.isfinite(multibagger_threshold):
        raise ValueError("Positive top_n, forward_months and min_quarters and a finite threshold are required")
    today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
    default_cutoff = today - timedelta(days=1)
    cutoff = pd.Timestamp(strict_normalize_date(as_of_date if as_of_date is not None else default_cutoff))
    if cutoff.date() > today:
        raise ValueError("The evaluation date cannot be in the future")
    benchmark = _ticker(benchmark_symbol)
    if not benchmark:
        raise ValueError("A benchmark symbol is required")
    history_path = Path(history_db).resolve()
    price_path = Path(price_db).resolve()
    report_path = Path(report_path).resolve()
    if report_path in {history_path, price_path}:
        raise ValueError("Report path must differ from both database paths")
    report = BacktestReport(
        as_of_date=cutoff.date().isoformat(), top_n=top_n, forward_months=forward_months,
        multibagger_threshold=multibagger_threshold, min_quarters=min_quarters,
        benchmark_symbol=benchmark, history_source=f"{history_path}:{history_table}", price_source=str(price_path),
    )
    try:
        raw = _load_pit_data(history_path, history_table)
    except (sqlite3.Error, pd.errors.DatabaseError) as exc:
        report.reason = f"Unable to read PIT history: {exc}"
        _save_report(report, report_path)
        return report
    report.history_rows = len(raw)
    history = prepare_pit_history(raw)
    if not history.empty:
        history["symbol"] = history["symbol"].map(_ticker)
        history["score"] = pd.to_numeric(history["score"], errors="coerce")
        history = history[
            (history["as_of_date"] <= cutoff) & history["symbol"].ne("")
            & ~history["symbol"].str.startswith("^")
        ]
    report.eligible_history_rows = len(history)
    if not history.empty:
        report.validated_history_rows = int(
            history.get("batch_id", pd.Series(None, index=history.index, dtype=object)).notna().sum()
        )
        unvalidated = len(history) - report.validated_history_rows
        if history_table == "fundamentals_pit_reconciled":
            report.reconciled_candidate_rows = unvalidated
        else:
            report.legacy_history_rows = unvalidated
    try:
        prices = _price_matrix(load_closes(str(price_path)), cutoff)
    except (sqlite3.Error, pd.errors.DatabaseError) as exc:
        _log.warning("Unable to read adjusted price history", error=str(exc))
        prices = pd.DataFrame()
    if not prices.empty:
        report.latest_price_date = prices.index.max().date().isoformat()

    loader = SurvivorshipAdjustedLoader(str(listing_data_dir))
    if not history.empty:
        for quarter, observations in history.groupby(history["as_of_date"].dt.to_period("Q"), sort=True):
            report.quarters.append(_evaluate_quarter(
                quarter, observations, prices, cutoff, loader,
                top_n=top_n, months=forward_months, threshold=multibagger_threshold, benchmark=benchmark,
            ))

    complete = [q for q in report.quarters if q.portfolio_return is not None]
    matched = [q for q in complete if q.excess_return is not None]
    report.total_quarters = len(complete)
    report.benchmark_matched_quarters = len(matched)
    if complete:
        report.benchmark_status = (
            "OK" if len(matched) == len(complete) else "PARTIAL" if matched else "NO_DATA"
        )
    if len(complete) >= min_quarters:
        report.status = "OK" if report.benchmark_status == "OK" else "PARTIAL"
        report.avg_hit_rate = float(np.mean([q.hit_rate for q in complete]))
        report.avg_multibagger_rate = float(np.mean([q.multibagger_rate for q in complete]))
        report.avg_return = float(np.mean([q.portfolio_return for q in complete]))
        if matched:
            report.avg_excess_return = float(np.mean([q.excess_return for q in matched]))
        if len(matched) < len(complete):
            report.reason = f"Benchmark matched {len(matched)}/{len(complete)} complete portfolios"
    elif history.empty:
        report.reason = "No eligible PIT history available"
    else:
        report.reason = f"Only {len(complete)} complete priced quarters, need {min_quarters}"
    _save_report(report, report_path)
    _log.info("Portfolio backtest finished", status=report.status, reason=report.reason,
              complete_quarters=report.total_quarters, benchmark_matched=report.benchmark_matched_quarters)
    return report


def _save_report(report: BacktestReport, path: Path = DEFAULT_REPORT) -> None:
    """Publish a complete report, including skipped runs, atomically."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(report.to_dict(), indent=2, allow_nan=False), encoding="utf-8")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def load_report() -> dict | None:
    """Load the report at the canonical runtime path."""
    return json.loads(DEFAULT_REPORT.read_text(encoding="utf-8")) if DEFAULT_REPORT.is_file() else None


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Run the quarter-end portfolio backtest")
    parser.add_argument("--top-n", type=int, default=20)
    parser.add_argument("--months", type=int, default=6)
    parser.add_argument("--threshold", type=float, default=0.30)
    parser.add_argument("--min-quarters", type=int, default=4)
    parser.add_argument("--as-of", help="Last completed evaluation date (YYYY-MM-DD)")
    parser.add_argument("--benchmark", default=BENCHMARK_SYMBOL)
    parser.add_argument("--history-db", type=Path, default=PROJECT_ROOT / "runtime" / "stocks.db")
    parser.add_argument("--history-table", choices=HISTORY_TABLES, default="fundamentals_pit")
    parser.add_argument("--price-db", type=Path, default=PROJECT_ROOT / "runtime" / "pit_store.db")
    parser.add_argument("--report-path", type=Path, default=DEFAULT_REPORT)
    args = parser.parse_args()

    result = run_portfolio_backtest(
        top_n=args.top_n, forward_months=args.months, multibagger_threshold=args.threshold,
        min_quarters=args.min_quarters, as_of_date=args.as_of, benchmark_symbol=args.benchmark,
        history_db=args.history_db, history_table=args.history_table,
        price_db=args.price_db, report_path=args.report_path,
    )
    print(json.dumps(result.to_dict(), indent=2, allow_nan=False))
