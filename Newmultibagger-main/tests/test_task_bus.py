import asyncio
import threading
import time
from unittest.mock import patch

import pytest

from worker import jobs, task_bus


@pytest.fixture(autouse=True)
def isolated_jobs(tmp_path, monkeypatch):
    monkeypatch.setenv("TASK_JOBS_DB", str(tmp_path / "worker_jobs.db"))
    monkeypatch.setattr(task_bus, "_MODE", "asyncio")


async def wait_for_terminal(task_id, timeout=5):
    async def poll():
        while True:
            job = await asyncio.to_thread(jobs.get_job, task_id)
            if job and job["status"] not in jobs.ACTIVE_STATES:
                return job
            await asyncio.sleep(0.01)
    return await asyncio.wait_for(poll(), timeout)


@pytest.mark.asyncio
async def test_dispatch_asyncio_unique_ids_and_results():
    async def add(x, y):
        return x + y

    def multiply(x, y):
        return x * y

    async with task_bus.local_worker():
        assert task_bus.get_bus_status()["consumer_running"]
        first = await task_bus.dispatch(add, 1, 2)
        second = await task_bus.dispatch(add, 1, 2)
        third = await task_bus.dispatch(multiply, 3, 4)
        assert first != second
        assert first.startswith("async-")
        assert (await wait_for_terminal(first))["result"] == 3
        assert (await wait_for_terminal(second))["result"] == 3
        assert (await wait_for_terminal(third))["result"] == 12
    assert not task_bus.get_bus_status()["consumer_running"]


@pytest.mark.asyncio
async def test_dispatch_rejects_missing_local_consumer():
    with pytest.raises(task_bus.WorkerUnavailable, match="consumer"):
        await task_bus.dispatch(lambda: None)


@pytest.mark.asyncio
async def test_local_sync_job_does_not_block_event_loop():
    started = threading.Event()
    release = threading.Event()

    def work():
        started.set()
        release.wait(timeout=5)
        return "finished"

    async with task_bus.local_worker():
        task_id = await task_bus.dispatch(work)
        assert await asyncio.to_thread(started.wait, 2)
        assert (await asyncio.to_thread(jobs.get_job, task_id))["status"] == "running"
        release.set()
        assert (await wait_for_terminal(task_id))["result"] == "finished"


@pytest.mark.asyncio
async def test_local_job_failure_and_shutdown():
    async def fail():
        raise RuntimeError("test failure")

    async def slow():
        await asyncio.sleep(30)

    async with task_bus.local_worker():
        failed = await task_bus.dispatch(fail)
        assert (await wait_for_terminal(failed))["status"] == "failed"
        active = await task_bus.dispatch(slow)
        pending = await task_bus.dispatch(slow)
        await asyncio.sleep(0.05)
    assert jobs.get_job(active)["status"] == "failed"
    assert jobs.get_job(pending)["status"] == "failed"


@pytest.mark.asyncio
async def test_dispatch_celery_mode_records_id_and_queue(monkeypatch):
    monkeypatch.setattr(task_bus, "_MODE", "celery")
    def dummy(x, y):
        return x + y

    with patch("worker.task_bus._dispatch_celery") as published:
        task_id = await task_bus.dispatch(dummy, 10, 20, _task_options={"queue": "screening"})
        published.assert_called_once_with(
            dummy, 10, 20, _task_options={"queue": "screening", "task_id": task_id, "retry": False,
                                         "headers": {"sovereign_job_kind": "task"}}
        )
        assert jobs.get_job(task_id)["status"] == "queued"
        assert jobs.get_job(task_id)["mode"] == "celery"


@pytest.mark.asyncio
async def test_broker_publication_failure_is_reported(monkeypatch):
    monkeypatch.setattr(task_bus, "_MODE", "celery")
    published = []

    def fail(fn, *args, _task_options, **kwargs):
        published.append(_task_options["task_id"])
        raise ConnectionError("broker offline")

    monkeypatch.setattr(task_bus, "_dispatch_celery", fail)
    with pytest.raises(task_bus.WorkerUnavailable):
        await task_bus.dispatch(lambda: None)
    assert jobs.get_job(published[0])["status"] == "failed"


def test_abandoned_local_job_expires(monkeypatch):
    monkeypatch.setenv("LOCAL_WORKER_HEARTBEAT_TIMEOUT_SECONDS", "10")
    jobs.heartbeat("old-worker")
    jobs.create_job("abandoned", "scan", "asyncio", "scan", "old-worker")
    jobs.start_job("abandoned")
    with patch("worker.jobs.time.time", return_value=time.time() + 20):
        assert jobs.get_job("abandoned")["status"] == "failed"
        assert jobs.create_job("replacement", "scan", "asyncio", "scan")[1]


def test_queued_celery_scan_with_no_consumer_expires(monkeypatch):
    monkeypatch.setenv("JOB_QUEUE_TIMEOUT_SECONDS", "1")
    jobs.create_job("unclaimed", "scan", "celery", "scan")
    with patch("worker.jobs.time.time", return_value=time.time() + 2):
        job = jobs.get_job("unclaimed")
        assert job["status"] == "failed"
        assert "No worker started" in job["error"]
        assert jobs.create_job("replacement", "scan", "celery", "scan")[1]
