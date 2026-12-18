import logging
from contextlib import asynccontextmanager

from colorama import init
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app import __version__
from app.api.router import api_router
from app.core.config import get_settings
from app.core.db import init_db
from app.core.log_setup import cleanup_old_logs, setup_logging
from app.drivers.ssh_compat import enable_legacy_ssh_algorithms
from app.services.bootstrap import ensure_admin, validate_production_settings
from app.services.file_server_service import stop_file_servers, sync_file_servers
from app.services.network.seed import ensure_network_seed
from app.services.scheduler_service import start_local_scheduler, stop_local_scheduler
from app.services.ui_layout_service import load_layout_defaults

logger = logging.getLogger(__name__)

# Windows cmd / PowerShell 默认不解析 ANSI 颜色，colorama 负责转换；
# autoreset=True 保证每条日志后自动复位，避免后续输出被染色。
init(autoreset=True)

settings = get_settings()
setup_logging()


@asynccontextmanager
async def lifespan(_: FastAPI):
    validate_production_settings()
    if settings.auto_create_tables:
        init_db()
        ensure_admin()
        ensure_network_seed()
    setup_logging(runtime=True)
    cleanup_old_logs(runtime=True)
    # 老固件设备只支持 SHA-1 KEX / ssh-rsa，启动时内置补回旧算法
    enable_legacy_ssh_algorithms()
    # 启动时读取数据目录下的全局默认布局配置（列宽 / 分页大小）
    load_layout_defaults()
    if settings.task_mode != "celery":
        start_local_scheduler()
    # 内嵌 FTP/TFTP 按已保存配置自动恢复；启动失败只记录状态与日志，不影响 API 启动
    try:
        sync_file_servers()
    except Exception:
        logger.exception("启动 FTP/TFTP 服务失败")
    try:
        yield
    finally:
        try:
            stop_file_servers()
        except Exception:
            logger.exception("停止 FTP/TFTP 服务失败")
        if settings.task_mode != "celery":
            stop_local_scheduler()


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
