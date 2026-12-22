from datetime import timedelta

import logging
import os

from celery import Celery
from celery.schedules import crontab
from celery.signals import after_setup_logger, after_setup_task_logger

from app.core.celery_heartbeat_log import install_celery_heartbeat_log_filter
from app.core.config import get_settings
from app.core.log_setup import (
    build_log_formatter,
    build_service_file_handler,
    resolve_log_service,
    setup_logging,
    stdout_captured_to_log,
)
from app.core.runtime_status import CELERY_HEARTBEAT_INTERVAL_SECONDS

settings = get_settings()
# Celery CLI 启动参数包含 worker / beat，可据此自动识别服务；显式注入 NETAUTO_LOG_SERVICE 优先
CELERY_LOG_SERVICE = resolve_log_service()
setup_logging(service=CELERY_LOG_SERVICE)
# 过滤 beat.heartbeat 心跳任务逐条日志（由 task_runner 累计后每小时汇总输出）
install_celery_heartbeat_log_filter()


_SERVICE_FILE_HANDLER_FLAG = "_netauto_service_file_handler"


def _attach_service_and_filter(logger_obj: logging.Logger | None = None) -> None:
    """Celery 接管 root / task 日志器后确保心跳过滤器和当前服务文件处理器存在。

    Celery CLI 会重置 root 与 celery 相关日志器并接管日志输出；在本地看门狗捕获
    模式下保留控制台流由管道统一落盘，在 Docker 容器 / 手动启动时把当前服务文件
    处理器挂到根日志器及不向上传播的 Celery 子日志器（celery.task / 已挂载处理器
    的日志器），避免同一个 handler 同时挂到会向上传播的子日志器与 root 造成重复落盘。
    """
    install_celery_heartbeat_log_filter()
    if stdout_captured_to_log():
        return
    try:
        handler = build_service_file_handler(CELERY_LOG_SERVICE)
        handler.setFormatter(build_log_formatter())
    except Exception:  # noqa: BLE001 - 日志配置失败不能阻断 Celery 启动
        logging.getLogger(__name__).exception("构造 Celery 服务日志处理器失败")
        return
    root = logging.getLogger()
    target_loggers: list[logging.Logger] = []
    if logger_obj is not None:
        target_loggers.append(logger_obj)
    target_loggers.extend([root, logging.getLogger("celery.task")])
    # after_setup_task_logger 传入的 celery.task 使用 propagate=False；
    # 其他 Celery 子日志器若未向上传播也补挂；会传播到 root 的日志器不重复挂载。
    for name in ("celery.redirected", "celery.worker", "celery.beat", "celery.app.trace"):
        child = logging.getLogger(name)
        if child is not root and not child.propagate:
            target_loggers.append(child)
    attached: set[int] = set()
    for target in target_loggers:
        if id(target) in attached or target is None:
            continue
        # 非 root 且向上传播的日志器统一交给 root 的处理器落盘，避免重复
        if target is not root and target.propagate and logger_obj is not target:
            continue
        if any(
            getattr(existing, _SERVICE_FILE_HANDLER_FLAG, False)
            for existing in target.handlers
        ):
            attached.add(id(target))
            continue
        target.addHandler(handler)
        attached.add(id(target))
    # 若没有任何日志器挂载成功（极少数 Celery 版本差异），至少保证 root 有处理器
    if root not in target_loggers or id(root) not in attached:
        existing = [
            item
            for item in root.handlers
            if getattr(item, _SERVICE_FILE_HANDLER_FLAG, False)
        ]
        if not existing:
            root.addHandler(handler)


def _after_setup_logger(logger: logging.Logger | None = None, **_kwargs: object) -> None:
    """Celery 完成主日志器配置后补挂心跳过滤器与当前服务文件处理器（幂等）。"""
    _attach_service_and_filter(logger)


def _after_setup_task_logger(logger: logging.Logger | None = None, **_kwargs: object) -> None:
    """Celery 完成任务日志器配置后补挂心跳过滤器与当前服务文件处理器（幂等）。"""
    _attach_service_and_filter(logger)


after_setup_logger.connect(_after_setup_logger, weak=False)
after_setup_task_logger.connect(_after_setup_task_logger, weak=False)


# Windows 下 celery beat 使用 spawn 启动子进程，子进程导入本模块时没有命令行 worker/beat
# 信息；通过覆盖 beat 的 setup_logging 把启动前解析的服务名传给子进程，确保 Beat 写
# logs/backend.log/celery-beat/celery-beat.log。Windows 下本地子进程若被看门狗捕获，
# 父进程已注入 NETAUTO_LOG_SERVICE / NETAUTO_LOG_STDOUT_CAPTURED，环境变量会随 spawn 传递。
def _install_beat_service_log_env() -> None:
    """确保 Celery Beat 子进程继承正确服务名，并让 spawned 子进程补齐文件处理器。"""
    os.environ.setdefault("NETAUTO_LOG_SERVICE", CELERY_LOG_SERVICE)
    try:
        from celery.apps import beat as beat_module

        original_setup_logging = beat_module.Beat.setup_logging
        if getattr(original_setup_logging, "_netauto_patched", False):
            return

        def _patched_beat_setup_logging(self, colorize=None):  # type: ignore[no-untyped-def]
            os.environ.setdefault("NETAUTO_LOG_SERVICE", CELERY_LOG_SERVICE)
            result = original_setup_logging(self, colorize=colorize)
            _attach_service_and_filter(logging.getLogger())
            return result

        setattr(_patched_beat_setup_logging, "_netauto_patched", True)
        beat_module.Beat.setup_logging = _patched_beat_setup_logging
    except Exception:  # noqa: BLE001 - 极端环境下不影响 Celery 主流程
        logging.getLogger(__name__).debug("安装 Celery Beat 日志服务名补丁失败", exc_info=True)


_install_beat_service_log_env()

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
    # 本地主循环心跳：看门狗据 logs/.state/heartbeat/celery-worker.json 判断 Worker 主循环是否卡死；
    # 自定义 Consumer 在 asynloop / synloop 主循环线程内按 5 秒刷新，不依赖后台线程或 Redis
    worker_consumer="app.workers.celery_heartbeat:NetAutoConsumer",
    # 每个 worker 进程一次只预取一个任务，避免大量长任务堆积在同一进程内存中
    worker_prefetch_multiplier=1,
    # Redis 可见性超时放宽到 6 小时，长耗时批量任务不会因超时被重复投递
    broker_transport_options={"visibility_timeout": 6 * 3600},
    broker_connection_retry_on_startup=True,
    # 本地主循环心跳：看门狗据 logs/.state/heartbeat/celery-beat.json 判断 Beat 调度循环是否卡死；
    # 自定义 Scheduler 每次 tick 后刷新心跳，并保证主循环最长休眠 5 秒（空闲时也持续刷新）
    beat_scheduler="app.workers.celery_heartbeat:NetAutoPersistentScheduler",
    beat_max_loop_interval=CELERY_HEARTBEAT_INTERVAL_SECONDS,
    beat_schedule={
        # Redis Beat 心跳：每 10 秒投递一次 beat.heartbeat 任务，供系统信息页判断
        # “Beat → Broker → Worker → Redis”整条链路是否存活（与本地主循环心跳相互独立）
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
