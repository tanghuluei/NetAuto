from fastapi import APIRouter

from app.api import (
    auth,
    backups,
    batch_deploy,
    collectors,
    config_check,
    dashboard,
    devices,
    logs,
    network_dashboard,
    network_devices,
    network_import_export,
    network_requests,
    schedules,
    settings,
    system_logs,
    templates,
    transfers,
    users,
)

api_router = APIRouter()

# 认证与仪表盘为全局能力，保持简短路径
api_router.include_router(auth.router)
api_router.include_router(dashboard.router)

# 网络自动化：统一收拢到 /api/automation 下，与业务工单 /api/network 的多层路径保持一致
api_router.include_router(devices.router, prefix="/automation")
api_router.include_router(templates.router, prefix="/automation")
api_router.include_router(batch_deploy.router, prefix="/automation")
api_router.include_router(collectors.router, prefix="/automation")
api_router.include_router(transfers.router, prefix="/automation")
api_router.include_router(backups.router, prefix="/automation")
api_router.include_router(schedules.router, prefix="/automation")
api_router.include_router(config_check.router, prefix="/automation")

# 系统管理：统一收拢到 /api/system 下
api_router.include_router(users.router, prefix="/system")
api_router.include_router(settings.router, prefix="/system")
api_router.include_router(system_logs.router, prefix="/system")
api_router.include_router(logs.router, prefix="/system")

# 业务工单：保持 /api/network 的多层路径
api_router.include_router(network_devices.router)
api_router.include_router(network_requests.router)
api_router.include_router(network_dashboard.router)
api_router.include_router(network_import_export.router)
