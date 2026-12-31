"""Persistent job status shared by web and scan workers on the runtime volume."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

_DEFAULT_DB = Path(__file__).resolve().parents[1] / "runtime" / "worker_jobs.db"
ACTIVE_STATES = ("queued", "running", "finalizing")


@contextmanager
def _connection():
    path = Path(os.getenv("TASK_JOBS_DB", str(_DEFAULT_DB)))
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        with conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS jobs (
                    task_id TEXT PRIMARY KEY, name TEXT NOT NULL, mode TEXT NOT NULL,
                    kind TEXT NOT NULL, status TEXT NOT NULL, created_at REAL NOT NULL,
                    updated_at REAL NOT NULL, started_at REAL, finished_at REAL,
                    total INTEGER, regime TEXT, result TEXT, error TEXT, owner TEXT
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS job_items (
                    task_id TEXT NOT NULL, symbol TEXT NOT NULL,
                    successful INTEGER NOT NULL, error TEXT,
                    PRIMARY KEY (task_id, symbol)
                )
            """)
            if "owner" not in {row[1] for row in conn.execute("PRAGMA table_info(jobs)")}:
                conn.execute("ALTER TABLE jobs ADD COLUMN owner TEXT")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS local_workers (
                    owner TEXT PRIMARY KEY, heartbeat REAL NOT NULL
                )
            """)
            yield conn
    finally:
        conn.close()


def _expire(conn):
    now = time.time()
    queued_timeout = max(1, int(os.getenv("JOB_QUEUE_TIMEOUT_SECONDS", "600")))
    running_timeout = max(1, int(os.getenv("JOB_RUNNING_TIMEOUT_SECONDS", "10800")))
    heartbeat_timeout = max(10, int(os.getenv("LOCAL_WORKER_HEARTBEAT_TIMEOUT_SECONDS", "60")))
    conn.execute("""
        UPDATE jobs SET status='failed', error='Local worker heartbeat expired',
                        finished_at=?, updated_at=?
        WHERE mode='asyncio' AND owner IS NOT NULL
          AND status IN ('queued','running','finalizing')
          AND NOT EXISTS (
              SELECT 1 FROM local_workers w WHERE w.owner=jobs.owner AND w.heartbeat>=?
          )
    """, (now, now, now - heartbeat_timeout))
    conn.execute("""
        UPDATE jobs SET status='failed', error='No worker started the job before the queue deadline',
                        finished_at=?, updated_at=?
        WHERE status='queued' AND updated_at < ?
    """, (now, now, now - queued_timeout))
    conn.execute("""
        UPDATE jobs SET status='failed', error='Worker stopped reporting progress before the job deadline',
                        finished_at=?, updated_at=?
        WHERE status IN ('running', 'finalizing') AND updated_at < ?
    """, (now, now, now - running_timeout))


def heartbeat(owner: str):
    with _connection() as conn:
        conn.execute("""
            INSERT INTO local_workers VALUES (?, ?)
            ON CONFLICT(owner) DO UPDATE SET heartbeat=excluded.heartbeat
        """, (owner, time.time()))


def create_job(task_id: str, name: str, mode: str, kind: str = "task",
               owner: str | None = None, *, manual: bool = False) -> tuple[str, bool]:
    """Reserve one ID, coalescing concurrent full-universe scan requests."""
    with _connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _expire(conn)
        if kind == "coverage" and not manual:
            from worker.auto_refresh import interval_seconds

            recent = conn.execute("""
                SELECT task_id FROM jobs WHERE kind='coverage' AND created_at > ?
                ORDER BY created_at DESC LIMIT 1
            """, (time.time() - interval_seconds(),)).fetchone()
            if recent:
                return recent["task_id"], False
        if kind in {"coverage", "scan"}:
            existing = conn.execute("""
                SELECT task_id FROM jobs WHERE kind IN ('scan','coverage')
                AND status IN ('queued','running','finalizing') ORDER BY created_at LIMIT 1
            """).fetchone()
            if existing:
                return existing["task_id"], False
        now = time.time()
        conn.execute("""
            INSERT INTO jobs(task_id,name,mode,kind,status,created_at,updated_at,owner)
            VALUES (?, ?, ?, ?, 'queued', ?, ?, ?)
        """, (task_id, name, mode, kind, now, now, owner))
    return task_id, True


def start_job(task_id: str) -> bool:
    with _connection() as conn:
        _expire(conn)
        now = time.time()
        return bool(conn.execute("""
            UPDATE jobs SET status='running', started_at=?, updated_at=?
            WHERE task_id=? AND status='queued'
        """, (now, now, task_id)).rowcount)


def set_scan_plan(task_id: str, total: int, regime: str):
    with _connection() as conn:
        conn.execute("""
            UPDATE jobs SET total=?, regime=?, updated_at=?
            WHERE task_id=? AND status='running'
        """, (total, regime, time.time(), task_id))


def record_item(task_id: str, symbol: str, error: str | None = None):
    """One terminal outcome per symbol, even if a worker redelivers a task."""
    with _connection() as conn:
        changed = conn.execute("""
            UPDATE jobs SET updated_at=? WHERE task_id=? AND status='running'
        """, (time.time(), task_id)).rowcount
        if changed:
            conn.execute("""
                INSERT INTO job_items VALUES (?, ?, ?, ?)
                ON CONFLICT(task_id,symbol) DO UPDATE
                    SET successful=excluded.successful, error=excluded.error
            """, (task_id, symbol, int(error is None), str(error)[:300] if error else None))


def claim_finalization(task_id: str) -> bool:
    with _connection() as conn:
        _expire(conn)
        return bool(conn.execute("""
            UPDATE jobs SET status='finalizing', updated_at=?
            WHERE task_id=? AND status='running'
        """, (time.time(), task_id)).rowcount)


def finish_job(task_id: str, result=None, *, error: str | None = None, partial: bool = False):
    status = "failed" if error is not None else "partial" if partial else "completed"
    now = time.time()
    with _connection() as conn:
        conn.execute("""
            UPDATE jobs SET status=?, result=?, error=?, updated_at=?, finished_at=?
            WHERE task_id=? AND status IN ('queued','running','finalizing')
        """, (status, json.dumps(result, default=str) if result is not None else None,
              str(error)[:500] if error is not None else None, now, now, task_id))


def cancel_job(task_id: str, reason: str) -> bool:
    """Cancel work that has not entered the atomic persistence stage."""
    now = time.time()
    with _connection() as conn:
        return bool(conn.execute("""
            UPDATE jobs SET status='failed', error=?, finished_at=?, updated_at=?
            WHERE task_id=? AND status IN ('queued','running')
        """, (reason, now, now, task_id)).rowcount)


def _iso(timestamp):
    return datetime.fromtimestamp(timestamp, UTC).isoformat() if timestamp is not None else None


def get_job(task_id: str) -> dict | None:
    with _connection() as conn:
        _expire(conn)
        row = conn.execute("SELECT * FROM jobs WHERE task_id=?", (task_id,)).fetchone()
        if row is None:
            return None
        counts = conn.execute("""
            SELECT COUNT(*), COALESCE(SUM(successful),0) FROM job_items WHERE task_id=?
        """, (task_id,)).fetchone()
        failures = conn.execute("""
            SELECT symbol, error FROM job_items WHERE task_id=? AND successful=0
            ORDER BY symbol LIMIT 20
        """, (task_id,)).fetchall()
    job = dict(row)
    job.pop("owner", None)
    for field in ("created_at", "updated_at", "started_at", "finished_at"):
        job[field] = _iso(job[field])
    job["result"] = json.loads(job["result"]) if job["result"] else None
    job["progress"] = {
        "total": job.pop("total"), "processed": counts[0], "succeeded": counts[1],
        "failed": counts[0] - counts[1], "sample_failures": [dict(r) for r in failures],
    }
    return job


def latest_scan_job() -> dict | None:
    """Expose the latest tracked scan to the freshness dashboard."""
    if not Path(os.getenv("TASK_JOBS_DB", str(_DEFAULT_DB))).is_file():
        return None
    with _connection() as conn:
        row = conn.execute(
            "SELECT task_id FROM jobs WHERE kind='scan' ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
    return get_job(row["task_id"]) if row else None


def coverage_attempts(since: float, *, new_close: float | None = None) -> set[str]:
    """Cool failed requests for the full interval. A new close supersedes earlier successes."""
    with _connection() as conn:
        return {r[0] for r in conn.execute("""
            SELECT item.symbol FROM job_items item JOIN jobs j ON j.task_id=item.task_id
            WHERE j.kind='coverage' AND j.created_at >= ?
              AND (item.successful=0 OR j.status IN ('completed','partial'))
            GROUP BY item.symbol
            HAVING MAX(j.created_at) >= ?
                OR COALESCE(MAX(CASE WHEN item.successful=0 THEN j.created_at END), -1)
                   >= COALESCE(MAX(CASE WHEN item.successful=1 THEN j.created_at END), -1)
        """, (since, since if new_close is None else new_close))}


def claim_shortlist_refresh(*, cooldown: int = 1800) -> bool:
    """Throttle automatic price downloads across API processes and scheduled workers."""
    with _connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("CREATE TABLE IF NOT EXISTS replay_refresh (id INTEGER PRIMARY KEY, attempted REAL NOT NULL)")
        now = time.time()
        reserved = conn.execute("""
            INSERT INTO replay_refresh(id, attempted) VALUES(1, ?)
            ON CONFLICT(id) DO UPDATE SET attempted=excluded.attempted
            WHERE replay_refresh.attempted <= ?
        """, (now, now - cooldown))
        return reserved.rowcount == 1


def last_coverage_job() -> dict | None:
    if not Path(os.getenv("TASK_JOBS_DB", str(_DEFAULT_DB))).is_file():
        return None
    with _connection() as conn:
        row = conn.execute("SELECT task_id FROM jobs WHERE kind='coverage' ORDER BY created_at DESC LIMIT 1").fetchone()
    return get_job(row["task_id"]) if row else None
