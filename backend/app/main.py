import asyncio
import logging
from contextlib import asynccontextmanager, suppress

from colorama import init
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app import __version__
from app.api.router import api_router
from app.core.config import get_settings
from app.core.db import init_db
from app.core.health_access_log import (
    install_health_access_summary,
    shutdown_health_access_summary,
)
from app.core.log_setup import cleanup_old_logs, resolve_log_service, setup_logging
from app.core.realtime import start_realtime_bridge, stop_realtime_bridge
from app.core.self_heal import SelfHealMonitor
from app.drivers.ssh_compat import enable_legacy_ssh_algorithms
from app.services.bootstrap import ensure_admin, validate_production_settings
from app.services.network.seed import ensure_network_seed
from app.services.scheduler_service import (
    start_celery_fallback_monitor,
    start_local_scheduler,
    stop_celery_fallback_monitor,
    stop_local_scheduler,
)
from app.services.task_runner import (
    celery_runtime_status,
    initialize_task_mode,
    task_status,
)
from app.services.ui_layout_service import load_layout_defaults

logger = logging.getLogger(__name__)

# Windows cmd / PowerShell 默认不解析 ANSI 颜色，colorama 负责转换；
# autoreset=True 保证每条日志后自动复位，避免后续输出被染色。
init(autoreset=True)

settings = get_settings()
# API 进程固定写入 logs/backend.log/api/api.log（NETAUTO_LOG_SERVICE 显式注入优先）
API_LOG_SERVICE = resolve_log_service()
setup_logging(service=API_LOG_SERVICE)


@asynccontextmanager
async def lifespan(_: FastAPI):
    validate_production_settings()
    if settings.auto_create_tables:
        init_db()
        ensure_admin()
        ensure_network_seed()
    setup_logging(runtime=True, service=API_LOG_SERVICE)
    # 过滤 Uvicorn 对 /health 的逐条访问日志，改由后台线程每小时输出一条汇总，避免刷屏
    install_health_access_summary()
    # 启动实时事件 Redis 订阅桥接：把 Celery Worker / 独立服务提交的变更事件转发给 SSE 连接
    start_realtime_bridge()
    cleanup_old_logs(runtime=True)
    # 老固件设备只支持 SHA-1 KEX / ssh-rsa，启动时内置补回旧算法
    enable_legacy_ssh_algorithms()
    # 启动时读取数据目录下的全局默认布局配置（列宽 / 分页大小）
    load_layout_defaults()
    # 启动时初始化统一任务模式：eager 直接本地；celery 探测 broker 与 Worker，
    # 不可用时降级为 degraded_local（任务 / 定时调度回退本地，设备锁按 Redis 可达性决定），
    # 运行中由监控线程持续检查 Worker / Beat 并统一维护降级与恢复流程
    local_scheduler_enabled = False
    celery_startup_healthy = False
    if settings.runtime_mode != "celery":
        initialize_task_mode(False, "未启用 Celery 运行模式（eager）")
        local_scheduler_enabled = True
    else:
        ready, reason = celery_runtime_status(refresh=True)
        initialize_task_mode(ready, reason)
        celery_startup_healthy = ready
        if ready:
            logger.info(
                "Celery 运行模式已启用：消息代理与 Worker 正常，异步业务任务（含定时任务执行）"
                "由 Celery Worker 执行，Celery Beat 仅负责按计划投递定时任务触发"
            )
        else:
            logger.warning(
                "Celery 运行模式已启用但服务不可用（%s），统一任务模式降级为 degraded_local："
                "异步业务任务改由 API 本地线程池执行，到期定时任务改由本地调度线程检查并"
                "同样回退本地线程执行；设备锁仅在 Redis 端口不可达时降级为进程内锁"
                "（仅单 API 实例安全）",
                reason,
            )
            local_scheduler_enabled = True
        start_celery_fallback_monitor(celery_startup_healthy)
    if local_scheduler_enabled:
        start_local_scheduler()
    status = task_status()
    logger.info(
        "任务模式: %s%s（本地待处理任务 %s 个）",
        status["mode"],
        f"（{status['reason']}）" if status["reason"] else "",
        status["fallback_pending"],
    )
    # 应用内自愈：仅在 API 初始化完成后启动，由事件循环定时刷新“最后有效工作时间”；
    # 事件循环 5 分钟无推进（默认阈值）时由自愈监控线程主动退出，交由看门狗 / Docker 重启策略拉起。
    self_heal = SelfHealMonitor("api")
    self_heal.touch("event-loop")

    async def _api_self_heal_loop() -> None:
        """在 Uvicorn 主事件循环中周期刷新自愈时间戳，事件循环卡死时时间戳停止更新。"""
        interval = min(5.0, self_heal.config.check_interval_seconds)
        while True:
            await asyncio.sleep(interval)
            self_heal.touch("event-loop")

    self_heal_task = asyncio.create_task(
        _api_self_heal_loop(), name="netauto-api-self-heal"
    )
    # FTP/TFTP 已拆分为独立进程（python -m app.servers.file_server），API 进程不再启停监听
    try:
        yield
    finally:
        # 关闭阶段最先停止应用内自愈，避免正常优雅停止较慢时被误判为主循环卡死
        self_heal_task.cancel()
        with suppress(asyncio.CancelledError, Exception):
            await self_heal_task
        self_heal.stop()
        if settings.runtime_mode == "celery":
            stop_celery_fallback_monitor()
        stop_local_scheduler()
        # 应用关闭时停止健康检查访问汇总线程与实时事件桥接线程，避免后台线程残留
        shutdown_health_access_summary()
        stop_realtime_bridge()


app = FastAPI(
    title=settings.app_name,
    version=__version__,
    lifespan=lifespan,
    docs_url=settings.api_prefix + "/docs",
    redoc_url=settings.api_prefix + "/redoc",
    openapi_url=settings.api_prefix + "/openapi.json",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    # 跨源部署时前端需要读取刷新冲突 409 的 Retry-After，用于按服务端宽限剩余时间轮询等待
    expose_headers=["Retry-After"],
)

app.include_router(api_router, prefix=settings.api_prefix)


@app.get("/health", tags=["系统"])
def health() -> dict:
    return {"status": "ok", "app": settings.app_name, "version": __version__}


@app.get("/", include_in_schema=False)
def root_info() -> dict:
    """前后端分离：FastAPI 只提供 API，页面由 Vite 开发服务器或 Nginx 提供。"""
    return {
        "app": settings.app_name,
        "version": __version__,
        "mode": "api-only",
        "docs": settings.api_prefix + "/docs",
        "frontend": "开发模式请访问 http://localhost:5173，生产模式由 Nginx 托管前端",
    }
