"""The Celery application.

Run (from the project root, with Redis up):
    celery -A app.workers.celery_app worker -l info    # runs the jobs
    celery -A app.workers.celery_app beat -l info      # schedules them

Redis is only the job queue (broker). It never holds seat state: PostgreSQL does (ADR 001),
so if Redis, the worker or Beat is down, bookings stay correct; cleanup just waits.
"""

from celery import Celery

from app.core.config import get_settings

celery_app = Celery("bookr", broker=get_settings().redis_url, include=["app.workers.tasks"])

celery_app.conf.update(
    timezone="UTC",
    task_ignore_result=True,  # no result backend: the jobs' effects are in PostgreSQL
    broker_connection_retry_on_startup=True,
    beat_schedule={
        "expire-holds": {
            "task": "app.workers.tasks.expire_holds",
            "schedule": 60.0,  # seconds
            # A tick not started within 55 s is dropped, so if the worker was down, a
            # backlog of stale ticks doesn't all run at once when it comes back.
            "options": {"expires": 55},
        },
    },
)
