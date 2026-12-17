from celery import Celery
from celery.schedules import crontab

from app.core.config import get_settings
from app.core.log_setup import setup_logging

settings = get_settings()
setup_logging()

celery_app = Celery(
    "netauto",
    broker=settings.redis_url,
    backend=settings.redis_url,
    include=["app.workers.tasks"],
)

celery_app.conf.update(
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    timezone=settings.timezone,
    enable_utc=True,
    task_track_started=True,
    task_time_limit=3600,
    task_soft_time_limit=3300,
    worker_max_tasks_per_child=200,
    broker_connection_retry_on_startup=True,
    beat_schedule={
        "check-scheduled-tasks-every-minute": {
            "task": "scheduled_tasks.check",
            "schedule": crontab(minute="*"),
        },
        "cleanup-logs-hourly": {
            "task": "logs.cleanup",
            "schedule": crontab(minute=20),
        },
    },
)
