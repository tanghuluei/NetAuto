import json
import logging
import threading
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Query

from app.core.config import get_settings
from app.core.deps import require_admin
from app.core.log_setup import SYSTEM_LOG_DIR_NAME, SYSTEM_LOG_FILENAME, file_signature
from app.models import User

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/logs", tags=["系统管理-系统日志"])


def _system_log_files() -> list[Path]:
    """返回系统日志文件；系统日志统一写入 logs/system.log/system_logs.log。"""
    path = get_settings().log_path / SYSTEM_LOG_DIR_NAME / SYSTEM_LOG_FILENAME
    return [path] if path.is_file() else []


# 单次仅解析文件尾部窗口，避免日志长期增长后每个请求都把整份日志解析进内存；
# 页面对更早历史仍可通过日志文件/归档查看，响应中的 truncated 标识窗口是否被截断。
SYSTEM_LOG_TAIL_MAX_BYTES = 4 * 1024 * 1024
SYSTEM_LOG_TAIL_MAX_LINES = 20_000


def _parse_system_log_line(line: str) -> dict[str, Any] | None:
    """解析单行 JSONL 系统日志，空行或非法行返回 None。"""
    text = line.strip()
    if not text:
        return None
    try:
        record = json.loads(text)
    except json.JSONDecodeError:
        return None
    return record if isinstance(record, dict) else None


# 系统日志按文件 mtime/size 缓存，避免页面手动刷新时反复读取解析尾部日志


_log_file_cache: dict[str, tuple[tuple[int, int], list[dict[str, Any]], bool]] = {}
_log_load_signature: tuple[tuple[str, int, int], ...] | None = None
_log_load_records: list[dict[str, Any]] = []
_log_load_truncated = False
_log_cache_lock = threading.Lock()


def _read_tail_lines(path: Path, max_bytes: int, max_lines: int) -> tuple[list[str], bool]:
    """从文件尾部读取最多 max_bytes / max_lines 行，返回 (文本行列表, 是否截断)。"""
    size = path.stat().st_size
    start = max(0, size - max_bytes)
    truncated = start > 0
    with path.open("rb") as handle:
        handle.seek(start)
        raw = handle.read()
    if start > 0:
        # 丢弃从行中间开始的残留片段，保证后续按完整行解析
        newline = raw.find(b"\n")
        raw = raw[newline + 1 :] if newline >= 0 else b""
    lines = raw.splitlines()
    if len(lines) > max_lines:
        lines = lines[-max_lines:]
        truncated = True
    texts: list[str] = []
    for raw_line in lines:
        try:
            texts.append(raw_line.decode("utf-8"))
        except UnicodeDecodeError:
            # 尾部窗口从多字节字符中间截断时跳过该残行
            continue
    return texts, truncated


def _read_system_log_file(path: Path) -> tuple[list[dict[str, Any]], bool]:
    signature = file_signature(path)
    if signature is None:
        return [], False
    key = str(path)
    with _log_cache_lock:
        cached = _log_file_cache.get(key)
        if cached is not None and cached[0] == signature:
            return cached[1], cached[2]
    try:
        lines, truncated = _read_tail_lines(
            path, SYSTEM_LOG_TAIL_MAX_BYTES, SYSTEM_LOG_TAIL_MAX_LINES
        )
    except OSError:
        logger.exception("读取系统日志文件失败: %s", path)
        return [], False
    records: list[dict[str, Any]] = []
    for line in lines:
        record = _parse_system_log_line(line)
        if record is not None:
            records.append(record)
    with _log_cache_lock:
        _log_file_cache[key] = (signature, records, truncated)
    return records, truncated


def iter_system_log_records() -> Iterator[dict[str, Any]]:
    """逐行流式遍历全部系统日志，供报表按时间范围统计且不构建整份内存缓存。"""
    for path in _system_log_files():
        try:
            with path.open("r", encoding="utf-8") as handle:
                for line in handle:
                    record = _parse_system_log_line(line)
                    if record is not None:
                        yield record
        except OSError:
            logger.exception("读取系统日志文件失败: %s", path)


_SYSTEM_LOG_MIN_UTC = datetime.min.replace(tzinfo=timezone.utc)


def _parse_system_log_timestamp(value: Any) -> datetime | None:
    """解析系统日志 ISO 时间；历史记录缺失时区时按 UTC 解释。"""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _normalize_system_log_timestamp(value: Any) -> str:
    """把系统日志时间统一为带 UTC 时区偏移的 ISO 字符串，无法解析时保留原值。"""
    parsed = _parse_system_log_timestamp(value)
    if parsed is None:
        return str(value or "")
    return parsed.isoformat()


def _load_system_logs() -> tuple[list[dict[str, Any]], bool]:
    global _log_load_signature, _log_load_records, _log_load_truncated
    paths = _system_log_files()
    signature_parts: list[tuple[str, int, int]] = []
    for path in paths:
        signature = file_signature(path)
        if signature is not None:
            signature_parts.append((str(path), signature[0], signature[1]))
    signature = tuple(signature_parts)
    with _log_cache_lock:
        if signature == _log_load_signature:
            return list(_log_load_records), _log_load_truncated
    logs: list[dict[str, Any]] = []
    truncated = False
    for path in paths:
        file_records, file_truncated = _read_system_log_file(path)
        logs.extend(file_records)
        truncated = truncated or file_truncated
    # 新记录在前
    logs.sort(
        key=lambda item: _parse_system_log_timestamp(item.get("timestamp"))
        or _SYSTEM_LOG_MIN_UTC,
        reverse=True,
    )
    active_keys = {item[0] for item in signature}
    with _log_cache_lock:
        _log_load_signature = signature
        _log_load_records = logs
        _log_load_truncated = truncated
        for key in list(_log_file_cache):
            if key not in active_keys:
                _log_file_cache.pop(key, None)
    return list(logs), truncated


def _system_log_item(record: dict[str, Any], seq: int) -> dict[str, Any]:
    return {
        "id": seq,
        "username": record.get("username") or "",
        "action": record.get("action") or "",
        "target_type": record.get("target_type") or "",
        "detail": record.get("detail") or {},
        "ip": record.get("ip") or "",
        "timestamp": _normalize_system_log_timestamp(record.get("timestamp")),
    }


# 对象类型中文名，与前端展示保持一致，搜索时同时匹配原始值与中文名
_SYSTEM_LOG_TARGET_LABELS = {
    "user": "用户",
    "network_device": "网络设备",
    "dhcp_server": "DHCP服务器",
    "command_template": "命令模板",
    "mac_whitelist": "MAC白名单",
    "ip_binding": "IP-MAC绑定",
    "international": "国际网权限",
    "radius_server_config": "RADIUS 服务器配置",
    "radius_builtin_config": "内置 RADIUS 配置",
    "radius_routing_config": "RADIUS 主备路由配置",
    "radius_external_server": "外部 RADIUS 服务器",
    "radius_nas_client": "RADIUS NAS 客户端",
    "radius_policy": "RADIUS 授权策略",
    "file_server": "文件服务器",
}

# 常用操作的中文描述，便于直接搜索页面详情列展示的中文文案
_SYSTEM_LOG_ACTION_LABELS = {
    "login": "登录",
    "logout": "退出登录",
    "device.create": "创建设备",
    "device.update": "更新设备",
    "device.delete": "删除设备",
    "template.create": "创建模板",
    "template.update": "更新模板",
    "template.delete": "删除模板",
    "collector.create": "创建采集模板",
    "collector.update": "更新采集模板",
    "collector.delete": "删除采集模板",
    "collection.create": "创建信息采集",
    "collection.edit": "编辑信息采集",
    "collection.delete": "删除信息采集",
    "collection.export": "导出采集结果",
    "batch_deploy.create": "创建批量下发",
    "batch_deploy.edit": "编辑批量下发",
    "batch_deploy.delete": "删除批量下发",
    "transfer.create": "创建文件传输",
    "transfer.edit": "编辑文件传输",
    "transfer.delete": "删除文件传输",
    "transfer.download": "下载传输文件",
    "config_check.run": "发起配置检查",
    "config_check.run_edit": "编辑配置检查",
    "config_check.run_delete": "删除检查记录",
    "config_check.rule_create": "创建检查规则",
    "config_check.rule_update": "编辑检查规则",
    "config_check.rule_delete": "删除检查规则",
    "scheduled_task.create": "创建定时任务",
    "scheduled_task.update": "更新定时任务",
    "scheduled_task.delete": "删除定时任务",
    "backup.create": "创建备份",
    "backup.download": "下载备份",
    "device.backup": "手动备份",
    "user.create": "创建用户",
    "user.update": "更新用户",
    "user.delete": "删除用户",
    "ldap.config_update": "更新 AD 域同步配置",
    "ldap.sync": "AD 域同步",
    "ldap.batch_update": "批量修改同步用户",
    "ldap.batch_delete": "批量删除同步用户",
    "settings.update": "更新设置",
    "ldap.sync_auto": "AD 域自动同步",
    "server_manage.radius.update": "更新 RADIUS 服务器配置",
    "server_manage.radius.builtin.update": "更新内置 RADIUS 配置",
    "server_manage.radius.failover.update": "更新 RADIUS 主备与回退配置",
    "server_manage.radius.external_server.create": "创建外部 RADIUS 服务器",
    "server_manage.radius.external_server.update": "更新外部 RADIUS 服务器",
    "server_manage.radius.external_server.delete": "删除外部 RADIUS 服务器",
    "server_manage.radius.external_server.probe": "发起外部 RADIUS 心跳探测",
    "server_manage.radius.nas_client.create": "创建 RADIUS NAS 客户端",
    "server_manage.radius.nas_client.update": "更新 RADIUS NAS 客户端",
    "server_manage.radius.nas_client.delete": "删除 RADIUS NAS 客户端",
    "server_manage.radius.auth_test": "发起 RADIUS 认证测试",
    "server_manage.radius.policy.create": "创建 RADIUS 授权策略",
    "server_manage.radius.policy.update": "更新 RADIUS 授权策略",
    "server_manage.radius.policy.delete": "删除 RADIUS 授权策略",
    "file_server.config_update": "更新文件服务器配置",
}


# 兼容历史系统日志：旧动作码按新动作码映射中文说明与搜索词，原始动作码仍保留展示
_LEGACY_SYSTEM_LOG_ACTION_PREFIXES = {
    "server_config.radius.": "server_manage.radius.",
}


def _normalize_system_log_action(action: str) -> str:
    """将历史系统日志动作码映射为当前动作码，便于统一展示与搜索。"""
    for old_prefix, new_prefix in _LEGACY_SYSTEM_LOG_ACTION_PREFIXES.items():
        if action.startswith(old_prefix):
            return new_prefix + action[len(old_prefix) :]
    return action


def _system_log_search_text(log: dict[str, Any]) -> str:
    detail = log.get("detail")
    if isinstance(detail, (dict, list)):
        try:
            detail_text = json.dumps(detail, ensure_ascii=False)
        except (TypeError, ValueError):
            detail_text = str(detail)
    else:
        detail_text = str(detail or "")
    target_type = str(log.get("target_type") or "")
    action = str(log.get("action") or "")
    normalized_action = _normalize_system_log_action(action)
    return " ".join(
        [
            action,
            normalized_action,
            _SYSTEM_LOG_ACTION_LABELS.get(normalized_action, ""),
            str(log.get("username") or ""),
            target_type,
            _SYSTEM_LOG_TARGET_LABELS.get(target_type, ""),
            detail_text,
            str(log.get("ip") or ""),
        ]
    ).lower()


@router.get("")
def list_system_logs(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=500),
    q: str = "",
    action: str = "",
    username: str = "",
    actions: str = Query("", description="逗号分隔的动作码白名单，仅返回命中项"),
    _: User = Depends(require_admin),
):
    logs, truncated = _load_system_logs()
    if actions.strip():
        # 页面只展示指定白名单动作码的日志；过滤必须发生在分页前，保证 total 与列表口径一致
        allowed_actions = {item.strip() for item in actions.split(",") if item.strip()}
        logs = [log for log in logs if str(log.get("action") or "") in allowed_actions]
    if q.strip():
        # 空格分隔多个关键词，所有关键词都命中才算匹配（可同时搜索操作、用户、详情等）
        keywords = [item for item in q.strip().lower().split() if item]
        logs = [
            log
            for log in logs
            if all(item in _system_log_search_text(log) for item in keywords)
        ]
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
    return {"items": items, "total": total, "truncated": truncated}
