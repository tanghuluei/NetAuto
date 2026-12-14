import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import Request

from app.core.config import get_settings
from app.models import User


def _system_log_dir() -> Path:
    return get_settings().log_path / "system_logs"


def write_system_log(
    user: User | None,
    action: str,
    target_type: str = "",
    target_id: str | int = "",
    detail: dict[str, Any] | None = None,
    request: Request | None = None,
) -> None:
    ip = ""
    if request is not None:
        forwarded = request.headers.get("x-forwarded-for", "")
        ip = forwarded.split(",")[0].strip() if forwarded else (request.client.host if request.client else "")
    record = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "username": user.username if user else "",
        "action": action,
        "target_type": target_type,
        "target_id": str(target_id),
        "detail": detail or {},
        "ip": ip,
    }
    log_dir = _system_log_dir() / datetime.now().strftime("%Y-%m-%d")
    log_dir.mkdir(parents=True, exist_ok=True)
    path = log_dir / "system_logs.log"
    line = json.dumps(record, ensure_ascii=False) + "\n"
    with path.open("a", encoding="utf-8") as handle:
        handle.write(line)
        handle.flush()
        os.fsync(handle.fileno())
