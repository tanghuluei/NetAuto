"""运行日志只读聚合服务：解析 logs/backend.log 下各后端服务的当前活跃日志并提取关键信息。

设计约束：
- 只读取日志文件，不写入数据库、不生成新日志文件，日志文件仍是唯一数据源；
- 兼容统一格式（时间 级别 logger - 内容）、Celery 格式（[时间: 级别/进程] 内容）
  与 Uvicorn 控制台格式（INFO:/WARNING: 内容），多行异常堆栈合并到同一条记录；
- 仅保留关键信息：WARNING / ERROR / CRITICAL 全保留；INFO 仅保留服务启停、看门狗
  进程退出拉起 / 启动失败重试 / API 代码变更重启 / 手动重启、应用内自愈主动退出、
  运行模式变化等关键事件；过滤访问日志、健康检查 / Celery 心跳正常汇总、Celery 任务
  逐条 received/succeeded 与 Beat 逐条调度等刷屏噪音；
- 按文件 mtime/size 做内存缓存，文件未变化时不重复解析；筛选分页仅在内存中进行。
"""

from __future__ import annotations

import re
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from app.core.config import get_settings
from app.core.log_setup import BACKEND_LOG_DIR_NAME, BACKEND_LOG_SERVICES, file_signature
from app.core.timeutil import local_tz

# 运行日志服务显示名，与后端服务标识一一对应
RUNTIME_LOG_SERVICE_LABELS: dict[str, str] = {
    "api": "API 服务",
    "file-server": "文件服务器",
    "radius-server": "RADIUS 服务器",
    "celery-worker": "Celery Worker",
    "celery-beat": "Celery Beat",
    "watchdog": "看门狗",
}

# 日志级别中文展示；底层仍保留标准英文级别码
_RUNTIME_LOG_LEVEL_LABELS: dict[str, str] = {
    "DEBUG": "调试",
    "INFO": "信息",
    "WARNING": "警告",
    "ERROR": "错误",
    "CRITICAL": "严重",
}

# 兼容历史 / 第三方日志中的级别别名
_RUNTIME_LOG_LEVEL_ALIASES: dict[str, str] = {
    "WARN": "WARNING",
    "FATAL": "CRITICAL",
}

# 允许的级别筛选取值：warning 仅警告，error 包含错误与严重
_RUNTIME_LOG_LEVEL_FILTERS = {
    "warning": ("WARNING",),
    "warn": ("WARNING",),
    "error": ("ERROR", "CRITICAL"),
    "critical": ("ERROR", "CRITICAL"),
}

# 终端颜色控制符清理，避免日志中的 ANSI 转义序列进入页面
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")

# 单条日志展示最大字符数：异常超长堆栈截断，防止接口响应和页面渲染过慢
_MAX_MESSAGE_CHARS = 20000

# 统一日志格式：2026-12-29 15:46:56,992 WARNING app.main - 消息
_STANDARD_HEADER_RE = re.compile(
    r"^(?P<date>\d{4}-\d{2}-\d{2})[ T]"
    r"(?P<time>\d{2}:\d{2}:\d{2})(?:[,.](?P<fraction>\d{1,6}))?(?P<tz>Z|[+-]\d{2}:?\d{2})?\s+"
    r"(?P<level>DEBUG|INFO|WARNING|WARN|ERROR|CRITICAL|FATAL)\s+"
    r"(?P<logger>\S+)\s+-\s?(?P<message>.*)$"
)

# Celery 格式：[2026-12-29 15:56:00,026: INFO/MainProcess] 消息
_CELERY_HEADER_RE = re.compile(
    r"^\[(?P<date>\d{4}-\d{2}-\d{2})[ T]"
    r"(?P<time>\d{2}:\d{2}:\d{2})(?:[,.](?P<fraction>\d{1,6}))?(?P<tz>Z|[+-]\d{2}:?\d{2})?:\s*"
    r"(?P<level>DEBUG|INFO|WARNING|WARN|ERROR|CRITICAL|FATAL)/"
    r"(?P<logger>[^\]]+)\]\s?(?P<message>.*)$"
)

# Uvicorn 默认控制台格式（无时间戳）：INFO:     Uvicorn running on ...
# 这类行由 Uvicorn 直接输出到标准流，经通道写入服务日志后没有统一时间戳前缀，
# 解析时继承上一条带时间戳记录的时间用于排序和展示。
_UVICORN_CONSOLE_HEADER_RE = re.compile(
    r"^(?P<level>DEBUG|INFO|WARNING|WARN|ERROR|CRITICAL|FATAL):\s+(?P<message>.*)$"
)

# Uvicorn 访问日志正文兜底匹配（即使 logger 字段变化也能识别）
_ACCESS_LOG_MESSAGE_RE = re.compile(
    r'^\S+\s+-\s+"(?:GET|POST|PUT|DELETE|PATCH|HEAD|OPTIONS)\s+.+\s+HTTP/\d(?:\.\d)?"\s+\d{3}'
)

# Celery 任务逐条接收 / 成功日志属于刷屏噪音
_CELERY_TASK_NOISE_RE = re.compile(
    r"^Task\s+\S+\[[^\]]+\]\s+(?:received|succeeded in .*)$"
)

# Celery Beat 每分钟调度投递日志属于刷屏噪音
_CELERY_SCHEDULER_NOISE_RE = re.compile(
    r"^(?:Scheduler:\s*Sending due task|beat:\s*Sending due task)\b"
)

# 健康检查 / Celery 心跳小时汇总中的异常次数，用于区分正常汇总与异常汇总
_HEARTBEAT_ABNORMAL_RE = re.compile(r"异常\s*(\d+)\s*次")

# 心跳汇总日志标识：正常无异常时即使被 Celery 包装成 WARNING 也按噪音过滤
_HEARTBEAT_LOGGERS = ("app.health_access", "app.celery_heartbeat")

# 关键 INFO 事件匹配：服务启停、配置热重载、运行模式与 Celery 恢复、看门狗生命周期与重启等
_KEY_INFO_RE = re.compile(
    "|".join(
        (
            # API / Uvicorn 生命周期
            r"application startup complete",
            r"application shutdown complete",
            r"application startup failed",
            r"waiting for application startup",
            r"waiting for application shutdown",
            r"started server process",
            r"finished server process",
            r"uvicorn running on",
            r"shutting down",
            # 运行模式 / 任务模式与 Celery 降级恢复
            r"celery 运行模式已启用",
            r"任务模式",
            r"celery 运行恢复",
            r"celery 已恢复",
            r"本地回退任务已排空",
            # Celery Worker / Beat 启动与消息代理连接
            r"celery@\S+\s+ready\.?",
            r"connected to (?:redis|amqp)",
            r"beat:\s*starting",
            r"beat:\s*shutting down",
            r"warm shutdown",
            r"cold shutdown",
            # 任务失败 / 重试 / 降级回退（INFO 级别时也保留）
            r"task\s+\S+\[[^\]]+\]\s+(?:retry\b|raised unexpected)",
            r"任务(?:执行|派发|提交|运行)?失败",
            r"任务重试|开始重试|重试任务|重新等待重试",
            r"回退(?:到|至)?本地|降级为(?:进程内|本地)",
            # 独立服务（文件服务器 / RADIUS）生命周期与配置热重载
            r"服务已启动",
            r"服务已停止",
            r"服务启动失败",
            r"配置已应用",
            r"热重载成功",
            r"监听地址变更",
            r"收到信号",
            r"准备停止",
            # 看门狗服务启动、停止、启动就绪、进程退出拉起、API 代码变更重启与计数重置
            r"已启动",
            r"api 启动就绪",
            r"正在停止",
            r"收到停止信号",
            r"检测到看门狗停止请求",
            r"收到手动重启请求",
            r"重启完成",
            r"检测到 api 代码文件变更",
            r"api 代码变更防抖结束",
            r"已全部停止",
            r"看门狗退出",
            r"连续稳定运行",
            r"自动拉起退避层级",
            r"窗口计数已重置",
        )
    ),
    re.IGNORECASE,
)


def _normalize_level(raw_level: str) -> str:
    """统一日志级别码：WARN 归并为 WARNING，FATAL 归并为 CRITICAL。"""
    level = (raw_level or "INFO").strip().upper()
    return _RUNTIME_LOG_LEVEL_ALIASES.get(level, level)


def _timestamp_parts(
    date: str, time_text: str, fraction: str | None, tz_text: str | None = None
) -> tuple[str, str]:
    """把日志中的时间规范为带时区的 ISO 时间与 UTC 固定格式排序键。

    - 日志行带时区偏移（新格式）时按该偏移解析；历史日志不带时区时按系统配置时区补全；
    - 返回值统一转换为系统配置时区的 ISO 8601（含偏移），排序键统一为 UTC 微秒字符串，
      既保证接口时间始终带时区，也保证不同时区/变长小数时间可直接排序；
    - 非法日期返回空串，由调用方降级为无时间戳续行。
    """
    padded_fraction = (fraction or "0")[:6].ljust(6, "0")
    try:
        naive = datetime.strptime(f"{date} {time_text}", "%Y-%m-%d %H:%M:%S").replace(
            microsecond=int(padded_fraction)
        )
        if tz_text:
            zone = tz_text.strip().upper()
            if zone == "Z":
                tzinfo = timezone.utc
            else:
                sign = 1 if zone[0] == "+" else -1
                digits = zone[1:].replace(":", "")
                offset = timedelta(hours=int(digits[:2]), minutes=int(digits[2:4]))
                tzinfo = timezone(sign * offset)
            parsed = naive.replace(tzinfo=tzinfo)
        else:
            # 历史日志仅记录本地时间，按系统配置时区解释
            parsed = naive.replace(tzinfo=local_tz())
    except (TypeError, ValueError):
        return "", ""
    local_dt = parsed.astimezone(local_tz())
    sort_key = parsed.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")
    return local_dt.isoformat(timespec="microseconds"), sort_key


def _parse_header(line: str) -> dict[str, str] | None:
    """解析一条日志记录头，返回时间、级别、logger 与正文；续行返回 None。"""
    match = _STANDARD_HEADER_RE.match(line)
    if match:
        timestamp, sort_key = _timestamp_parts(
            match.group("date"),
            match.group("time"),
            match.group("fraction"),
            match.group("tz"),
        )
        if not sort_key:
            return None
        return {
            "timestamp": timestamp,
            "sort_key": sort_key,
            "level": _normalize_level(match.group("level")),
            "logger": match.group("logger"),
            "message": match.group("message"),
        }
    match = _CELERY_HEADER_RE.match(line)
    if match:
        timestamp, sort_key = _timestamp_parts(
            match.group("date"),
            match.group("time"),
            match.group("fraction"),
            match.group("tz"),
        )
        if not sort_key:
            return None
        return {
            "timestamp": timestamp,
            "sort_key": sort_key,
            "level": _normalize_level(match.group("level")),
            "logger": match.group("logger").strip(),
            "message": match.group("message"),
        }
    match = _UVICORN_CONSOLE_HEADER_RE.match(line)
    if match:
        # 无时间戳的 Uvicorn 控制台行由调用方继承上一条记录时间
        return {
            "timestamp": "",
            "sort_key": "",
            "level": _normalize_level(match.group("level")),
            "logger": "uvicorn",
            "message": match.group("message"),
        }
    return None


def _is_heartbeat_summary(logger_name: str, message: str) -> bool:
    """判断是否为健康检查 / Celery 心跳小时汇总日志（包含 Celery 包装后的文本）。"""
    if logger_name in _HEARTBEAT_LOGGERS:
        return True
    return any(name in message for name in _HEARTBEAT_LOGGERS)


def _heartbeat_summary_is_abnormal(message: str) -> bool:
    """心跳 / 健康检查汇总仅在出现异常计数或失败字样时视为关键信息。"""
    match = _HEARTBEAT_ABNORMAL_RE.search(message)
    if match:
        return int(match.group(1)) > 0
    return any(token in message for token in ("失败", "异常", "错误", "ERROR", "WARNING", "CRITICAL"))


def is_key_runtime_log(service: str, level: str, logger_name: str, message: str) -> bool:
    """判断一条运行日志是否属于需要在“运行日志”中展示的关键信息。

    规则：
    1. 健康检查 / Celery 心跳小时汇总在无异常时过滤（避免 Celery 以 WARNING 包装正常
       INFO 汇总造成误展示），出现异常时保留；
    2. WARNING / ERROR / CRITICAL 一律保留；
    3. INFO 仅保留关键生命周期与恢复事件；DEBUG 及其他级别不作为关键信息；
    4. 过滤 Uvicorn 访问日志、Celery 任务逐条 received / succeeded 与 Beat 调度刷屏。
    """
    text = (message or "").strip()
    if _is_heartbeat_summary(logger_name, text):
        return _heartbeat_summary_is_abnormal(text)
    if level in ("WARNING", "ERROR", "CRITICAL"):
        return True
    if level != "INFO":
        return False
    if logger_name == "uvicorn.access" or _ACCESS_LOG_MESSAGE_RE.match(text):
        return False
    if _CELERY_TASK_NOISE_RE.match(text) or _CELERY_SCHEDULER_NOISE_RE.match(text):
        return False
    return bool(_KEY_INFO_RE.search(text))


def _parse_service_log(path: Path, service: str) -> list[dict[str, Any]]:
    """解析单个服务日志文件，合并多行记录并仅返回关键信息，按时间倒序排列。"""
    entries: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    current_lines: list[str] = []
    last_timestamp = ""
    last_sort_key = ""

    def flush_current() -> None:
        nonlocal current, current_lines
        if current is None:
            return
        if current["level"] == "INFO":
            # INFO 关键事件只保留首行正文，避免 Celery 启动横幅等无时间戳续行混入关键信息
            message = current_lines[0].strip() if current_lines else ""
        else:
            # 警告 / 错误保留异常堆栈等续行，多行内容完整展示便于排查
            message = "\n".join(current_lines).strip()
        if len(message) > _MAX_MESSAGE_CHARS:
            # 限制单条展示长度，避免异常超长堆栈拖慢页面渲染
            message = message[:_MAX_MESSAGE_CHARS] + "\n...(内容过长，已截断)"
        if is_key_runtime_log(service, current["level"], current["logger"], message):
            current["message"] = message
            entries.append(current)
        current = None
        current_lines = []

    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for raw_line in handle:
                line = _ANSI_ESCAPE_RE.sub("", raw_line.rstrip("\r\n"))
                # 兼容多进程管道写入偶发的行首空格（如被前导空格包裹的时间戳日志）
                header = _parse_header(line.lstrip())
                if header is not None:
                    flush_current()
                    if header["sort_key"]:
                        last_timestamp = header["timestamp"]
                        last_sort_key = header["sort_key"]
                    timestamp = header["timestamp"] or last_timestamp
                    sort_key = header["sort_key"] or last_sort_key
                    if not sort_key:
                        # 文件开头缺少可继承时间戳的孤立行，跳过避免产生无法排序的脏记录
                        continue
                    level = header["level"]
                    current = {
                        "timestamp": timestamp,
                        "level": level,
                        "level_label": _RUNTIME_LOG_LEVEL_LABELS.get(level, level),
                        "service": service,
                        "service_label": RUNTIME_LOG_SERVICE_LABELS.get(service, service),
                        "logger": header["logger"],
                        "message": "",
                        "_sort_key": sort_key,
                    }
                    current_lines = [header["message"]]
                elif current is not None:
                    # 异常堆栈等续行归入上一条记录，保持内部行序不变
                    current_lines.append(line)
    except OSError:
        return []
    flush_current()
    # 最新在前；同一时间戳保持文件中的先后顺序（新写入记录在前）
    entries.sort(key=lambda item: item["_sort_key"], reverse=True)
    return entries


# 运行日志按文件 mtime/size 缓存解析结果；整组文件签名不变时直接复用合并排序结果
_runtime_file_cache: dict[str, tuple[tuple[int, int], list[dict[str, Any]]]] = {}
_runtime_load_signature: tuple[tuple[str, int, int], ...] | None = None
_runtime_load_entries: list[dict[str, Any]] = []
_runtime_cache_lock = threading.Lock()


def clear_runtime_log_cache() -> None:
    """清空内存解析缓存（测试切换日志目录时使用，不涉及数据库）。"""
    global _runtime_load_signature, _runtime_load_entries
    with _runtime_cache_lock:
        _runtime_file_cache.clear()
        _runtime_load_signature = None
        _runtime_load_entries = []


def _runtime_log_files() -> list[tuple[str, Path]]:
    """返回 6 个后端服务当前活跃日志文件路径（不创建目录、不访问数据库）。"""
    base = get_settings().log_path / BACKEND_LOG_DIR_NAME
    return [
        (service, base / service / f"{service}.log")
        for service in BACKEND_LOG_SERVICES
    ]


def _load_runtime_logs() -> list[dict[str, Any]]:
    """加载全部服务的关键运行日志（带内存缓存），按时间倒序返回。"""
    global _runtime_load_signature, _runtime_load_entries
    file_infos: list[tuple[str, Path, tuple[int, int]]] = []
    signature_parts: list[tuple[str, int, int]] = []
    for service, path in _runtime_log_files():
        signature = file_signature(path)
        if signature is None:
            continue
        signature_parts.append((str(path), signature[0], signature[1]))
        file_infos.append((service, path, signature))
    signature = tuple(signature_parts)
    with _runtime_cache_lock:
        if signature == _runtime_load_signature:
            return list(_runtime_load_entries)

    entries: list[dict[str, Any]] = []
    active_keys: set[str] = set()
    for service, path, file_sig in file_infos:
        key = str(path)
        active_keys.add(key)
        with _runtime_cache_lock:
            cached = _runtime_file_cache.get(key)
            cached_entries = cached[1] if cached is not None and cached[0] == file_sig else None
        if cached_entries is None:
            cached_entries = _parse_service_log(path, service)
            with _runtime_cache_lock:
                _runtime_file_cache[key] = (file_sig, cached_entries)
        entries.extend(cached_entries)
    # Python 排序稳定：相同时间戳保留服务顺序与文件内新→旧顺序
    entries.sort(key=lambda item: item["_sort_key"], reverse=True)
    with _runtime_cache_lock:
        _runtime_load_signature = signature
        _runtime_load_entries = entries
        for key in list(_runtime_file_cache):
            if key not in active_keys:
                _runtime_file_cache.pop(key, None)
    return list(entries)


def _runtime_entry_search_text(entry: dict[str, Any]) -> str:
    """拼接可用于关键词检索的字段，包含服务与级别中文名。"""
    return " ".join(
        (
            str(entry.get("timestamp") or ""),
            str(entry.get("level") or ""),
            str(entry.get("level_label") or ""),
            str(entry.get("service") or ""),
            str(entry.get("service_label") or ""),
            str(entry.get("logger") or ""),
            str(entry.get("message") or ""),
        )
    ).lower()


def _runtime_item(entry: dict[str, Any], seq: int) -> dict[str, Any]:
    """组装返回给前端的运行日志条目，隐藏内部排序字段。"""
    return {
        "id": seq,
        "timestamp": entry.get("timestamp") or "",
        "level": entry.get("level") or "INFO",
        "level_label": entry.get("level_label") or entry.get("level") or "",
        "service": entry.get("service") or "",
        "service_label": entry.get("service_label") or entry.get("service") or "",
        "logger": entry.get("logger") or "",
        "message": entry.get("message") or "",
    }


def read_runtime_logs(
    page: int = 1,
    page_size: int = 20,
    keyword: str | None = None,
    service: str | None = None,
    level: str | None = None,
) -> dict[str, Any]:
    """按页码读取关键运行日志：最新在前，先按服务 / 级别 / 关键词筛选再分页。

    只读日志文件并在内存中转换，不写入数据库；未知服务或级别抛出 ValueError
    由接口层转换为 400 响应，避免静默返回错误数据。
    """
    target_service = (service or "").strip()
    if target_service and target_service not in RUNTIME_LOG_SERVICE_LABELS:
        raise ValueError("未知的日志服务")
    target_level = (level or "").strip().lower()
    if target_level and target_level not in _RUNTIME_LOG_LEVEL_FILTERS:
        raise ValueError("未知的日志级别")

    entries = _load_runtime_logs()
    if target_service:
        entries = [item for item in entries if item.get("service") == target_service]
    if target_level:
        allowed_levels = _RUNTIME_LOG_LEVEL_FILTERS[target_level]
        entries = [item for item in entries if item.get("level") in allowed_levels]

    keyword_text = (keyword or "").strip()
    if keyword_text:
        # 空格分隔多个关键词，全部命中才匹配（与系统日志检索规则一致）
        keywords = [item.lower() for item in keyword_text.split() if item]
        entries = [
            item
            for item in entries
            if all(word in _runtime_entry_search_text(item) for word in keywords)
        ]

    total = len(entries)
    page = max(1, int(page or 1))
    page_size = min(max(1, int(page_size or 20)), 500)
    start = (page - 1) * page_size
    items = [
        _runtime_item(entry, start + index + 1)
        for index, entry in enumerate(entries[start : start + page_size])
    ]
    return {"items": items, "total": total}
