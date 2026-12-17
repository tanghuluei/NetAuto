"""业务日志：写入 logs/network/deploy.log，支持按大小轮转、筛选与分页读取。"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from app.core.config import get_settings
from app.core.timeutil import now_local

# 业务模块中文名，和前端展示保持一致
_DEPLOY_MODULE_LABELS = {
    "mac_whitelist": "MAC白名单",
    "ip_binding": "IP-MAC绑定",
    "international": "国际网权限",
}

_LINE_PREFIX_RE = re.compile(
    r"^\[(?P<timestamp>[^\]]+)\]\s+\[(?P<level>[^\]]+)\]\s+(?P<body>.*)$"
)
_MODULE_PREFIX_RE = re.compile(r"^\[(?P<module>[^\]]+)\]\s*(?P<body>.*)$")
_DEPLOY_FIELDS_RE = re.compile(
    # 兼容历史日志的 id=... 前缀；新日志不再写入工单 ID
    r"^(?:id=\S+\s+)?operator=(?P<operator>.*?)\s+"
    r"device=(?P<device>.*?)\s+status=(?P<status>\S+)\s+"
    r"command=(?P<command>.*?)\s+message=(?P<message>.*)$"
)


def _parse_repr_text(raw: str) -> str:
    """解析写入时使用 Python repr 保存的命令 / 信息字段。"""
    text = (raw or "").strip()
    if not text:
        return ""
    try:
        value = ast.literal_eval(text)
        if isinstance(value, str):
            return value
    except (ValueError, SyntaxError):
        pass
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        return text[1:-1]
    return text


def _normalize_device_label(value: str) -> str:
    """设备列统一显示 IP:端口；兼容历史日志中的“设备名(IP:端口)”与 DHCP“设备名(IP) 园区:xx”。"""
    text = (value or "").strip()
    if not text or text == "-":
        return text
    match = re.match(r"^.*\(([^()]+)\)(?:\s*园区:.*)?$", text)
    if match:
        return match.group(1).strip()
    return text


def _parse_deploy_log_line(line: str) -> dict[str, str]:
    """把单行业务日志解析为结构化字段，兼容无法解析的历史行。"""
    text = line.rstrip("\r\n")
    item = {
        "timestamp": "",
        "level": "INFO",
        "module": "",
        "operator": "",
        "device": "",
        "status": "",
        "command": "",
        "message": "",
    }
    prefix = _LINE_PREFIX_RE.match(text)
    if not prefix:
        item["message"] = text
        return item
    item["timestamp"] = prefix.group("timestamp").strip()
    item["level"] = (prefix.group("level").strip() or "INFO").upper()
    body = prefix.group("body").strip()
    module_match = _MODULE_PREFIX_RE.match(body)
    if module_match:
        item["module"] = module_match.group("module").strip()
        body = module_match.group("body").strip()
    fields_match = _DEPLOY_FIELDS_RE.match(body)
    if not fields_match:
        item["message"] = body
        return item
    item.update(
        {
            "operator": fields_match.group("operator").strip(),
            "device": _normalize_device_label(fields_match.group("device")),
            "status": fields_match.group("status").strip(),
            "command": _parse_repr_text(fields_match.group("command")),
            "message": _parse_repr_text(fields_match.group("message")),
        }
    )
    return item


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
        f"[{now_local().strftime('%Y-%m-%d %H:%M:%S')}] [{level}] "
        f"[{module}] operator={operator} device={device} "
        f"status={status} command={command!r} message={message!r}\n"
    )
    try:
        with path.open("a", encoding="utf-8") as handle:
            handle.write(line)
    except OSError:
        pass


def _deploy_log_matches_keyword(item: dict[str, str], raw: str, keyword: str) -> bool:
    """关键词匹配原始行与解析后的字段（包含模块中文名），不区分大小写。"""
    module = item.get("module", "")
    haystack = " ".join(
        [
            raw,
            _DEPLOY_MODULE_LABELS.get(module, ""),
            item.get("timestamp", ""),
            item.get("level", ""),
            module,
            item.get("operator", ""),
            item.get("device", ""),
            item.get("status", ""),
            item.get("command", ""),
            item.get("message", ""),
        ]
    ).lower()
    return keyword.lower() in haystack


def read_deploy_log(
    page: int = 1,
    page_size: int = 20,
    keyword: str | None = None,
    level: str | None = None,
) -> dict:
    """按页读取业务日志：最新在前，先按级别/关键词筛选再分页。"""
    path = deploy_log_path()
    if not path.exists():
        return {"items": [], "total": 0}
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        raw_lines = [line for line in handle if line.strip()]
    entries: list[tuple[str, dict[str, str]]] = []
    # 文件按追加顺序写入，倒序后最新记录在最前
    for raw in reversed(raw_lines):
        line = raw.rstrip("\r\n")
        entries.append((line, _parse_deploy_log_line(line)))

    target_level = (level or "").strip().upper()
    filtered = entries
    if target_level:
        filtered = [
            (raw, item)
            for raw, item in filtered
            if item.get("level", "").upper() == target_level
        ]
    keyword_text = (keyword or "").strip()
    if keyword_text:
        filtered = [
            (raw, item)
            for raw, item in filtered
            if _deploy_log_matches_keyword(item, raw, keyword_text)
        ]

    total = len(filtered)
    page = max(1, page)
    page_size = min(max(1, page_size), 200)
    start = (page - 1) * page_size
    items = [item for _, item in filtered[start : start + page_size]]
    return {"items": items, "total": total}
