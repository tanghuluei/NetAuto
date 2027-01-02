"""业务日志：写入 logs/network/deploy.log，最新条目置顶，固定每天 00:00 按天轮转并跟随共享日志保留天数策略，支持筛选与分页读取。"""

from __future__ import annotations

import ast
import re
from datetime import datetime, timezone
from pathlib import Path

from app.core.config import get_settings
from app.core.timeutil import local_tz, now_local
from app.services.network.status_labels import task_status_label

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


def _parse_log_timestamp(raw: str) -> datetime | None:
    """解析业务日志时间：兼容历史无时区本地时间与带时区 ISO 时间。

    历史日志与当前写入均采用系统配置时区；缺失时区时按配置时区补齐，
    带时区时统一换算为 UTC，避免前端把无时区字符串误当浏览器本地时间。
    """
    text = (raw or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=local_tz())
    return parsed.astimezone(timezone.utc)


def _normalize_log_timestamp(raw: str) -> str:
    """把业务日志时间统一为带时区的 ISO 字符串（配置时区偏移），非法值原样保留。"""
    parsed = _parse_log_timestamp(raw)
    if parsed is None:
        return (raw or "").strip()
    return parsed.astimezone(local_tz()).isoformat()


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
        "status_label": "",
        "command": "",
        "message": "",
    }
    prefix = _LINE_PREFIX_RE.match(text)
    if not prefix:
        item["message"] = text
        return item
    item["timestamp"] = _normalize_log_timestamp(prefix.group("timestamp"))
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
            "status_label": task_status_label(fields_match.group("status").strip()),
            "command": _parse_repr_text(fields_match.group("command")),
            "message": _parse_repr_text(fields_match.group("message")),
        }
    )
    return item


def deploy_log_path() -> Path:
    path = get_settings().log_path / "network"
    path.mkdir(parents=True, exist_ok=True)
    return path / "deploy.log"


def _deploy_log_rotation_policy():
    """读取当前轮转策略：固定按天轮转，优先共享策略文件，缺失时回退运行期保留天数。"""
    from app.core.log_setup import load_shared_rotation_policy, log_rotation_policy

    shared = load_shared_rotation_policy()
    if shared is not None:
        return shared
    try:
        from app.services.settings_service import get_runtime_settings

        return log_rotation_policy(get_runtime_settings())
    except Exception:
        return log_rotation_policy()


def write_deploy_log(
    module: str,
    operator: str,
    device: str,
    status: str,
    command: str,
    message: str = "",
) -> None:
    """写入一条业务日志并放到文件最上方；写入与轮转由统一写入器保证多进程安全。"""
    from app.core.log_setup import prepend_file_text

    path = deploy_log_path()
    level = "ERROR" if status == "failed" else "INFO"
    line = (
        f"[{now_local().isoformat(sep=' ', timespec='seconds')}] [{level}] "
        f"[{module}] operator={operator} device={device} "
        f"status={status} command={command!r} message={message!r}\n"
    )
    try:
        prepend_file_text(path, line, rotation=_deploy_log_rotation_policy())
    except OSError:
        # 日志写入/轮转失败不应阻断业务下发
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
            item.get("status_label", ""),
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
    # 新日志最新条目已置顶；兼容历史按时间正序写入的旧文件，统一按时间戳倒序展示，
    # 同一时间戳保持文件中的先后顺序（新写入的在前）
    for raw in raw_lines:
        line = raw.rstrip("\r\n")
        entries.append((line, _parse_deploy_log_line(line)))
    entries.sort(
        key=lambda pair: _parse_log_timestamp(pair[1].get("timestamp") or "")
        or datetime.min.replace(tzinfo=timezone.utc),
        reverse=True,
    )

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
    # 与前端全站统一分页选项 50/100/200/500 保持一致，最大允许 500 条/页
    page_size = min(max(1, page_size), 500)
    start = (page - 1) * page_size
    items = [item for _, item in filtered[start : start + page_size]]
    return {"items": items, "total": total}
