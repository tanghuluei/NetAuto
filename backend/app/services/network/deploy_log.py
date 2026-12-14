"""网络管理下发日志：写入 logs/network/deploy.log，支持按大小轮转与读取。"""

from __future__ import annotations

import os
from datetime import datetime, timedelta
from pathlib import Path

from app.core.config import get_settings


def deploy_log_path() -> Path:
    path = get_settings().log_path / "network"
    path.mkdir(parents=True, exist_ok=True)
    return path / "deploy.log"


def _rotate_if_needed(path: Path) -> None:
    """按当前日志配置做简单大小轮转，避免单个文件无限增长。"""
    try:
        from app.services.settings_service import get_runtime_settings

        runtime = get_runtime_settings()
        max_bytes = max(int(runtime.log_max_bytes or 0), 1024)
        backup_count = max(int(runtime.log_backup_count or 0), 0)
    except Exception:
        max_bytes, backup_count = 10 * 1024 * 1024, 14
    try:
        if not path.exists() or path.stat().st_size < max_bytes:
            return
        if backup_count <= 0:
            path.unlink(missing_ok=True)
            return
        oldest = path.with_name(f"{path.name}.{backup_count}")
        oldest.unlink(missing_ok=True)
        for index in range(backup_count - 1, 0, -1):
            source = path.with_name(f"{path.name}.{index}")
            if source.exists():
                source.replace(path.with_name(f"{path.name}.{index + 1}"))
        path.replace(path.with_name(f"{path.name}.1"))
    except OSError:
        # 日志轮转失败不应阻断业务下发
        pass


def write_deploy_log(
    module: str,
    record_id: str | int,
    operator: str,
    device: str,
    status: str,
    command: str,
    message: str = "",
) -> None:
    path = deploy_log_path()
    _rotate_if_needed(path)
    level = "ERROR" if status == "failed" else "INFO"
    line = (
        f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] [{level}] "
        f"[{module}] id={record_id} operator={operator} device={device} "
        f"status={status} command={command!r} message={message!r}\n"
    )
    try:
        with path.open("a", encoding="utf-8") as handle:
            handle.write(line)
    except OSError:
        pass


def read_deploy_log(
    lines: int = 200,
    keyword: str | None = None,
    level: str | None = None,
) -> dict:
    path = deploy_log_path()
    if not path.exists():
        return {"total_lines": 0, "matched_lines": 0, "returned": 0, "items": []}
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        all_lines = handle.readlines()
    filtered = all_lines
    if level:
        filtered = [line for line in filtered if f"] [{level.upper()}]" in line]
    if keyword:
        lowered = keyword.lower()
        filtered = [line for line in filtered if lowered in line.lower()]
    tail = filtered[-max(1, lines) :]
    tail.reverse()
    return {
        "total_lines": len(all_lines),
        "matched_lines": len(filtered),
        "returned": len(tail),
        "items": [line.rstrip("\n") for line in tail],
    }


def clear_deploy_log(before_days: int = 0) -> int:
    """清理下发日志，返回删除行数。before_days=0 表示全部清空。"""
    path = deploy_log_path()
    if not path.exists():
        return 0
    cutoff = datetime.now() - timedelta(days=before_days) if before_days > 0 else None
    kept: list[str] = []
    deleted = 0
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            if cutoff is not None:
                try:
                    stamp = datetime.strptime(line[1:20], "%Y-%m-%d %H:%M:%S")
                except (ValueError, IndexError):
                    stamp = None
                if stamp is not None and stamp < cutoff:
                    deleted += 1
                    continue
            kept.append(line)
    with path.open("w", encoding="utf-8") as handle:
        handle.writelines(kept)
        if kept and not kept[-1].endswith("\n"):
            handle.write("\n")
        scope = f"{before_days}天前" if cutoff is not None else "全部"
        handle.write(
            f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] [INFO] "
            f"日志已被管理员主动清理（{scope}，删除 {deleted} 行）\n"
        )
    return deleted
