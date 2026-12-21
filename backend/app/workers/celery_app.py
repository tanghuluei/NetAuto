from datetime import timedelta

from celery import Celery
from celery.schedules import crontab
from celery.signals import after_setup_logger, after_setup_task_logger

from app.core.celery_heartbeat_log import install_celery_heartbeat_log_filter
from app.core.config import get_settings
from app.core.log_setup import setup_logging

settings = get_settings()
setup_logging()
# 过滤 beat.heartbeat 心跳任务逐条日志（由 task_runner 累计后每小时汇总输出）
install_celery_heartbeat_log_filter()


def _reinstall_heartbeat_log_filter(**_kwargs: object) -> None:
    """Celery CLI 完成日志配置后再次确保心跳日志过滤器存在（幂等）。"""
    install_celery_heartbeat_log_filter()


after_setup_logger.connect(_reinstall_heartbeat_log_filter, weak=False)
after_setup_task_logger.connect(_reinstall_heartbeat_log_filter, weak=False)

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
    # 任务执行状态由业务表维护，当前没有调用方读取 Celery 执行结果；
    # 忽略结果并限制结果过期时间，避免 Redis 持续堆积 celery-task-meta-* 键。
    task_ignore_result=True,
    result_expires=3600,
    # 不设置任务级总超时（task_time_limit / task_soft_time_limit），
    # 长耗时批量任务允许跑完；单设备连接/命令超时由 device.*_timeout 配置兜底。
    worker_max_tasks_per_child=200,
    # 每个 worker 进程一次只预取一个任务，避免大量长任务堆积在同一进程内存中
    worker_prefetch_multiplier=1,
    # Redis 可见性超时放宽到 6 小时，长耗时批量任务不会因超时被重复投递
    broker_transport_options={"visibility_timeout": 6 * 3600},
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
        "cleanup-logs-hourly": {
            "task": "logs.cleanup",
            "schedule": crontab(minute=20),
        },
    },
)
