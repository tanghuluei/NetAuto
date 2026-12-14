from fastapi import APIRouter

from app.api import (
    auth,
    backups,
    batch_deploy,
    collectors,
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
api_router.include_router(auth.router)
api_router.include_router(users.router)
api_router.include_router(devices.router)
api_router.include_router(templates.router)
api_router.include_router(batch_deploy.router)
api_router.include_router(collectors.router)
api_router.include_router(transfers.router)
api_router.include_router(backups.router)
api_router.include_router(system_logs.router)
api_router.include_router(dashboard.router)
api_router.include_router(schedules.router)
api_router.include_router(settings.router)
api_router.include_router(logs.router)
api_router.include_router(network_devices.router)
api_router.include_router(network_requests.router)
api_router.include_router(network_dashboard.router)
api_router.include_router(network_import_export.router)
