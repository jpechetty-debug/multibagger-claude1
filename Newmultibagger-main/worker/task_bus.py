"""Dispatch tracked background work locally or through Celery."""

from __future__ import annotations

import asyncio
import inspect
import os
from collections.abc import Callable
from contextlib import asynccontextmanager
from uuid import uuid4

from core.observability.logger import get_logger
from worker import jobs

logger = get_logger("sovereign.task_bus")
_MODE = os.getenv("TASK_BUS_MODE", "asyncio").strip().lower()
_queue: asyncio.Queue | None = None
_consumer: asyncio.Task | None = None
_accepting = False
_running_id: str | None = None
_worker_id: str | None = None


class WorkerUnavailable(RuntimeError):
    pass


def get_mode() -> str:
    if _MODE not in {"asyncio", "celery"}:
        raise WorkerUnavailable(f"Unsupported task bus mode: {_MODE}")
    return _MODE


def _get_queue() -> asyncio.Queue:
    global _queue
    if _queue is None:
        _queue = asyncio.Queue(maxsize=max(1, int(os.getenv("LOCAL_TASK_QUEUE_SIZE", "32"))))
    return _queue


def _local_ready() -> bool:
    return (
        _accepting and _consumer is not None and not _consumer.done()
        and _consumer.get_loop() is asyncio.get_running_loop()
    )


def _dispatch_celery(fn, *args, _task_options=None, **kwargs):
    from worker.celery_app import app

    name = getattr(fn, "name", None) or fn.__name__
    result = app.send_task(name, args=args, kwargs=kwargs, **(_task_options or {}))
    return str(result.id)


async def dispatch(fn: Callable, *args, _task_options=None, _kind="task", _pass_job_id=False, _manual=False, **kwargs) -> str:
    """Reserve a job before publishing it; full scans share an active job."""
    mode = get_mode()
    if mode == "asyncio" and not _local_ready():
        raise WorkerUnavailable("Local task consumer is unavailable")
    task_id = f"async-{uuid4().hex}" if mode == "asyncio" else uuid4().hex
    name = getattr(fn, "name", None) or fn.__name__
    task_id, created = await asyncio.to_thread(
        jobs.create_job, task_id, name, mode, _kind, _worker_id if mode == "asyncio" else None, manual=_manual,
    )
    if not created:
        if _kind == "scan":
            active = await asyncio.to_thread(jobs.get_job, task_id)
            if active and active["kind"] == "coverage":
                raise WorkerUnavailable("An automatic coverage batch is active. Retry after it finishes.")
        return task_id
    if _pass_job_id:
        kwargs["job_id"] = task_id
    try:
        if mode == "asyncio":
            if not _local_ready():
                raise WorkerUnavailable("Local task consumer stopped")
            _get_queue().put_nowait((task_id, fn, args, kwargs))
        else:
            options = {**(_task_options or {}), "task_id": task_id, "retry": False}
            options["headers"] = {**(options.get("headers") or {}), "sovereign_job_kind": _kind}
            await asyncio.to_thread(_dispatch_celery, fn, *args, _task_options=options, **kwargs)
    except Exception as exc:
        await asyncio.to_thread(jobs.finish_job, task_id, error=str(exc) or type(exc).__name__)
        raise WorkerUnavailable("Background task could not be queued") from exc
    logger.info("task.enqueued", task_id=task_id, task=name, mode=mode)
    return task_id


async def run_dev_worker(*, max_tasks: int = 0) -> None:
    """Consume one job at a time, keeping blocking work off the API event loop."""
    global _consumer, _accepting, _running_id, _queue, _worker_id
    if _consumer is not None and not _consumer.done():
        raise RuntimeError("Local task consumer already running")
    _consumer = asyncio.current_task()
    _worker_id = uuid4().hex
    queue = _get_queue()
    processed = 0
    heartbeat_task = None
    try:
        await asyncio.to_thread(jobs.heartbeat, _worker_id)
        _accepting = True

        async def keep_alive(owner):
            while True:
                await asyncio.sleep(5)
                try:
                    await asyncio.to_thread(jobs.heartbeat, owner)
                except Exception as exc:
                    logger.warning("task.heartbeat_failed", error=str(exc))

        heartbeat_task = asyncio.create_task(keep_alive(_worker_id))
        while _accepting:
            task_id, fn, args, kwargs = await queue.get()
            _running_id = task_id
            try:
                if not await asyncio.to_thread(jobs.start_job, task_id):
                    processed += 1
                    if max_tasks and processed >= max_tasks:
                        break
                    continue
                if inspect.iscoroutinefunction(fn):
                    result = await fn(*args, **kwargs)
                else:
                    result = await asyncio.to_thread(fn, *args, **kwargs)
                    if inspect.isawaitable(result):
                        result = await result
                if isinstance(result, dict) and (result.get("error") or result.get("status") == "error"):
                    await asyncio.to_thread(jobs.finish_job, task_id, error=str(result.get("error") or result.get("message") or "Task failed"))
                else:
                    await asyncio.to_thread(jobs.finish_job, task_id, result)
                logger.info("task.finished", task_id=task_id)
            except asyncio.CancelledError:
                await asyncio.to_thread(jobs.finish_job, task_id, error="Local worker shut down")
                raise
            except Exception as exc:
                await asyncio.to_thread(jobs.finish_job, task_id, error=str(exc) or type(exc).__name__)
                logger.error("task.failed", task_id=task_id, error=str(exc))
            finally:
                _running_id = None
                queue.task_done()
            processed += 1
            if max_tasks and processed >= max_tasks:
                break
    finally:
        _accepting = False
        if heartbeat_task:
            heartbeat_task.cancel()
            try:
                await heartbeat_task
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                logger.warning("task.heartbeat_failed", error=str(exc))
        while not queue.empty():
            pending_id, *_ = queue.get_nowait()
            await asyncio.to_thread(jobs.finish_job, pending_id, error="Local worker stopped before execution")
            queue.task_done()
        _consumer = None
        _queue = None
        _worker_id = None


@asynccontextmanager
async def local_worker():
    """Start and stop the in-process consumer with the web application."""
    global _accepting
    if get_mode() != "asyncio":
        yield
        return
    worker = asyncio.create_task(run_dev_worker())
    while not _local_ready() and not worker.done():
        await asyncio.sleep(0.01)
    if not _local_ready():
        await worker
        raise WorkerUnavailable("Local task consumer failed to start")
    try:
        yield
    finally:
        _accepting = False
        # An active scan may be in its short atomic persistence operation.
        # Wait for that commit; otherwise cancel queued/running work.
        active_id = _running_id
        if active_id:
            await asyncio.to_thread(jobs.cancel_job, active_id, "Local worker shut down")
        active = await asyncio.to_thread(jobs.get_job, active_id) if active_id else None
        if not active or active["status"] != "finalizing":
            worker.cancel()
        try:
            await worker
        except asyncio.CancelledError:
            pass


def get_bus_status() -> dict:
    return {
        "mode": get_mode(),
        "queue_depth": _queue.qsize() if _queue is not None else 0,
        "consumer_running": (_accepting and _consumer is not None and not _consumer.done())
        if get_mode() == "asyncio" else None,
    }
