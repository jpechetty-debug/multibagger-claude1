"""Offline, capture-date replay of the 3–12 month shortlist and its risk filter."""

import argparse
import json
import sqlite3
from bisect import bisect_right
from collections import Counter, defaultdict
from contextlib import closing
from datetime import date, datetime, time, timedelta
from itertools import groupby
from math import isfinite
from pathlib import Path
from statistics import mean, median
from tempfile import NamedTemporaryFile, TemporaryDirectory
from zoneinfo import ZoneInfo

import pandas as pd

from db.date_utils import strict_normalize_date
from db.repository import DB_NAME, _PIT_AVAILABLE_DATE, _PIT_VALID_CAPTURE
from modules.adapters.bhavcopy_history import _trading_days
from modules.data_layer.price_history import BENCHMARK_SYMBOL, _download_closes, load_closes
from modules.pick_selection import rank_current_picks

HORIZONS = (63, 126, 252)


def capture_days(conn: sqlite3.Connection, cutoff: date):
    """Reconstruct the latest known peer universe at each end-of-day live capture."""
    conn.row_factory = sqlite3.Row
    has_peers = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='shortlist_universe'").fetchone()
    cursor = conn.execute(f"""
        SELECT *, {_PIT_AVAILABLE_DATE} AS available_day
        FROM fundamentals_pit
        WHERE {_PIT_VALID_CAPTURE} AND {_PIT_AVAILABLE_DATE} <= ?
        ORDER BY available_day, as_of_date, symbol
    """, (cutoff.isoformat(),))
    for day, group in groupby(cursor, key=lambda row: row["available_day"]):
        captured = {}
        count = 0
        for raw in group:
            row = dict(raw)
            count += 1
            # Preserve the original fundamental age even for a newly captured scan.
            row["as_of_date"] = row.get("source_as_of_date") if row.get("batch_id") else row["as_of_date"]
            row["updated_at"] = row.get("source_updated_at")
            if row.get("screen_version") == 12 and row.get("batch_id") and row["updated_at"]:
                captured[row["symbol"]] = row
        peers = None
        if captured and has_peers:
            peers = conn.execute("SELECT sectors_json FROM shortlist_universe WHERE capture_day=?", (day,)).fetchone()
        universe = []
        if peers:
            # Peers need only their historical sector for cross-sectional ranking.
            # Only symbols actually observed this day can generate a new signal.
            for symbol, sector in json.loads(peers[0]).items():
                universe.append({**captured.get(symbol, {}), "symbol": symbol, "sector": sector})
        yield date.fromisoformat(day), universe, captured, count


def _watch_observation(row: dict, day: date) -> dict:
    """Use the capture day for status changes and the closing session for price evidence."""
    try:
        quote = date.fromisoformat(strict_normalize_date(row.get("last_price_date")))
        if quote > day:
            quote = None
    except (ValueError, TypeError, OverflowError):
        quote = None
    return {
        "scan_date": day.isoformat(),
        "quote_date": quote.isoformat() if quote else None,
        "status": row["pick_status"],
        "setup": row["entry_setup"],
        "checks": [] if row["pick_status"] == "READY" else row["pick_reasons"],
    }


def _watch_progress(history: dict[str, list[dict]]) -> list[dict]:
    """One row per distinct WATCH symbol, with the last two actual observations."""
    progress = []
    for symbol, events in history.items():
        latest = events[-1]
        previous = events[-2] if len(events) > 1 else None
        progress.append({
            "symbol": symbol,
            "first_watch": events[0]["scan_date"],
            "first_ready": next((item["scan_date"] for item in events if item["status"] == "READY"), None),
            "scan_count": len(events),
            "quote_count": len({item["quote_date"] for item in events if item["quote_date"]}),
            "previous": previous,
            "latest": latest,
        })
    return sorted(progress, key=lambda item: (item["latest"]["scan_date"], item["latest"]["status"] == "READY"),
                  reverse=True)


def decisions(conn: sqlite3.Connection, cutoff: date) -> tuple[dict, list[dict]]:
    audit = Counter()
    waiting = Counter()
    watch_history = defaultdict(list)
    signals = []
    for day, universe, captured, count in capture_days(conn, cutoff):
        audit["observation_dates"] += 1
        audit["observations"] += count
        audit["live_screen_rows"] += len(captured)
        if not captured:
            continue
        if not universe:
            audit["missing_peer_dates"] += 1
            continue
        audit["replayed_dates"] += 1
        audit["last_capture"] = max(row["updated_at"] for row in captured.values())
        ranked = rank_current_picks(universe, reference_date=day)
        for row in ranked:
            if row["symbol"] not in captured:
                continue
            audit[row["pick_status"]] += 1
            # Missing symbols in a partial scan never imply a rejection or a new observation.
            if row["pick_status"] == "WATCH" or row["symbol"] in watch_history:
                watch_history[row["symbol"]].append(_watch_observation(row, day))
            if row["pick_status"] == "WATCH" and not row["pick_timing_ok"]:
                waiting[row["entry_setup"]] += 1
            if row.get("leadership_score") is not None:
                audit["aligned_peer_comparisons"] += 1
            if row["pre_risk_ready"]:
                signals.append({"date": day.isoformat(), "symbol": row["symbol"], "score": row["pick_score"],
                                "stop_fraction": (row["setup_stop"] / float(row["price"])
                                                  if row.get("setup_stop") and row.get("price") else None),
                                "quote_date": row.get("last_price_date"),
                                "risk_filter": row["setup_risk_ok"], "status": row["pick_status"]})
    return {**audit, "watch_entries": dict(waiting.most_common()),
            "watch_progress": _watch_progress(watch_history)}, signals


def score_baseline(conn: sqlite3.Connection, cutoff: date) -> list[dict]:
    """Diagnostic on the archived raw ranking, restricted to broad, dated scans."""
    rows = conn.execute(f"""
        WITH captures AS (
            SELECT symbol, score, {_PIT_AVAILABLE_DATE} AS day
            FROM fundamentals_pit
            WHERE {_PIT_VALID_CAPTURE} AND {_PIT_AVAILABLE_DATE} <= ?
              AND DATE(source_updated_at) = as_of_date AND score IS NOT NULL
        ), ranked AS (
            SELECT *, COUNT(*) OVER (PARTITION BY day) AS sample,
                MAX(score) OVER (PARTITION BY day) AS best_score,
                ROW_NUMBER() OVER (PARTITION BY day ORDER BY score DESC, symbol) AS position
            FROM captures
        )
        SELECT day, symbol, score FROM ranked WHERE sample >= 1000 AND best_score > 0 AND position <= 10
        ORDER BY day, position
    """, (cutoff.isoformat(),))
    return [{"date": day, "symbol": symbol, "score": score, "status": "SCORE_ONLY"} for day, symbol, score in rows]


def matched_returns(stock: float, benchmark: float, cost_bps: float) -> dict[str, float]:
    """Use the same two-sided stock costs for interim marks and fixed exits."""
    cost = cost_bps / 10000
    net = 100 * (stock * (1 - cost) / (1 + cost) - 1)
    index = 100 * (benchmark - 1)
    return {"net_pct": net, "benchmark_pct": index, "excess_pp": net - index}


def forward_returns(signals: list[dict], prices: pd.DataFrame, sessions: list[date],
                    *, cutoff: date, cost_bps: float = 10) -> list[dict]:
    """Enter next session close. Price both legs on identical, fixed calendar sessions."""
    if not isfinite(cost_bps) or not 0 <= cost_bps < 10000:
        raise ValueError("Cost per side must be between 0 and 10,000 bps (exclusive upper bound)")
    sessions = sorted({day for day in sessions if day <= cutoff})
    history = prices.assign(date=pd.to_datetime(prices["date"]).dt.date)
    closes = history.loc[history["date"] <= cutoff].set_index(["symbol", "date"])["close"]
    if not closes.index.is_unique:
        raise ValueError("Duplicate symbol/session close")

    def growth(symbol, start, end):
        first = closes.get((symbol, start))
        last = closes.get((symbol, end))
        if any(pd.isna(p) or not isfinite(p) or p <= 0 for p in (first, last)):
            return None
        return float(last / first)

    outcomes = []
    for signal in signals:
        decision = date.fromisoformat(signal["date"])
        if decision > cutoff:
            continue
        start = bisect_right(sessions, decision)
        for length in HORIZONS:
            out = {**signal, "sessions": length, "outcome": "pending"}
            outcomes.append(out)
            if start >= len(sessions):
                continue
            entry = sessions[start]
            out["entry"] = entry.isoformat()
            if start + length >= len(sessions):
                continue
            exit_day = sessions[start + length]
            out["exit"] = exit_day.isoformat()
            stock = growth(signal["symbol"], entry, exit_day)
            index = growth(BENCHMARK_SYMBOL, entry, exit_day)
            if stock is None or index is None:
                out.update(outcome="incomplete", missing_stock=stock is None, missing_benchmark=index is None)
                continue
            out.update(outcome="complete", **matched_returns(stock, index, cost_bps))
    return outcomes


def ready_progress(outcomes: list[dict], prices: pd.DataFrame, sessions: list[date], cutoff: date,
                   *, cost_bps: float) -> list[dict]:
    """Audit each saved READY decision without counting unfinished returns as losses."""
    groups = defaultdict(list)
    for item in outcomes:
        if item["status"] == "READY":
            groups[item["date"], item["symbol"]].append(item)
    if not groups:
        return []
    calendar = sorted({day for day in sessions if day <= cutoff})
    history = prices.assign(date=pd.to_datetime(prices["date"]).dt.date)
    tracked = {s for _, s in groups} | {BENCHMARK_SYMBOL}
    history = history.loc[history["date"].le(cutoff) & history["symbol"].isin(tracked)]
    closes = history.set_index(["symbol", "date"])["close"]
    if not closes.index.is_unique:
        raise ValueError("Duplicate symbol/session close")

    def price_on(symbol, day):
        price = closes.get((symbol, day))
        return float(price) if pd.notna(price) and isfinite(price) and price > 0 else None

    records = []
    for (day, symbol), rows in sorted(groups.items(), reverse=True):
        decision = date.fromisoformat(day)
        first = bisect_right(calendar, decision)
        entry = calendar[first] if first < len(calendar) else None
        quote = rows[0].get("quote_date")
        fraction = rows[0].get("stop_fraction")
        base = price_on(symbol, decision) if quote == day else None
        # Apply the captured stop ratio on the adjusted series to survive splits.
        threshold = base * fraction if base and fraction and 0 < fraction < 1 else None
        path = calendar[first:first + max(HORIZONS) + 1]
        tape = [price_on(symbol, session) for session in path]
        index_entry = price_on(BENCHMARK_SYMBOL, entry) if entry else None
        mark = None
        if path and len(path) <= max(HORIZONS):
            # Preserve the expected session even if one provider is late.
            index_close = price_on(BENCHMARK_SYMBOL, path[-1])
            mark = {"as_of": path[-1].isoformat(), "stock_entry": tape[0], "stock_close": tape[-1],
                    "benchmark_entry": index_entry, "benchmark_close": index_close}
            if len(path) > 1 and tape[0] and tape[-1] and index_entry and index_close:
                mark.update(matched_returns(tape[-1] / tape[0], index_close / index_entry, cost_bps))
        windows = []
        for row in sorted(rows, key=lambda item: item["sessions"]):
            length = row["sessions"]
            values = tape[:length + 1]
            window = {"sessions": length, "elapsed": max(0, len(values) - 1), "status": row["outcome"],
                      "missing_closes": values.count(None), "drawdown_pct": None, "stop_breach": None}
            if values and not window["missing_closes"]:
                peak = values[0]
                worst = 0.0
                for i, close in enumerate(values):
                    peak = max(peak, close)
                    worst = min(worst, close / peak - 1)
                    if threshold and close <= threshold and window["stop_breach"] is None:
                        window["stop_breach"] = path[i].isoformat()
                window["drawdown_pct"] = round(100 * worst, 4)
            if row["outcome"] == "complete":
                window.update(net_pct=row["net_pct"], benchmark_pct=row["benchmark_pct"],
                              excess_pp=row["excess_pp"], loss=row["net_pct"] < 0,
                              lagged=row["excess_pp"] < 0)
            windows.append(window)
        records.append({"symbol": symbol, "decision": day, "entry": entry.isoformat() if entry else None,
                        "entry_priced": bool(tape and tape[0] is not None),
                        "benchmark_entry_priced": index_entry is not None, "mark": mark,
                        "latest_close_missing": bool(path and path[-1] == cutoff and tape[-1] is None),
                        "stop_verified": threshold is not None,
                        "windows": windows})
    return records


def summarize(outcomes: list[dict]) -> list[dict]:
    """Equal weight by stock within capture date, then by date. Never drop missing exits."""
    summary = []
    for horizon in HORIZONS:
        for screen in ("before_risk", "ready", "score_only"):
            cohorts = defaultdict(list)
            for row in outcomes:
                if row["sessions"] != horizon:
                    continue
                if screen == row["status"].lower() or (screen == "before_risk" and row["status"] in {"READY", "WATCH"}):
                    cohorts[row["date"]].append(row)
            counts = Counter()
            completed = []
            for rows in cohorts.values():
                if any(row["outcome"] != "complete" for row in rows):
                    counts[rows[0]["outcome"] if rows[0]["outcome"] == "pending" else "incomplete"] += 1
                    continue
                completed.append({key: mean(row[key] for row in rows)
                                  for key in ("net_pct", "benchmark_pct", "excess_pp")})
            summary.append({
                "screen": screen, "sessions": horizon, "signals": sum(map(len, cohorts.values())),
                "pending_dates": counts["pending"], "incomplete_dates": counts["incomplete"],
                "complete_dates": len(completed),
                "median_excess_pp": round(median(row["excess_pp"] for row in completed), 4) if completed else None,
                "worst_net_pct": round(min(row["net_pct"] for row in completed), 4) if completed else None,
                **{key: round(mean(row[key] for row in completed), 4) if completed else None
                   for key in ("net_pct", "benchmark_pct", "excess_pp")},
                "beat_benchmark_pct": round(100 * mean(row["excess_pp"] > 0 for row in completed), 2)
                if completed else None,
            })
    return summary


def paired_risk_comparison(outcomes: list[dict]) -> list[dict]:
    """Measure the change from the last filter on the same fully observed decision days."""
    comparison = []
    for horizon in HORIZONS:
        cohorts = defaultdict(list)
        for row in outcomes:
            if row["sessions"] == horizon and row["status"] in {"READY", "WATCH"}:
                cohorts[row["date"]].append(row)
        differences = []
        rejected_all = 0
        for rows in cohorts.values():
            kept = [row for row in rows if row["status"] == "READY"]
            if not kept:
                rejected_all += 1
            elif all(row["outcome"] == "complete" for row in rows):
                differences.append(mean(row["net_pct"] for row in kept) - mean(row["net_pct"] for row in rows))
        comparison.append({"sessions": horizon, "matched_dates": len(differences),
                           "all_filtered_dates": rejected_all,
                           "mean_risk_filter_delta_pp": round(mean(differences), 4) if differences else None})
    return comparison


def evaluation_prices(signals: list[dict], cutoff: date, *, refresh: bool, cache: Path | None) -> pd.DataFrame:
    """Use one adjustment basis per ticker. Keep evaluation downloads separate from training data."""
    if refresh and signals:
        symbols = sorted({row["symbol"] for row in signals} | {BENCHMARK_SYMBOL})
        wide = _download_closes(symbols, min(date.fromisoformat(row["date"]) for row in signals))
        if wide.empty or BENCHMARK_SYMBOL not in wide or wide[BENCHMARK_SYMBOL].dropna().empty:
            raise ValueError("Benchmark download failed. Existing offline data preserved.")
        wide = wide.loc[wide.index.date <= cutoff]
        if wide.empty or wide[BENCHMARK_SYMBOL].dropna().empty:
            raise ValueError("No completed benchmark session at cutoff")
        missing = set(symbols) - set(wide.dropna(axis=1, how="all"))
        if missing:
            raise ValueError(f"Missing downloaded series for {sorted(missing)}. Existing cache preserved.")
        prices = wide.rename_axis(index="date", columns="symbol").stack().rename("close").reset_index()
        if cache is not None:
            cache.parent.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(mode="w", dir=cache.parent, delete=False, newline="", encoding="utf-8") as tmp:
                prices.to_csv(tmp, index=False)
            Path(tmp.name).replace(cache)
    elif cache is not None and cache.is_file():
        prices = pd.read_csv(cache, usecols=["date", "symbol", "close"])
    else:
        prices = load_closes()
    prices["date"] = pd.to_datetime(prices["date"], errors="coerce")
    prices["close"] = pd.to_numeric(prices["close"], errors="coerce")
    return prices.loc[prices["date"].dt.date <= cutoff]


def report(db_path: Path, cutoff: date, cost_bps: float = 10, *, refresh: bool = False, cache: Path | None = None) -> dict:
    now = datetime.now(ZoneInfo("Asia/Kolkata"))
    today = now.date()
    if cutoff > today:
        raise ValueError("Report cutoff cannot be in the future")
    with closing(sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)) as conn:
        conn.execute("BEGIN")
        audit, signals = decisions(conn, cutoff)
        audit["before_risk_signals"] = len(signals)
        audit["ready_signals"] = sum(signal["status"] == "READY" for signal in signals)
        signals.extend(score_baseline(conn, cutoff))
        signals.sort(key=lambda row: row["date"])
        preview = None
        if cutoff == today:
            current = [dict(row) for row in conn.execute("SELECT * FROM multibaggers")]
            ranked = rank_current_picks(current, reference_date=today)
            preview = dict(Counter(row["pick_status"] for row in ranked))
            preview["quote_date"] = max((row["last_price_date"] for row in current
                                         if row.get("last_price_date")), default=None)
    # Intraday downloads can contain a partial last bar. Only use finalized sessions.
    price_cutoff = min(cutoff, today - timedelta(days=int(now.time() < time(16))))
    history = evaluation_prices(signals, price_cutoff, refresh=refresh, cache=cache)
    if signals:
        history = history.loc[history["symbol"].isin({row["symbol"] for row in signals} | {BENCHMARK_SYMBOL})]
    benchmark = history.loc[history["symbol"] == BENCHMARK_SYMBOL]
    first = date.fromisoformat(signals[0]["date"]) if signals else None
    sessions = list(_trading_days(first, price_cutoff)) if first and first < price_cutoff else []
    outcomes = forward_returns(signals, history, sessions, cutoff=price_cutoff, cost_bps=cost_bps)
    audit["ready_progress"] = ready_progress(outcomes, history, sessions, price_cutoff, cost_bps=cost_bps)
    results = summarize(outcomes)
    blockers = []
    if not audit.get("live_screen_rows"):
        blockers.append("Legacy captures lack versioned shortlist inputs")
    if audit.get("missing_peer_dates"):
        blockers.append("Some live captures lack a frozen sector universe")
    if not audit.get("aligned_peer_comparisons"):
        blockers.append("No historical capture with aligned peer comparisons")
    if benchmark.empty:
        blockers.append("No stored Nifty 50 closes")
    if audit.get("replayed_dates") and not audit["ready_signals"]:
        blockers.append("No READY signals on replayed dates")
    if any(item["outcome"] == "incomplete" for item in outcomes):
        blockers.append("Missing stock or benchmark close on a required session")
    return {
        "cutoff": cutoff.isoformat(), "price_cutoff": price_cutoff.isoformat(), "screen_version": 12,
        "audit": audit, "current_only": preview,
        "coverage_gaps": blockers, "benchmark": BENCHMARK_SYMBOL, "benchmark_closes": len(benchmark),
        "last_adjusted_close": None if history.empty else history["date"].max().date().isoformat(),
        "last_benchmark_close": None if benchmark.empty else benchmark["date"].max().date().isoformat(),
        "cost_bps_per_side": cost_bps,
        "close_source": "shortlist_closes.csv" if cache and cache.is_file() and signals else "price_history",
        "baseline": "Ten highest stored scores per scan with at least 1,000 same-day scores and a positive maximum. "
                    "Ties ordered by ticker. Independent of the current shortlist.",
        "method": "Next NSE close, fixed-session exits, equal-weight capture cohorts. Overlapping horizons. "
                  "Adjusted closing returns with no simulated stop orders. Benchmark before costs.",
        "status": "measured" if any(r["complete_dates"] for r in results if r["screen"] == "ready")
                  else "insufficient_history",
        "summary": results, "risk_comparison": paired_risk_comparison(outcomes), "observations": outcomes,
    }


def save_report(db_path: Path, cutoff: date, cost_bps: float = 10, *, refresh: bool = False,
                require_session: bool = False) -> tuple[dict, Path]:
    """Publish a complete file in one rename, keeping the previous report on failure."""
    directory = db_path.parent / "models"
    directory.mkdir(parents=True, exist_ok=True)
    cache = directory / "shortlist_closes.csv"
    destination = directory / "shortlist_replay.json"
    with TemporaryDirectory(dir=directory) as staging:
        temporary = Path(staging) / destination.name
        staged_prices = Path(staging) / cache.name if refresh else cache
        result = report(db_path, cutoff, cost_bps, refresh=refresh, cache=staged_prices)
        if require_session and result["last_benchmark_close"] != cutoff.isoformat():
            raise ValueError("Nifty 50 has not published the required close")
        if refresh and staged_prices.is_file() and cache.is_file():
            # Revised adjustments may change values. A partial download must never
            # remove previously available observations from an evaluated series.
            old = pd.read_csv(cache, usecols=["symbol", "date"])
            new = pd.read_csv(staged_prices, usecols=["symbol", "date"])
            required = old[old["symbol"].isin(new["symbol"]) & old["date"].le(cutoff.isoformat())]
            if not pd.MultiIndex.from_frame(required).isin(pd.MultiIndex.from_frame(new)).all():
                raise ValueError("Adjusted price refresh lost prior sessions. Existing replay preserved.")
        temporary.write_text(json.dumps(result, indent=2, allow_nan=False), encoding="utf-8")
        if refresh and staged_prices.is_file():
            staged_prices.replace(cache)
        temporary.replace(destination)
    return result, destination


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--as-of", type=date.fromisoformat, default=datetime.now(ZoneInfo("Asia/Kolkata")).date())
    parser.add_argument("--cost-bps", type=float, default=10)
    parser.add_argument("--refresh", action="store_true", help="Download adjusted closes for the evaluated stocks and Nifty")
    args = parser.parse_args()
    result, destination = save_report(Path(DB_NAME), args.as_of, args.cost_bps, refresh=args.refresh)
    print(json.dumps({k: v for k, v in result.items() if k not in {"summary", "observations"}}, indent=2))
    for row in result["summary"]:
        if row["signals"]:
            print(row)
    print(destination)


if __name__ == "__main__":
    main()
