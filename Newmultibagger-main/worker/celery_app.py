"""Celery application configuration for Sovereign."""

import os
from celery import Celery, signals
from kombu import Queue

REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")

app = Celery("sovereign", broker=REDIS_URL, backend=REDIS_URL, include=["worker.tasks"])

app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="Asia/Kolkata",
    enable_utc=True,
    task_default_queue="default",
    task_queues=[Queue(name) for name in ("default", "screening", "maintenance", "ml")],
    task_track_started=True,
    task_allow_error_cb_on_chord_header=True,
    result_expires=86400,
    task_publish_retry=False,
    broker_connection_timeout=3,
    broker_connection_retry_on_startup=True,
    broker_transport_options={"socket_connect_timeout": 3, "socket_timeout": 3},
    redis_socket_connect_timeout=3,
    redis_socket_timeout=3,
    result_backend_transport_options={"retry_policy": {"max_retries": 1, "interval_start": 0}},
    task_routes={
        "worker.tasks.run_full_scan": {"queue": "screening"},
        "worker.tasks.scan_single_stock": {"queue": "screening"},
        "worker.tasks.finalize_full_scan": {"queue": "screening"},
        "worker.tasks.fail_full_scan": {"queue": "screening"},
        "worker.tasks.check_factor_data_freshness": {"queue": "maintenance"},
        "worker.tasks.retrain_xgboost": {"queue": "ml"},
        "worker.tasks.batch_ml_inference": {"queue": "ml"},
        "worker.tasks.*": {"queue": "default"},
    },
    beat_schedule={
        "factor-freshness-check": {
            "task": "worker.tasks.check_factor_data_freshness",
            "schedule": 86400.0,  # daily
            "options": {"queue": "maintenance"},
        },
    },
)


@signals.task_prerun.connect
def _tracked_task_started(task_id=None, task=None, **kwargs):
    if not task_id or task is None or (task.request.headers or {}).get("sovereign_job_kind") != "task":
        return
    from worker.jobs import start_job

    start_job(task_id)


@signals.task_postrun.connect
def _tracked_task_finished(task_id=None, task=None, retval=None, state=None, **kwargs):
    if not task_id or task is None or (task.request.headers or {}).get("sovereign_job_kind") != "task":
        return
    from worker.jobs import finish_job

    if state == "FAILURE":
        finish_job(task_id, error=str(retval) or "Task failed")
    elif state == "SUCCESS":
        if isinstance(retval, dict) and (retval.get("error") or retval.get("status") == "error"):
            finish_job(task_id, error=str(retval.get("error") or retval.get("message") or "Task failed"))
        else:
            finish_job(task_id, retval)
