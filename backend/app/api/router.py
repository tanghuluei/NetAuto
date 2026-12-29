from fastapi import APIRouter, Depends

from app.api import (
    auth,
    backups,
    batch_deploy,
    collectors,
    config_check,
    dashboard,
    devices,
    file_server,
    logs,
    network_dashboard,
    network_devices,
    network_import_export,
    network_requests,
    notifications,
    radius,
    realtime,
    reports,
    runtime_logs,
    scheduled_tasks,
    settings,
    system_logs,
    templates,
    transfers,
    users,
)
from app.core.deps import require_admin

api_router = APIRouter()

# 认证、账号中心与业务工单由各路由自行校验角色；仪表盘仅管理员可见
api_router.include_router(auth.router)
# 实时推送（SSE）接口自行校验登录态与连接上限，三种角色均可建立连接
api_router.include_router(realtime.router)
api_router.include_router(
    dashboard.router, dependencies=[Depends(require_admin)]
)

# 设备管理：设备管理、配置备份统一收拢到 /api/automation 下，与业务工单 /api/network 的多层路径保持一致
# 三种角色中只有管理员拥有设备管理权限，审批用户与普通用户不可访问（含只读查询）
automation_router = APIRouter(prefix="/automation", dependencies=[Depends(require_admin)])
automation_router.include_router(devices.router)
automation_router.include_router(backups.router)
api_router.include_router(automation_router)

# 配置管理：配置生成、批量下发、文件传输、信息采集、配置检查统一收拢到 /api/config 下
# 仅管理员可访问（含只读查询）
config_router = APIRouter(prefix="/config", dependencies=[Depends(require_admin)])
config_router.include_router(templates.router)
config_router.include_router(batch_deploy.router)
config_router.include_router(transfers.router)
config_router.include_router(collectors.router)
config_router.include_router(config_check.router)
api_router.include_router(config_router)

# 用户管理：独立一级模块，/api/users/local 本地用户、/api/users/sync AD 域同步用户
api_router.include_router(users.router)

# 服务器管理：RADIUS 服务器与文件服务器，仅管理员可访问；旧 /api/server-config/* 已移除并返回 404
server_manage_router = APIRouter(prefix="/server-manage", dependencies=[Depends(require_admin)])
server_manage_router.include_router(radius.router)
server_manage_router.include_router(file_server.router)
api_router.include_router(server_manage_router)

# 外部通知与报表中心：独立一级模块，仅管理员可访问
api_router.include_router(notifications.router)
api_router.include_router(reports.router)

# 系统管理：系统设置、定时任务、系统日志统一收拢到 /api/system 下
api_router.include_router(settings.router, prefix="/system")
api_router.include_router(scheduled_tasks.router, prefix="/system")
api_router.include_router(system_logs.router, prefix="/system")
# 运行日志只读聚合 backend.log 各服务关键信息（不写数据库）
api_router.include_router(runtime_logs.router, prefix="/system")
api_router.include_router(logs.router, prefix="/system")

# 业务工单：保持 /api/network 的多层路径
api_router.include_router(network_devices.router)
api_router.include_router(network_requests.router)
api_router.include_router(network_dashboard.router)
api_router.include_router(network_import_export.router)
