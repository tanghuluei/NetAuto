import json
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Query

from app.core.config import get_settings
from app.core.deps import get_current_user
from app.models import User

router = APIRouter(prefix="/system-logs", tags=["系统日志"])


def _system_log_files() -> list[Path]:
    base = get_settings().log_path / "system_logs"
    if not base.is_dir():
        return []
    files: list[Path] = []
    for day_dir in base.iterdir():
        if not day_dir.is_dir():
            continue
        files.extend(sorted(day_dir.glob("*.log")))
    return sorted(files)


def _read_system_log_file(path: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(record, dict):
                records.append(record)
    return records


def _load_system_logs() -> list[dict[str, Any]]:
    logs: list[dict[str, Any]] = []
    for path in _system_log_files():
        logs.extend(_read_system_log_file(path))
    # 新记录在前
    logs.sort(key=lambda item: str(item.get("timestamp") or ""), reverse=True)
    return logs


def _system_log_item(record: dict[str, Any], seq: int) -> dict[str, Any]:
    return {
        "id": seq,
        "username": record.get("username") or "",
        "action": record.get("action") or "",
        "target_type": record.get("target_type") or "",
        "target_id": record.get("target_id") or "",
        "detail": record.get("detail") or {},
        "ip": record.get("ip") or "",
        "timestamp": record.get("timestamp") or "",
    }


@router.get("")
def list_system_logs(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    action: str = "",
    username: str = "",
    _: User = Depends(get_current_user),
):
    logs = _load_system_logs()
    if action:
        keyword = action.lower()
        logs = [log for log in logs if keyword in str(log.get("action") or "").lower()]
    if username:
        keyword = username.lower()
        logs = [log for log in logs if keyword in str(log.get("username") or "").lower()]
    total = len(logs)
    start = (page - 1) * page_size
    paged = logs[start : start + page_size]
    items = [_system_log_item(log, index + 1) for index, log in enumerate(paged)]
    return {"items": items, "total": total}
