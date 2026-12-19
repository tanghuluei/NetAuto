from datetime import timedelta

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
    # 不设置任务级总超时（task_time_limit / task_soft_time_limit），
    # 长耗时批量任务允许跑完；单设备连接/命令超时由 device.*_timeout 配置兜底。
    worker_max_tasks_per_child=200,
    broker_connection_retry_on_startup=True,
    beat_schedule={
        # Beat 心跳：每 10 秒投递一次，供后端监控线程判断 Beat 是否存活
        "beat-heartbeat": {
            "task": "beat.heartbeat",
            "schedule": timedelta(seconds=10),
        },
        "check-scheduled-tasks-every-minute": {
            "task": "scheduled_tasks.check",
            "schedule": crontab(minute="*"),
        },
        "check-ldap-sync-every-minute": {
            "task": "ldap_sync.check",
            "schedule": crontab(minute="*"),
        },
        "cleanup-logs-hourly": {
            "task": "logs.cleanup",
            "schedule": crontab(minute=20),
        },
    },
)
