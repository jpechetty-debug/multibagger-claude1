# Architecture

## Canonical Entry Points

- FastAPI app: `uvicorn main:app --reload`
- Runtime worker: `python -m worker.runtime`
- CLI: `python sovereign_cli.py ...` (Centralized operational wrapper)
- Frontend: `web-ui/`

The repo-root `main.py` is the only active web application entry point.

## Active Backend Layout

- `main.py`: FastAPI routes, request orchestration, web-only lifecycle hooks
- `modules/`: domain logic, scoring, data ingestion, research signals
- `modules/strategies/`: Quantitative strategies and allocation logic
- `runtime/`: Database storage, PID files, and local state (IGNORED)
- `worker/`: async/background worker plumbing and standalone runtime jobs
- `scripts/internal/`: Maintenance and operational scripts (Invoked via CLI)
- `tests/`: Regression and contract tests

## Refactored Paths

The legacy `src/` and `brain/` trees have been eliminated. All strategic logic is now centralized in `modules/` or `modules/strategies/`.

## Runtime Artifact Policy

Generated runtime artifacts belong in ignored locations, not in the source tree:

- databases: `runtime/`
- logs: `logs/`
- generated reports/cache: `reports_cache/`, `runtime/`
- scratch/debug outputs: NEVER COMMIT.

## Point-in-time snapshot dates

Live scores and prices enter `fundamentals_pit` on the scan's observation
date (India time). `source_as_of_date` records the underlying information's
availability date, `report_date` its quarter end when supplied, and
`batch_id` identifies the scan. An explicitly dated historical import
retains its decision date subject to any later recorded capture time.

Current picks, primary historical snapshots, score history, factor penalties
and drift alerts commit together. Invalid dates and filing lag violations
reject the batch. The secondary PIT database receives a durable queued
batch after the primary commit; pending batches replay on the next scan
or startup. Historical lookup selects the latest eligible row per symbol.

To review legacy data, build an independent copy using the reconciliation
script. It keeps the original history and creates a candidate table and
an audit table containing the reason for each unresolved row.

```powershell
python ops/reconcile_pit_history.py runtime/stocks.db runtime/pit-review.db
```

## Historical portfolio evaluation

The quarterly portfolio engine freezes a selection at calendar quarter-end,
using the last eligible observation per symbol during that quarter and
historical NSE universe metadata. Every selected stock enters on the first
subsequent session within the entry tolerance and exits on the first session
on or after the holding-period target within the exit tolerance. Daily
adjusted closes and the configured benchmark use identical session dates.
Gross returns are only aggregated for fully priced portfolios. Partial
observations, missing benchmark prices and unelapsed horizons are recorded in
the report, including a skipped result when the minimum number of complete
quarters is unavailable.

Run from the application directory with a fixed evaluation date for replay.

```powershell
python -m backtest.portfolio_backtest --top-n 20 --months 6 --min-quarters 4 --as-of 2026-12-18
```

Use `--history-db runtime/phase1-reconciliation.db --history-table fundamentals_pit_reconciled`
to evaluate the separately reviewed candidate observations. The default
history report distinguishes legacy rows from validated scan batches.
The result is saved in `runtime/models/portfolio_backtest.json`.

The daily adjusted price refresh supports an explicit date and symbol list.
Incremental downloads resume per ticker. A changed overlapping adjusted close
triggers a complete ticker-history refresh to preserve the adjustment basis.
For example, backfill the benchmark without downloading the entire universe.

```powershell
python -m modules.data_layer.price_history --symbols "^NSEI" --start 2026-06-09
```

Monthly and walk-forward strategies use common closing sessions, signals
known before execution and complete consecutive return periods. The
walk-forward model excludes training labels that end at or after its test
execution session. Current-pick trailing performance is a retrospective
diagnostic.

## Scan workers and job status

Both `POST /api/scan` and `POST /api/rescan-universe` submit the full market
scan and return a task ID and status URL. Poll `GET /api/scan/{task_id}` to
track queued, running, finalizing, completed, partial or failed jobs.
Concurrent full-universe requests reuse the active job. The dashboard follows
the actual job and shows progress, persistence success or failure.

The default `TASK_BUS_MODE=asyncio` starts a bounded local consumer with the
FastAPI application. It runs blocking scans outside the API event loop with
four concurrent stock fetches by default. The job registry persists under
`runtime/worker_jobs.db` (override with `TASK_JOBS_DB`). A missed worker
heartbeat or queue/execution deadline marks abandoned jobs failed. Successful
stocks are committed together through the Phase 1 transaction, and previous
records for failed stocks remain available.

For distributed execution, start Redis and configure the API and Celery worker
with the same `TASK_BUS_MODE=celery`, `REDIS_URL`, stock database and job
registry. The stock database and job registry require a shared runtime volume
when the processes run in separate containers. From the application directory:

```powershell
celery -A worker.celery_app:app worker -Q screening,default,maintenance,ml --pool=solo --loglevel=INFO
```

The coordinator replaces itself with a Celery chord, releasing its worker slot.
Each stock reports one terminal outcome. The chord callback claims finalization
and saves the successful rows once. Exhausted stock retries appear as failures
in progress, and a failed chord or database commit marks the job failed.

Score cache entries contain the normalized symbol and regime, fingerprint of
the fetched input snapshot, observation day and scoring version (including
configuration and scoring source). Local execution uses a bounded in-memory
cache, and Celery uses Redis when available.

## Testing Policy

`pytest.ini` is the single source of truth for pytest behavior.

Current default goal:
- fast local test execution
- explicit markers for slow/live/integration cases
- no implicit doctest collection from text artifacts

Coverage and stricter gates should be increased as the critical modules are brought under stronger test control.
