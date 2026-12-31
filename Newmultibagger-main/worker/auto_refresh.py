"""Repair quarterly coverage and refresh momentum candidates using the tracked scanner."""

import asyncio
import os
import sys
import time
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

# Windows Task Scheduler launches pythonw without console streams.
if __name__ == "__main__" and sys.stdout is None:
    sys.stdout = sys.stderr = open(os.devnull, "w", encoding="utf-8")

from core.observability.logger import get_logger
from db.date_utils import strict_normalize_date
from modules.data_layer import data_freshness as freshness
from worker import jobs, task_bus

logger = get_logger("worker.auto_refresh")


def enabled() -> bool:
    return not os.getenv("SOVEREIGN_TESTING") and os.getenv("AUTO_REFRESH_ENABLED", "1").strip().lower() not in {
        "0", "off", "false", "no",
    }


def _setting(key: str, default: int) -> int:
    try:
        return int(os.getenv(key, str(default)))
    except ValueError:
        logger.warning("coverage.invalid_setting", key=key, default=default)
        return default


def interval_seconds() -> int:
    return 60 * max(5, _setting("AUTO_REFRESH_INTERVAL_MINUTES", 15))


def batch_size() -> int:
    return min(50, max(1, _setting("AUTO_REFRESH_BATCH_SIZE", 24)))


def due_symbols() -> list[str]:
    from modules.adapters.bhavcopy_history import _day_file

    # A morning scan uses yesterday's close. It must not monopolize today's
    # post-close slot. Failed provider requests retain the daily cooldown.
    now = time.time()
    try:
        published = min(_day_file(freshness._market_today()).stat().st_mtime, now)
    except OSError:
        published = None
    recent = jobs.coverage_attempts(now - 86400, new_close=published)
    return [symbol for symbol in freshness.refresh_candidates() if symbol not in recent]


def _poll_exchange_close() -> None:
    """Discover a new close even when every quarterly filing is up to date."""
    from modules.adapters.bhavcopy_history import _day_file, update_cache

    now = datetime.now(ZoneInfo("Asia/Kolkata"))
    if now.hour < 17 or _day_file(now.date()).exists():
        return
    try:
        update_cache(days=0, workers=1)
    except Exception as exc:
        logger.warning("coverage.close_unavailable", error=str(exc))


def verify_refresh(payload: dict) -> None:
    """Reject provider failures or regressions before the existing atomic write."""
    from modules.field_names import FIELD_MAPPING

    row = {FIELD_MAPPING.get(key, key): value for key, value in payload.items()}
    today = freshness._market_today()
    symbol = row["symbol"]
    if not row.get("quarter_end") or not row.get("as_of_date") or not row.get("data_source"):
        raise ValueError("Missing provider filing dates or source")
    if (str(row["data_source"]).strip().lower() in {"mock", "unknown", "fallback_failed", ""}
            or str(row.get("data_freshness", "")).lower().startswith("stale")):
        raise ValueError("Unverified provider")
    source = strict_normalize_date(row["as_of_date"])
    report = strict_normalize_date(row["quarter_end"])
    if report > source:
        raise ValueError(f"Report date {report} is after source {source}")
    if date.fromisoformat(report) < today - timedelta(days=135):
        raise ValueError(f"Quarter {report} outside 135-day window")
    candidate = freshness.assess_stock_freshness(row, reference_date=today)
    if not candidate.complete or candidate.status != freshness.FreshnessStatus.FRESH:
        raise ValueError(f"{candidate.reason} (source {source})")
    quote = date.fromisoformat(strict_normalize_date(row.get("last_price_date")))
    if not 0 <= (today - quote).days <= 7:
        raise ValueError("Price evidence outside 7-day window")
    with closing(freshness._get_stocks_connection()) as conn:
        old = freshness._read_active_records(conn, [symbol]).get(symbol)
    if old:
        existing = freshness.assess_stock_freshness(old, reference_date=today)
        if existing.complete and existing.source_date > source:
            raise ValueError("Waiting for a newer filing")
        if old.get("quarter_end") and str(old["quarter_end"])[:10] > report:
            raise ValueError("Older quarter than stored observation")
        if old.get("last_price_date") and str(old["last_price_date"])[:10] > quote.isoformat():
            raise ValueError("Older quote than stored observation")
        if existing.complete and existing.source_date == source:
            from modules.adapters.bhavcopy_history import market_returns

            if (str(old.get("last_price_date") or "")[:10] >= quote.isoformat()
                    or (old.get("quarter_end") and report != str(old["quarter_end"])[:10])
                    or row.get("price_history_source") != "nse_bhavcopy"):
                raise ValueError("Same filing needs a newer complete exchange quote")
            session, prices = market_returns(today)
            ticker = symbol.removesuffix(".NS")
            if (not symbol.endswith(".NS") or session != quote or ticker not in prices.index
                    or abs(float(row["price"]) - float(prices.at[ticker, "close"])) > 0.01):
                raise ValueError("Quote does not match the latest NSE session")


def run_coverage_batch(job_id: str):
    """Run in the local task thread or a single Celery screening slot."""
    from worker.scanning import run_full_scan_local

    try:
        targets = due_symbols()[:batch_size()]
        if not targets:
            empty = {"total": 0, "persisted": 0}
            jobs.finish_job(job_id, empty)
            return empty
        return run_full_scan_local(job_id, refresh_targets=targets)
    except Exception as exc:
        jobs.finish_job(job_id, error=str(exc) or type(exc).__name__)
        raise


async def enqueue_if_due() -> str | None:
    """Reservation in the jobs DB prevents duplicate batches across processes."""
    if not enabled():
        return None
    latest = await asyncio.to_thread(jobs.last_coverage_job)
    if latest and latest["status"] in jobs.ACTIVE_STATES:
        return latest["task_id"]
    if latest and datetime.fromisoformat(latest["created_at"]).timestamp() > time.time() - interval_seconds():
        return None
    await asyncio.to_thread(_poll_exchange_close)
    if not await asyncio.to_thread(due_symbols):
        return None
    if task_bus.get_mode() == "celery":
        from worker.tasks import refresh_coverage as run
    else:
        run = run_coverage_batch
    return await task_bus.dispatch(run, _kind="coverage", _pass_job_id=True, _task_options={"queue": "screening"})


def refresh_shortlist_close() -> None:
    """Advance the offline replay after a finalized NSE session, independently of filing gaps."""
    if not enabled() or os.getenv("SHORTLIST_AUTO_REPLAY", "1").lower() in {"0", "off", "false", "no"}:
        return
    from modules.adapters.bhavcopy_history import _day_file

    now = datetime.now(ZoneInfo("Asia/Kolkata"))
    day = now.date()
    if now.hour < 17 or not _day_file(day).is_file():
        return
    from app_routes.validation import _replay_lock, get_shortlist_validation
    from backtest.shortlist_replay import save_report
    from db import repository

    if not _replay_lock.acquire(blocking=False):
        return
    try:
        state = get_shortlist_validation()
        prior = state.report
        if not state.captures or not state.captures.with_peers or state.state == "unreadable":
            return
        if prior and prior.cutoff > day:
            return
        if state.state == "available" and prior and prior.last_benchmark_close == day:
            signals = prior.audit.ready_progress
            if signals is not None and not any(signal.latest_close_missing for signal in signals):
                return
        if not jobs.claim_shortlist_refresh():
            return
        cost = prior.cost_bps_per_side if prior else 10
        _, destination = save_report(Path(repository.DB_NAME), day, cost, refresh=True, require_session=True)
        logger.info("shortlist.close_saved", session=day.isoformat(), path=str(destination))
    finally:
        _replay_lock.release()


async def _track_close():
    try:
        await asyncio.to_thread(refresh_shortlist_close)
    except Exception as exc:
        # Evaluation coverage must not stop the screening queue.
        logger.warning("shortlist.close_failed", error=str(exc))


async def run_scheduler():
    await asyncio.sleep(20)
    while True:
        try:
            await enqueue_if_due()
        except Exception as exc:
            logger.warning("coverage.enqueue_failed", error=str(exc))
        await _track_close()
        await asyncio.sleep(interval_seconds())


def dashboard_status() -> dict:
    if not enabled():
        return {"enabled": False}
    last = jobs.last_coverage_job()
    details = {"enabled": True, "interval_minutes": interval_seconds() // 60, "batch_size": batch_size()}
    if last:
        progress = last["progress"]
        details.update(
            status=last["status"], total=progress["total"], processed=progress["processed"],
            saved=(last.get("result") or {}).get("persisted", 0),
            failed=progress["failed"], started_at=last["created_at"],
        )
    return details


async def _wait_for_job(task_id: str) -> dict:
    while True:
        job = await asyncio.to_thread(jobs.get_job, task_id)
        if not job:
            raise RuntimeError("Coverage job unavailable")
        if job["status"] not in jobs.ACTIVE_STATES:
            print(task_id, job["status"], job["result"], flush=True)
            return job
        await asyncio.sleep(3)


async def retry_pending():
    """Explicit operator retry. Visit each outstanding stock at most once, including cooled failures."""
    from worker.scanning import run_full_scan_local

    if task_bus.get_mode() != "asyncio":
        raise RuntimeError("Run the manual retry on a local scanner")
    started = time.time()
    pending = await asyncio.to_thread(freshness.refresh_candidates)
    while pending:
        active = set(await asyncio.to_thread(freshness.refresh_candidates))
        attempted = await asyncio.to_thread(jobs.coverage_attempts, started)
        pending = [symbol for symbol in pending if symbol in active and symbol not in attempted]
        if not pending:
            return
        batch = pending[:batch_size()]
        task_id = await task_bus.dispatch(
            run_full_scan_local, refresh_targets=batch, _kind="coverage", _manual=True, _pass_job_id=True,
        )
        job = await _wait_for_job(task_id)
        if job["kind"] != "coverage":
            raise RuntimeError("A full scan has priority. Retry after it finishes.")
        progress = job["progress"]
        if job["status"] == "failed" and (progress["processed"] != progress["total"] or progress["succeeded"]):
            raise RuntimeError(job["error"] or "Coverage batch interrupted")
        if not progress["processed"]:
            raise RuntimeError(job["error"] or "No refresh outcomes recorded")


async def run_once(*, retry: bool = False):
    """Run the scheduled batch or an explicit repair pass under the shared lock."""
    if not enabled():
        return
    async with task_bus.local_worker():
        if retry:
            return await retry_pending()
        try:
            task_id = await enqueue_if_due()
            if task_id:
                job = await _wait_for_job(task_id)
                if job["status"] == "failed":
                    raise RuntimeError(job["error"] or "Coverage job failed")
        finally:
            await _track_close()


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--retry-pending", action="store_true",
                        help="Recheck filing gaps and lagging momentum quotes once, including recent failures")
    asyncio.run(run_once(retry=parser.parse_args().retry_pending))
