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

## ML validation across holding periods

Run `python -m ops.validate_ml_coverage --as-of 2026-12-29` to replay the verified
feature file at a completed session. Add `--prices runtime/ml-validation/phase18-adjusted.parquet`
to use a separate adjusted price panel with symbol, date and close columns.
Each replay uses one adjusted price source throughout. NSE equity closes require
a positive-volume exchange print on the same date. The stock entry and exit sessions
determine both Nifty 50 prices. Missing or conflicting benchmark closes are
reported separately. The three, six and twelve month runs keep the model's
quarterly training minimum and exclude overlapping training labels. The session
audit and horizon report are written alongside the verified features.

## Shortlist forward validation

Run `python -m backtest.shortlist_replay --refresh` from the application directory to download
adjusted closes for evaluated stocks and the Nifty 50. Run `python -m backtest.shortlist_replay`
offline using the evaluation cache or the stored price history. The report and cache are
`runtime/models/shortlist_replay.json` and `runtime/models/shortlist_closes.csv`.
Use `--as-of YYYY-MM-DD` to set a historical cutoff. The default `--cost-bps 10` charges
0.10% per side on stock returns.

Live scans capture the latest daily observation per refreshed symbol and the end-of-scan sector
universe in the same transaction. Replay uses original source ages and archived NSE prices through
each capture date. Historical imports and legacy observations lack a live screen version.
The `score_only` diagnostic tests the ten highest scores on dates with at least 1,000
same-day scores and at least one positive score. An all-zero scan cannot rank stocks.
The `ready` results measure the complete screen. The paired risk comparison uses dates with complete
before-and-after cohorts and counts separately the dates when the risk filter rejected every pick.

The assumed entry is the next NSE session close. Compare adjusted closing returns at 63, 126 and
252 sessions against the Nifty on the same dates. Missing entry or exit prices invalidate the whole
date for that screen and horizon. Pending windows carry no return. Cohorts overlap and can repeat
stocks. Averages describe equally weighted capture dates. The risk scenario is an entry filter,
with fixed-horizon exits throughout the replay.

### Dashboard performance panel

Open **Shortlist performance** on the shortlist or screener. **Reload report** reads the
saved aggregates and checks scan coverage. **Replay saved scans** runs the comparison
offline using the saved costs and cached prices. Use the CLI refresh above for new prices.
The panel marks reports that predate new evidence and shows missing price dates separately
from pending holding periods. The WATCH breakdown counts individual observations across
replayed dates. The same symbol may occur on more than one date.

Authenticated clients can read `GET /api/validation/shortlist` or run a local replay via
`POST /api/validation/shortlist/replay`. Both endpoints include the screening histories
and aggregate results. The local JSON also includes the individual return calculations.

### READY tracking

Open **READY tracker** under **READY shortlist**. Each saved symbol and decision date
uses the next NSE trading session as its entry date. A missing stock or Nifty 50 entry
close stays on that date. **Since entry** shows adjusted prices through the latest
eligible NSE session while the 252-session period is open. The entry day establishes
the baseline. Subsequent comparisons require both prices on both dates and use the
same two-sided trading costs as the fixed exits. Missing closes stay visible on their
expected dates. Only completed 63-, 126- and 252-session observations enter performance
averages. Daily drawdown and the first close at or below
the captured stop require continuous adjusted stock closes. The stop comparison also
requires a same-day decision quote. A breach leaves the fixed holding periods intact.

The coverage worker checks for the current NSE archive after 17:00 IST, including on
days with no filing repairs. It refreshes adjusted prices with the saved trading costs.
The worker retries delayed downloads at most once every 30 minutes across processes.
A late benchmark or lost historical closes leave the previous files in place.
Set `SHORTLIST_AUTO_REPLAY=0` to disable scheduled downloads.

### WATCH tracking

In **Shortlist performance** select **READY shortlist** and open **WATCH tracker**.
The replay starts a history on the first WATCH observation for each symbol. It compares
the latest two saved observations and keeps the first READY date through later downgrades.
Partial scans leave skipped symbols at their prior observation. Same-day rescans use the
last saved snapshot, and repeated closing dates count once per ticker. Historical status
changes are distinct from completed benchmark comparisons.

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


## Automatic coverage refresh

The API checks for gaps 20 seconds after startup and every 15 minutes while running.
The worker uses the active scan universe and the same quarterly evidence checks as the
System Data Intelligence badge. It interleaves expired, incomplete, missing and stale
records, up to 24 symbols at a time. It bypasses the fundamental response cache and
keeps concurrency at two or fewer. Failed requests cool down for 24 hours.
A successful morning scan can run again when the day's official close arrives.
The scheduler skips stocks with a quote matching or exceeding that session date.
If a worker exits before committing, its unsaved successes stay eligible.

The scheduler also checks the NSE closing archive after 17:00 IST. For fresh NSE
records scoring at least 65 it queues lagging quotes when either the previous
scan or the latest market file passes the 3- and 6-month momentum thresholds.
This includes former leaders that lost momentum. A repeat filing requires a
newer, complete exchange series and a closing price matching the latest market
session. The financial source date still controls filing age. These jobs share
the coverage lock, batch size and retry cooldown.

Within WATCH, candidates with verified screen and earnings evidence come
first. The dashboard lists the outstanding groups of checks for each candidate.
READY still requires all screen, earnings, entry, leadership and risk checks.
Recheck the coverage counts after each batch. The saved count measures accepted writes.

A single SQLite reservation coordinates local and Celery workers with manual scans.
Celery uses the screening queue with the same shared runtime volume. Run
`python -m worker.auto_refresh` for a tracked single batch under the same limits.
Set `AUTO_REFRESH_ENABLED=0` to disable scheduling. Tune `AUTO_REFRESH_BATCH_SIZE`
(1–50) and `AUTO_REFRESH_INTERVAL_MINUTES` (minimum 5) in the API and worker environments.
Restart running processes after changing these settings.

After a provider or ticker fix, run `python -m worker.auto_refresh --retry-pending`
from the project virtual environment for one local repair pass. It rechecks pending
symbols in bounded batches, including recent failures. The shared full scan lock
still applies. The regular scheduled command retains its interval and cooldown.

For a missing or outdated consolidated report, the scanner compares the standalone
statement and retains one complete reporting basis. Price repair can use at least 50
observed NSE sessions with a quote no older than seven days. Sparse records carry
the source `nse_bhavcopy_sparse` and fail the continuous-history entry checks.
Same-ISIN name changes apply only to live scanner symbols from their first session.
Historical symbols retain their original identifiers.

On this Windows installation, Task Scheduler runs the same command every 15 minutes
as `Multibagger-CoverageRefresh` while the user is signed in. The task uses the project
virtual environment and working directory. The shared cooldown also applies when the
API is open. Disable the task in Task Scheduler to stop background launches.
