import os
import platform
import shutil
import socket
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app import __version__
from app.core.runtime_status import (
    INSTANCE_TOKEN_ENV,
    read_service_status,
    write_watchdog_restart_request,
)
from app.core.system_log import write_system_log
from app.core.config import get_settings
from app.core.db import engine, get_db
from app.core.deps import get_current_user, require_admin
from app.models import (
    Backup,
    BatchDeployTask,
    CollectionTask,
    ConfigCheckRun,
    Device,
    NetworkDeployTask,
    ScheduledTask,
    ScheduledTaskRun,
    TransferJob,
    User,
)
from app.schemas import LayoutDefaultsIn, SystemSettingsUpdate
from app.services.scheduler_service import local_scheduler_running
from app.services.settings_service import (
    get_public_settings,
    get_settings_items,
    update_settings,
)
from app.services.task_runner import (
    celery_beat_heartbeat_info,
    device_lock_policy,
    redis_status,
    task_status,
)
from app.services.ui_layout_service import (
    get_layout_defaults,
    save_layout_defaults,
)
from app.watchdog import live_watchdog_pid

router = APIRouter(prefix="/settings", tags=["系统管理-系统设置"])

# API 进程启动时间：用于系统信息面板展示已运行时长（未启动时的时长不含重启前历史）
_PROCESS_STARTED_AT = datetime.now(timezone.utc)
# 视为进行中的任务状态：pending / queued 为排队，running 为执行中
_ACTIVE_TASK_STATUSES = ("pending", "queued", "running")


def _as_utc_iso(value: datetime | None) -> str | None:
    """把数据库中的 UTC 时间（SQLite 可能为无时区）统一转为带时区的 ISO 字符串。"""
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _active_task_count(db: Session) -> int:
    """统计各类异步任务中排队或执行中的总数，用于判断是否存在积压。"""
    total = 0
    for model in (
        BatchDeployTask,
        NetworkDeployTask,
        CollectionTask,
        ConfigCheckRun,
        TransferJob,
        ScheduledTaskRun,
    ):
        total += (
            db.query(model)
            .filter(model.status.in_(_ACTIVE_TASK_STATUSES))
            .count()
        )
    return total


def _sqlite_database_size_bytes() -> int | None:
    """SQLite 返回数据库文件大小；PostgreSQL 或内存库返回 None（前端显示 -）。"""
    if engine.dialect.name != "sqlite":
        return None
    database = engine.url.database
    if not database or database == ":memory:":
        return None
    try:
        path = Path(database)
        return path.stat().st_size if path.exists() else None
    except OSError:
        return None


def _data_disk_usage() -> tuple[int | None, int | None]:
    """返回数据目录所在分区的总容量与剩余容量（字节），失败时返回 (None, None)。"""
    try:
        usage = shutil.disk_usage(get_settings().data_path)
        return usage.total, usage.free
    except OSError:
        return None, None


@router.get("/public")
def public_settings(
    user: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    # 附带当前用户的业务工单审批权限，供前端菜单/按钮控制
    return get_public_settings(db, user)


@router.get("")
def list_settings(
    _: User = Depends(require_admin), db: Session = Depends(get_db)
):
    return {"items": get_settings_items(db)}


@router.put("")
def save_settings(
    payload: SystemSettingsUpdate,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    try:
        items = update_settings(db, payload.values, admin.username)
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    write_system_log(
        admin,
        "settings.update",
        "system_setting",
        {"keys": list(payload.values.keys())},
        request,
    )
    return {"items": items}


@router.post("/restart-services", status_code=202)
def restart_services(
    request: Request,
    admin: User = Depends(require_admin),
):
    """提交 Web 与 API 手动重启请求（仅本地看门狗托管模式支持）。

    接口只负责原子写入 logs/.state/watchdog.restart 请求文件并立即返回 202；
    实际停止与拉起由本地看门狗后台恢复线程执行，不占用自动拉起配额，也不影响
    数据库、文件服务器、RADIUS 与 Celery。Docker 部署无本地看门狗，返回 409。
    """
    if not os.environ.get(INSTANCE_TOKEN_ENV, "").strip():
        raise HTTPException(
            status_code=409,
            detail="当前部署未使用本地看门狗，无法通过页面重启 Web 与 API 服务",
        )
    if live_watchdog_pid() is None:
        raise HTTPException(
            status_code=503,
            detail="未检测到运行中的本地看门狗，无法重启 Web 与 API 服务",
        )
    try:
        restart_request = write_watchdog_restart_request(
            ("api", "frontend"),
            requested_by=admin.username,
            delay_seconds=0.5,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except OSError as exc:
        raise HTTPException(
            status_code=500, detail=f"写入重启请求失败：{exc}"
        ) from exc
    write_system_log(
        admin,
        "settings.restart_services",
        "system_setting",
        {
            "request_id": restart_request["request_id"],
            "services": restart_request["services"],
        },
        request,
    )
    return {
        "accepted": True,
        "request_id": restart_request["request_id"],
        "services": restart_request["services"],
        "message": "重启请求已提交，看门狗将重启 Web 与 API 服务",
    }


@router.get("/layout-defaults")
def read_layout_defaults(_: User = Depends(get_current_user)):
    """所有登录用户读取全局默认布局，用于启动 / 切换页面时同步本地记录。"""
    return get_layout_defaults()


@router.put("/layout-defaults")
def write_layout_defaults(
    payload: LayoutDefaultsIn,
    request: Request,
    admin: User = Depends(require_admin),
):
    """管理员保存当前布局为全局默认值；版本号递增后所有浏览器会强制覆盖。"""
    try:
        result = save_layout_defaults(
            page_sizes=payload.page_sizes,
            table_widths=payload.table_widths,
            username=admin.username,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"保存全局默认布局失败：{exc}") from exc
    write_system_log(
        admin,
        "settings.layout_defaults.update",
        "system_setting",
        {
            "version": result["version"],
            "page_size_keys": len(result["page_sizes"]),
            "table_keys": len(result["table_widths"]),
        },
        request,
    )
    return result


@router.get("/system-info")
def system_info(
    _: User = Depends(require_admin), db: Session = Depends(get_db)
):
    settings = get_settings()
    task_state = task_status()
    # 设备锁实际后端（redis / local / blocked）与原因：降级时比只看 task_mode（统一任务模式）更精确
    lock_backend, lock_reason = device_lock_policy()
    celery_mode = settings.runtime_mode == "celery"
    # Redis 与 Beat 心跳仅 Celery 模式有意义，eager 模式不发起探测，返回 None 由前端显示「不适用」
    redis = redis_status() if celery_mode else {"reachable": None, "address": None}
    # Beat 心跳状态连同链路诊断详情一起返回，前端鼠标悬停 Celery Beat 标签时展示
    beat_info = (
        celery_beat_heartbeat_info()
        if celery_mode
        else {
            "alive": None,
            "detail": f"当前运行模式为 {settings.runtime_mode}，未启用 Celery Beat，心跳检测不适用",
        }
    )
    beat_alive = beat_info.get("alive")
    beat_detail = beat_info.get("detail")
    # 前端 Vite 监听状态（PID / 监听启动时间）：供设置页「重启服务」确认前端已换成新实例
    frontend_status = read_service_status("frontend")
    frontend_pid: int | None = None
    frontend_started_at: str | None = None
    if isinstance(frontend_status, dict):
        try:
            frontend_pid = int(frontend_status.get("pid"))
        except (TypeError, ValueError):
            frontend_pid = None
        try:
            updated_at = float(frontend_status.get("updated_at"))
            frontend_started_at = datetime.fromtimestamp(
                updated_at, tz=timezone.utc
            ).isoformat()
        except (TypeError, ValueError, OSError):
            frontend_started_at = None
    # 启动时间与运行时长同一时刻计算，避免前端时钟偏差
    now = datetime.now(timezone.utc)
    disk_total, disk_free = _data_disk_usage()
    last_scheduled_run = (
        db.query(ScheduledTask.last_run_at)
        .filter(ScheduledTask.last_run_at.isnot(None))
        .order_by(ScheduledTask.last_run_at.desc())
        .limit(1)
        .scalar()
    )
    return {
        "app_name": settings.app_name,
        "version": __version__,
        "app_env": settings.app_env,
        # 运行模式：配置值（eager / celery），对应环境变量 RUNTIME_MODE
        "runtime_mode": settings.runtime_mode,
        # 统一任务模式：分发 / 调度 / 设备锁实际遵循的状态（celery / degraded_local / recovering）
        "task_mode": task_state["mode"],
        "task_reason": task_state["reason"],
        "task_degraded_since": task_state["degraded_since"],
        "task_grace_remaining_seconds": task_state["grace_remaining_seconds"],
        "fallback_pending": task_state["fallback_pending"],
        "local_scheduler_running": local_scheduler_running(),
        # 运行健康：Celery Beat 心跳（附链路详情供悬停展示）、Redis 可达性（仅地址不含密码）、设备锁后端
        "beat_alive": beat_alive,
        "beat_detail": beat_detail,
        "redis_reachable": redis["reachable"],
        "redis_address": redis["address"],
        "lock_backend": lock_backend,
        "lock_reason": lock_reason,
        # 任务积压与定时任务概览
        "active_task_count": _active_task_count(db),
        "scheduled_enabled_count": (
            db.query(ScheduledTask).filter(ScheduledTask.enabled.is_(True)).count()
        ),
        "scheduled_last_run_at": _as_utc_iso(last_scheduled_run),
        "database": engine.dialect.name,
        "database_size_bytes": _sqlite_database_size_bytes(),
        "timezone": settings.timezone,
        "server_time": now.isoformat(),
        "device_count": db.query(Device).count(),
        "backup_count": db.query(Backup).count(),
        "user_count": db.query(User).count(),
        "active_user_count": (
            db.query(User).filter(User.is_active.is_(True)).count()
        ),
        "mock_driver_enabled": settings.enable_mock_driver,
        # 运行环境：宿主与进程基础信息（全部标准库采集，无敏感信息）
        "hostname": socket.gethostname(),
        "pid": os.getpid(),
        "frontend_pid": frontend_pid,
        "frontend_started_at": frontend_started_at,
        "os_info": f"{platform.system()} {platform.release()}".strip(),
        "python_version": platform.python_version(),
        "started_at": _PROCESS_STARTED_AT.isoformat(),
        "uptime_seconds": max(0, int((now - _PROCESS_STARTED_AT).total_seconds())),
        "data_dir": str(settings.data_path),
        "disk_total_bytes": disk_total,
        "disk_free_bytes": disk_free,
    }
