"""业务工单审计日志：统一写入 NetAuto 系统日志。"""

from typing import Any

from fastapi import Request

from app.core.system_log import write_system_log
from app.models import User


def audit(
    user: User,
    action: str,
    target_type: str,
    target_id: str | int = "",
    message: str = "",
    request: Request | None = None,
    **extra: Any,
) -> None:
    detail = {"message": message}
    detail.update(extra)
    write_system_log(user, f"network.{action}", target_type, target_id, detail, request)
