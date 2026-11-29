"""
AgentBruce — Celery Application Configuration

Initializes the Celery distributed task queue using Redis as both
the message broker and result backend.  Task modules are auto-
discovered so new workers only need to be added under `app.workers`.

Usage (worker process):
    celery -A app.core.celery_app worker --loglevel=info -Q evidence
"""

from __future__ import annotations

import os

from celery import Celery

# ---------------------------------------------------------------------------
# Read broker URL from Settings (same REDIS_URL used by the async client).
# ---------------------------------------------------------------------------
from app.core.config import get_settings

settings = get_settings()
_REDIS_URL: str = settings.REDIS_URL
# When run outside the docker network (local dev), fall back to the host port.
if "redis://redis:6379" in _REDIS_URL or "@redis:" in _REDIS_URL:
    _REDIS_URL = _REDIS_URL.replace("redis://redis:6379", "redis://localhost:6381").replace("@redis:", "@localhost:6381")

celery_app = Celery("agentbruce")

celery_app.conf.update(
    # Transport
    broker_url=_REDIS_URL,
    result_backend=_REDIS_URL,

    # Serialization — JSON-only for forensic auditability
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],

    # Timezone
    timezone="UTC",
    enable_utc=True,

    # Task routing — isolate evidence processing on its own queue
    task_routes={
        "route_evidence": {"queue": "evidence"},
    },

    # Low-latency task delivery: grab one task at a time so the next
    # task starts as soon as the current one finishes, and ack late so
    # a killed worker doesn't lose a task.
    worker_prefetch_multiplier=1,
    task_acks_late=True,
    task_reject_on_worker_lost=True,
)

celery_app.autodiscover_tasks(["app.workers"])