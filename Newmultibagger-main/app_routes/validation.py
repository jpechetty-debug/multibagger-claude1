"""
app_routes/validation.py

Exposes Sovereign AI Validation outputs (Month 4 deliverables) to the React/Vite dashboard.
"""

import json
import sqlite3
from contextlib import closing
from datetime import date, datetime
from math import isclose
from pathlib import Path
from threading import Lock
from typing import Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from db import repository

router = APIRouter(prefix="/api/validation", tags=["validation"])
VALIDATION_DIR = Path(__file__).resolve().parents[1] / "validation"

def _load_json(filename: str) -> dict:
    filepath = VALIDATION_DIR / filename
    if not filepath.exists():
        return {}
    try:
        with open(filepath) as f:
            return json.load(f)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to read {filename}: {str(e)}")

@router.get("/trust")
async def get_trust_score():
    return _load_json("trust.json")

@router.get("/holdout")
async def get_holdout_validation():
    return _load_json("holdout.json")

@router.get("/regime")
async def get_regime_validation():
    return _load_json("regime.json")

@router.get("/shap")
async def get_explainability_audit():
    return _load_json("shap.json")

@router.get("/feature-stability")
async def get_feature_stability():
    return _load_json("feature_stability.json")

@router.get("/ablation")
async def get_ablation_impact():
    return _load_json("ablation.json")

@router.get("/compounder")
async def get_compounder_capture():
    return _load_json("compounder.json")

@router.get("/dashboard")
async def get_full_dashboard_state():
    """Aggregates all validation modules into a single payload for the UI."""
    return {
        "trust": _load_json("trust.json"),
        "holdout": _load_json("holdout.json"),
        "regime": _load_json("regime.json"),
        "shap": _load_json("shap.json"),
        "stability": _load_json("feature_stability.json"),
        "ablation": _load_json("ablation.json"),
        "compounder": _load_json("compounder.json")
    }



class ReplayHorizon(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    screen: Literal["ready", "before_risk", "score_only"]
    sessions: Literal[63, 126, 252]
    signals: int = Field(ge=0)
    pending_dates: int = Field(ge=0)
    incomplete_dates: int = Field(ge=0)
    complete_dates: int = Field(ge=0)
    net_pct: float | None
    benchmark_pct: float | None
    excess_pp: float | None

    @model_validator(mode="after")
    def check_coverage(self):
        counts = self.pending_dates + self.incomplete_dates + self.complete_dates
        metrics = (self.net_pct, self.benchmark_pct, self.excess_pp)
        if counts > self.signals or (self.signals and not counts):
            raise ValueError("Invalid scan date counts")
        if any((value is not None) != bool(self.complete_dates) for value in metrics):
            raise ValueError("Returns require complete observation dates")
        return self


class RiskComparison(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    sessions: Literal[63, 126, 252]
    matched_dates: int = Field(ge=0)
    all_filtered_dates: int = Field(ge=0)
    mean_risk_filter_delta_pp: float | None

    @model_validator(mode="after")
    def check_pairs(self):
        if bool(self.matched_dates) != (self.mean_risk_filter_delta_pp is not None):
            raise ValueError("Risk filter impact requires matched scan dates")
        return self


class WatchObservation(BaseModel):
    scan_date: date
    quote_date: date | None
    status: Literal["WATCH", "READY", "OUTSIDE_SCREEN"]
    setup: str
    checks: list[str]

    @model_validator(mode="after")
    def check_quote(self):
        if self.quote_date and self.quote_date > self.scan_date:
            raise ValueError("Future quote in scan")
        return self


class WatchProgress(BaseModel):
    symbol: str
    first_watch: date
    first_ready: date | None
    scan_count: int = Field(ge=1)
    quote_count: int = Field(ge=0)
    previous: WatchObservation | None
    latest: WatchObservation

    @model_validator(mode="after")
    def check_sequence(self):
        if self.quote_count > self.scan_count or self.first_watch > self.latest.scan_date:
            raise ValueError("Invalid WATCH history")
        if (self.scan_count > 1) != bool(self.previous):
            raise ValueError("Missing prior scan")
        if self.previous and not self.first_watch <= self.previous.scan_date < self.latest.scan_date:
            raise ValueError("Scan dates out of order")
        if self.first_ready and not self.first_watch < self.first_ready <= self.latest.scan_date:
            raise ValueError("Invalid first READY date")
        if self.latest.status == "READY" and not self.first_ready:
            raise ValueError("Missing READY transition")
        return self


class ReadyWindow(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    sessions: Literal[63, 126, 252]
    elapsed: int = Field(ge=0)
    status: Literal["pending", "incomplete", "complete"]
    missing_closes: int = Field(ge=0)
    drawdown_pct: float | None = Field(default=None, ge=-100, le=0)
    stop_breach: date | None = None
    net_pct: float | None = None
    benchmark_pct: float | None = None
    excess_pp: float | None = None
    loss: bool | None = None
    lagged: bool | None = None

    @model_validator(mode="after")
    def verify_window(self):
        complete = self.status == "complete"
        if self.elapsed > self.sessions or (self.status == "pending") != (self.elapsed < self.sessions):
            raise ValueError("Inconsistent READY holding period")
        if self.missing_closes > self.elapsed + 1:
            raise ValueError("Invalid number of missing closes")
        if self.missing_closes and (self.drawdown_pct is not None or self.stop_breach):
            raise ValueError("Daily risk evidence requires a complete close series")
        metrics = (self.net_pct, self.benchmark_pct, self.excess_pp, self.loss, self.lagged)
        if any((metric is not None) != complete for metric in metrics):
            raise ValueError("Only finished matched returns can establish a loss or lag")
        if complete and (self.loss != (self.net_pct < 0) or self.lagged != (self.excess_pp < 0)):
            raise ValueError("Inconsistent READY return flags")
        return self


class ReadyMark(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    as_of: date
    stock_entry: float | None = Field(gt=0)
    stock_close: float | None = Field(gt=0)
    benchmark_entry: float | None = Field(gt=0)
    benchmark_close: float | None = Field(gt=0)
    net_pct: float | None = None
    benchmark_pct: float | None = None
    excess_pp: float | None = None


class ReadyProgress(BaseModel):
    symbol: str
    decision: date
    entry: date | None
    entry_priced: bool
    benchmark_entry_priced: bool | None = None
    latest_close_missing: bool = False
    mark: ReadyMark | None = None
    stop_verified: bool
    windows: list[ReadyWindow]

    def validate_mark(self, cutoff: date, last_index: date | None, cost: float):
        from backtest.shortlist_replay import matched_returns

        mark = self.mark
        if mark is None:
            return
        if not self.entry or not self.entry <= mark.as_of <= cutoff or self.windows[-1].status != "pending":
            raise ValueError("Invalid interim observation date")
        if (self.entry_priced != (mark.stock_entry is not None)
                or self.benchmark_entry_priced != (mark.benchmark_entry is not None)):
            raise ValueError("Inconsistent entry prices")
        if mark.benchmark_close is not None and (not last_index or last_index < mark.as_of):
            raise ValueError("Interim close exceeds benchmark history")
        if mark.as_of == self.entry and (mark.stock_entry != mark.stock_close
                                         or mark.benchmark_entry != mark.benchmark_close):
            raise ValueError("Conflicting entry closes")
        prices = (mark.stock_entry, mark.stock_close, mark.benchmark_entry, mark.benchmark_close)
        if mark.as_of == self.entry or None in prices:
            if any(value is not None for value in (mark.net_pct, mark.benchmark_pct, mark.excess_pp)):
                raise ValueError("Interim returns require two matched sessions")
            return
        expected = matched_returns(mark.stock_close / mark.stock_entry, mark.benchmark_close / mark.benchmark_entry, cost)
        for key, value in expected.items():
            actual = getattr(mark, key)
            if actual is None or not isclose(actual, value, abs_tol=1e-8):
                raise ValueError("Inconsistent interim return")


class ReplayAudit(BaseModel):
    live_screen_rows: int = 0
    replayed_dates: int = 0
    aligned_peer_comparisons: int = 0
    ready_signals: int = 0
    WATCH: int = Field(default=0, ge=0)
    watch_entries: dict[str, int] = Field(default_factory=dict)
    watch_progress: list[WatchProgress] | None = None
    ready_progress: list[ReadyProgress] | None = None
    last_capture: str | None = None


class ReplaySummary(BaseModel):
    """Expose validation metrics and captured screening states. Trade observations stay local."""

    screen_version: Literal[12]
    cutoff: date
    last_benchmark_close: date | None
    benchmark: Literal["^NSEI"]
    baseline: str
    cost_bps_per_side: float = Field(ge=0, lt=10000)
    audit: ReplayAudit
    summary: list[ReplayHorizon]
    risk_comparison: list[RiskComparison]
    coverage_gaps: list[str]

    @model_validator(mode="after")
    def validate_horizons(self):
        required = {(screen, length) for screen in ("ready", "before_risk", "score_only") for length in (63, 126, 252)}
        if len(self.summary) != len(required) or {(row.screen, row.sessions) for row in self.summary} != required:
            raise ValueError("Incomplete replay horizons")
        if len(self.risk_comparison) != 3 or {r.sessions for r in self.risk_comparison} != {63, 126, 252}:
            raise ValueError("Incomplete risk comparisons")
        if self.last_benchmark_close and self.last_benchmark_close > self.cutoff:
            raise ValueError("Benchmark observation after cutoff")
        ready = self.audit.ready_progress
        if ready is not None:
            keys = {(item.symbol, item.decision) for item in ready}
            if len(keys) != len(ready) or len(keys) != self.audit.ready_signals:
                raise ValueError("Inconsistent READY history")
            for item in ready:
                if item.decision > self.cutoff or (item.entry and not item.decision < item.entry <= self.cutoff):
                    raise ValueError("Invalid READY dates")
                if [window.sessions for window in item.windows] != [63, 126, 252]:
                    raise ValueError("Missing READY holding periods")
                item.validate_mark(self.cutoff, self.last_benchmark_close, self.cost_bps_per_side)
                for window in item.windows:
                    if item.entry is None and (item.entry_priced or item.benchmark_entry_priced or item.latest_close_missing
                                               or window.elapsed or window.missing_closes or window.drawdown_pct is not None):
                        raise ValueError("Evidence before entry")
                    if window.status == "complete" and (not item.entry_priced or item.benchmark_entry_priced is False):
                        raise ValueError("Matched returns require both entry closes")
                    if window.stop_breach and (not item.entry or not item.stop_verified
                                               or not item.entry <= window.stop_breach <= self.cutoff):
                        raise ValueError("Invalid risk observation")
        tracked = self.audit.watch_progress or []
        if any(row.latest.scan_date > self.cutoff for row in tracked):
            raise ValueError("WATCH scan after cutoff")
        if len({row.symbol for row in tracked}) != len(tracked):
            raise ValueError("Duplicate WATCH history")
        return self


class CaptureProgress(BaseModel):
    dates: int
    rows: int
    with_peers: int
    latest: date | None
    last_capture: str | None


class ShortlistValidation(BaseModel):
    captures: CaptureProgress | None
    report: ReplaySummary | None
    state: Literal["missing", "unreadable", "updated", "historical", "available"]


def _capture_progress(path: Path, today: date) -> CaptureProgress | None:
    """Read capture counts from the scan database without running a replay or migrating it."""
    try:
        with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=2)) as conn:
            conn.execute("BEGIN")
            columns = {row[1] for row in conn.execute("PRAGMA table_info(fundamentals_pit)")}
            if not columns:
                return None
            if "screen_version" not in columns:
                return CaptureProgress(dates=0, rows=0, with_peers=0, latest=None, last_capture=None)
            peers = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='shortlist_universe'").fetchone()
            aligned = "day IN (SELECT capture_day FROM shortlist_universe)" if peers else "0"
            row = conn.execute(f"""
                WITH captures AS (
                    SELECT {repository._PIT_AVAILABLE_DATE} AS day, source_updated_at
                    FROM fundamentals_pit
                    WHERE {repository._PIT_VALID_CAPTURE} AND {repository._PIT_AVAILABLE_DATE} <= ?
                      AND screen_version = 12 AND batch_id IS NOT NULL AND batch_id != ''
                      AND source_updated_at IS NOT NULL
                )
                SELECT COUNT(DISTINCT day), COUNT(*), COUNT(DISTINCT CASE WHEN {aligned} THEN day END),
                       MAX(day), MAX(source_updated_at)
                FROM captures
            """, (today.isoformat(),)).fetchone()
            return CaptureProgress(dates=row[0], rows=row[1], with_peers=row[2], latest=row[3], last_capture=row[4])
    except (sqlite3.Error, ValueError):
        return None


@router.get("/shortlist", response_model=ShortlistValidation)
def get_shortlist_validation() -> ShortlistValidation:
    """Return saved screen outcomes and independently check for new scan evidence."""
    today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
    path = Path(repository.DB_NAME)
    captures = _capture_progress(path, today)
    source = path.parent / "models" / "shortlist_replay.json"
    try:
        report = ReplaySummary.model_validate_json(source.read_bytes())
        if report.cutoff > today:
            raise ValueError("Future replay")
    except FileNotFoundError:
        return ShortlistValidation(captures=captures, report=None, state="missing")
    except (OSError, ValidationError, ValueError):
        return ShortlistValidation(captures=captures, report=None, state="unreadable")
    state = "available"
    if captures and (captures.rows != report.audit.live_screen_rows
                     or captures.last_capture != report.audit.last_capture
                     or captures.with_peers != report.audit.replayed_dates):
        state = "updated"
    elif report.cutoff < today:
        state = "historical"
    return ShortlistValidation(captures=captures, report=report, state=state)


_replay_lock = Lock()


@router.post("/shortlist/replay", response_model=ShortlistValidation)
def replay_shortlist() -> ShortlistValidation:
    """Rerun the end-of-day comparison from local evidence using the saved cost assumption."""
    from backtest.shortlist_replay import save_report

    if not _replay_lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="A shortlist replay is already running. Reload in a moment.")
    try:
        current = get_shortlist_validation()
        cost = current.report.cost_bps_per_side if current.report else 10
        today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
        save_report(Path(repository.DB_NAME), today, cost)
        return get_shortlist_validation()
    except (OSError, sqlite3.Error, ValueError, KeyError) as exc:
        raise HTTPException(status_code=503, detail="Replay failed. Check the scan database and cached prices.") from exc
    finally:
        _replay_lock.release()
