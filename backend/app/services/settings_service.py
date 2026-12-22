"""运行期系统设置：数据库覆盖环境变量，并带短 TTL 缓存。"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any

from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.crypto import decrypt_value, encrypt_value
from app.core.db import SessionLocal
from app.models import SystemSetting, User

logger = logging.getLogger(__name__)
CACHE_TTL_SECONDS = 3.0
# 文件服务器配置由「服务器配置 → 文件服务器」独立接口维护，不再出现在系统设置接口中
FILE_SERVER_GROUP = "server_config_file_server"

SETTING_DEFINITIONS: list[dict[str, Any]] = [
    {
        "key": "device.ssh_connect_timeout",
        "group": "device",
        "group_label": "设备连接",
        "label": "SSH 连接超时（秒）",
        "type": "int",
        "default": 16,
        "min": 1,
        "max": 300,
        "description": "SSH 建立连接的超时时间，默认 16 秒。",
    },
    {
        "key": "device.telnet_connect_timeout",
        "group": "device",
        "group_label": "设备连接",
        "label": "Telnet 连接超时（秒）",
        "type": "int",
        "default": 2,
        "min": 1,
        "max": 300,
        "description": "Telnet 建立连接的超时时间，默认 2 秒。",
    },
    {
        "key": "device.command_timeout",
        "group": "device",
        "group_label": "设备连接",
        "label": "命令超时（秒）",
        "type": "int",
        "default": 60,
        "min": 1,
        "max": 1800,
        "description": "单条命令的读取超时时间，覆盖查看、读取完整配置、配置下发、提交与保存。",
    },
    {
        "key": "device.transfer_io_timeout",
        "group": "device",
        "group_label": "设备连接",
        "label": "文件传输超时（秒）",
        "type": "int",
        "default": 10,
        "min": 1,
        "max": 300,
        "description": "SCP / SFTP 通道空闲超时，超过该时间无任何收发即判定设备无响应，默认 10 秒。",
    },
    {
        "key": "device.discover_max_duration_hours",
        "group": "device",
        "group_label": "设备连接",
        "label": "自动发现最长执行时长（小时）",
        "type": "int",
        "default": 12,
        "min": 0,
        "max": 168,
        "description": "单次设备自动发现任务的最长运行时长（小时），默认 12 小时；超时后停止提交新目标并等待已开始的目标结束，0 表示不限制时长。",
    },
    {
        "key": "log.rotation",
        "group": "log",
        "group_label": "日志轮转",
        "label": "轮转方式",
        "type": "select",
        "default": "time",
        "options": ["time", "size", "time+size"],
        "description": "time = 按时间轮转；size = 按大小轮转；time+size = 时间或大小（任一条件先到即轮转）。保存后立即同步应用到 API、watchdog、独立服务、Celery 与前端日志，无需重启。",
    },
    {
        "key": "log.when",
        "group": "log",
        "group_label": "日志轮转",
        "label": "时间轮转周期",
        "type": "select",
        "default": "daily",
        "options": ["daily", "weekly", "monthly"],
        "description": "按时间轮转时的周期：daily=每天 00:00 轮转，weekly=每周一 00:00 轮转，monthly=每月 1 日 00:00 轮转。",
    },
    {
        "key": "log.max_bytes",
        "group": "log",
        "group_label": "日志轮转",
        "label": "单文件大小上限（字节）",
        "type": "int",
        "default": 1048576,
        "min": 1024,
        "max": 1073741824,
        "description": "按大小轮转或时间或大小轮转时使用；默认 1 MB（1048576 字节）。",
    },
    {
        "key": "log.backup_count",
        "group": "log",
        "group_label": "日志轮转",
        "label": "保留历史日志文件数",
        "type": "int",
        "default": 90,
        "min": 0,
        "max": 3650,
        "description": "所有类型日志（后端服务日志、前端日志、业务日志、任务日志、采集日志、系统日志）统一按此数量保留最近的日志文件/轮转备份，超出部分自动清理，0 表示不清理。",
    },
    {
        "key": "backup.retention_days",
        "group": "backup",
        "group_label": "备份保留",
        "label": "备份保留天数",
        "type": "int",
        "default": 90,
        "min": 0,
        "max": 3650,
        "description": "默认 90 天；0 表示不按天数清理；超过天数的备份会自动删除。",
    },
    {
        "key": "backup.retention_count",
        "group": "backup",
        "group_label": "备份保留",
        "label": "每台设备保留份数",
        "type": "int",
        "default": 20,
        "min": 0,
        "max": 10000,
        "description": "默认 20 份；0 表示不按份数清理；每台设备只保留最近的 N 份备份。",
    },
    {
        "key": "security.password_min_length",
        "group": "security",
        "group_label": "安全",
        "label": "密码最小长度",
        "type": "int",
        "default": 6,
        "min": 6,
        "max": 64,
        "description": "修改密码和创建用户时使用的最小密码长度；密码还需至少包含大写字母、小写字母、数字、特殊符号中的 2 种类型。",
    },
    {
        "key": "security.force_change_on_first_login",
        "group": "security",
        "group_label": "安全",
        "label": "新用户首次登录强制改密",
        "type": "bool",
        "default": True,
        "description": "管理员创建用户或重置密码后，用户登录时必须先修改密码。",
    },
    {
        "key": "security.danger_check_enabled",
        "group": "security",
        "group_label": "安全",
        "label": "高危命令检查",
        "type": "bool",
        "default": True,
        "description": "开启后，批量下发和设备执行命令在提交前会检查高危命令并二次确认；关闭后不再检查。",
    },
    {
        "key": "security.login_idle_hours",
        "group": "security",
        "group_label": "安全",
        "label": "登录保持时长（小时）",
        "type": "int",
        "default": 12,
        "min": 1,
        "max": 168,
        "description": "用户登录后，在该时长内打开页面或有操作会自动顺延；连续超过该时长无活动则登录失效，需要重新登录。",
    },
    {
        "key": "network.mac_whitelist_require_approval",
        "group": "network",
        "group_label": "业务工单",
        "label": "MAC白名单需要审批",
        "type": "bool",
        "default": False,
        "description": "开启后提交进入待审批；关闭后直接进入待下发。",
    },
    {
        "key": "network.ip_binding_require_approval",
        "group": "network",
        "group_label": "业务工单",
        "label": "IP-MAC绑定需要审批",
        "type": "bool",
        "default": False,
        "description": "开启后提交进入待审批；关闭后直接进入待下发。",
    },
    {
        "key": "network.international_require_approval",
        "group": "network",
        "group_label": "业务工单",
        "label": "国际网权限需要审批",
        "type": "bool",
        "default": True,
        "description": "开启后提交进入待审批；关闭后直接进入待下发。",
    },
    {
        "key": "network.mac_whitelist_deploy_confirm",
        "group": "network",
        "group_label": "业务工单",
        "label": "MAC白名单下发前确认",
        "type": "bool",
        "default": True,
        "description": "开启时管理员点击下发先预览命令；关闭时审批通过后自动下发。",
    },
    {
        "key": "network.ip_binding_deploy_confirm",
        "group": "network",
        "group_label": "业务工单",
        "label": "IP-MAC绑定下发前确认",
        "type": "bool",
        "default": True,
        "description": "开启时管理员点击下发先预览命令；关闭时审批通过后自动下发。",
    },
    {
        "key": "network.international_deploy_confirm",
        "group": "network",
        "group_label": "业务工单",
        "label": "国际网权限下发前确认",
        "type": "bool",
        "default": True,
        "description": "开启时管理员点击下发先预览命令；关闭时审批通过后自动下发。",
    },
    {
        "key": "network.mac_whitelist_approvers",
        "group": "network",
        "group_label": "业务工单",
        "label": "MAC白名单审批人",
        "type": "multi_select",
        "options_from": "approver_accounts",
        "default": "",
        "description": "可多选；留空表示全部审批用户可审批；admin 始终可审批。",
    },
    {
        "key": "network.ip_binding_approvers",
        "group": "network",
        "group_label": "业务工单",
        "label": "IP-MAC绑定审批人",
        "type": "multi_select",
        "options_from": "approver_accounts",
        "default": "",
        "description": "可多选；留空表示全部审批用户可审批；admin 始终可审批。",
    },
    {
        "key": "network.international_approvers",
        "group": "network",
        "group_label": "业务工单",
        "label": "国际网权限审批人",
        "type": "multi_select",
        "options_from": "approver_accounts",
        "default": "",
        "description": "可多选；留空表示全部审批用户可审批；admin 始终可审批。",
    },
    {
        "key": "network.dhcp_ps_timeout",
        "group": "network",
        "group_label": "业务工单",
        "label": "DHCP PowerShell 超时（秒）",
        "type": "int",
        "default": 60,
        "min": 1,
        "max": 600,
        "description": "DHCP 保留命令通过 PowerShell 执行的最长等待时间。",
    },
]

# 文件服务器（独立 FTP / TFTP 进程）配置项：由「服务器配置 → 文件服务器」独立接口维护
FILE_SERVER_SETTING_DEFINITIONS: list[dict[str, Any]] = [
    {
        "key": "server_config.file_server.root_dir",
        "group": FILE_SERVER_GROUP,
        "group_label": "文件服务器",
        "label": "共享根目录",
        "type": "str",
        "default": "file_server",
        "description": "FTP 与 TFTP 共用目录，支持上传 / 下载 / 覆盖；相对路径基于 DATA_DIR，也可填写绝对路径；保存后自动创建。",
    },
    {
        "key": "server_config.file_server.ftp_enabled",
        "group": FILE_SERVER_GROUP,
        "group_label": "文件服务器",
        "label": "启用 FTP 服务器",
        "type": "bool",
        "default": True,
        "description": "独立文件服务器进程中的 FTP 服务，默认开启，强制账号密码登录，禁止匿名访问；首次使用需先设置 FTP 密码；保存后由进程自动检测并重启。",
    },
    {
        "key": "server_config.file_server.ftp_port",
        "group": FILE_SERVER_GROUP,
        "group_label": "文件服务器",
        "label": "FTP 端口",
        "type": "int",
        "default": 21,
        "min": 1,
        "max": 65535,
        "description": "FTP 控制连接监听端口（TCP）；修改后文件服务器进程自动重启 FTP 服务，Docker 部署需同步调整端口映射。",
    },
    {
        "key": "server_config.file_server.ftp_username",
        "group": FILE_SERVER_GROUP,
        "group_label": "文件服务器",
        "label": "FTP 账号",
        "type": "str",
        "default": "netauto",
        "description": "FTP 登录账号；启用 FTP 时不能为空。",
    },
    {
        "key": "server_config.file_server.ftp_password",
        "group": FILE_SERVER_GROUP,
        "group_label": "文件服务器",
        "label": "FTP 密码",
        "type": "password",
        "default": "",
        "description": "启用 FTP 前必须设置；恢复默认并保存表示清空密码。",
    },
    {
        "key": "server_config.file_server.ftp_passive_ports",
        "group": FILE_SERVER_GROUP,
        "group_label": "文件服务器",
        "label": "FTP 被动端口范围",
        "type": "str",
        "default": "30000-30100",
        "description": "被动模式数据端口，格式 起始-结束 或单个端口；防火墙 / Docker 部署需放行相同范围。",
    },
    {
        "key": "server_config.file_server.tftp_enabled",
        "group": FILE_SERVER_GROUP,
        "group_label": "文件服务器",
        "label": "启用 TFTP 服务器",
        "type": "bool",
        "default": True,
        "description": "独立文件服务器进程中的 TFTP 服务（UDP，协议本身无认证），默认开启，文件访问范围限制在共享根目录内；保存后由进程自动检测并重启。",
    },
    {
        "key": "server_config.file_server.tftp_port",
        "group": FILE_SERVER_GROUP,
        "group_label": "文件服务器",
        "label": "TFTP 端口（UDP）",
        "type": "int",
        "default": 69,
        "min": 1,
        "max": 65535,
        "description": "TFTP 监听端口（UDP）；修改后文件服务器进程自动重启 TFTP 服务，Docker 部署需同步调整端口映射。",
    },
]

SYSTEM_DEFINITION_BY_KEY = {item["key"]: item for item in SETTING_DEFINITIONS}
FILE_SERVER_DEFINITION_BY_KEY = {
    item["key"]: item for item in FILE_SERVER_SETTING_DEFINITIONS
}
# 合并索引：公共配置读取与报表等模块按 key 取默认值
DEFINITION_BY_KEY = {
    **SYSTEM_DEFINITION_BY_KEY,
    **FILE_SERVER_DEFINITION_BY_KEY,
}

_ATTR_MAP = {
    "device.ssh_connect_timeout": "ssh_connect_timeout",
    "device.telnet_connect_timeout": "telnet_connect_timeout",
    "device.command_timeout": "command_timeout",
    "device.transfer_io_timeout": "transfer_io_timeout",
    "device.discover_max_duration_hours": "discover_max_duration_hours",
    "backup.retention_days": "backup_retention_days",
    "backup.retention_count": "backup_retention_count",
    "security.password_min_length": "password_min_length",
    "security.force_change_on_first_login": "force_change_on_first_login",
    "security.danger_check_enabled": "danger_check_enabled",
    "security.login_idle_hours": "refresh_token_expire_hours",
    "log.rotation": "log_rotation",
    "log.when": "log_when",
    "log.max_bytes": "log_max_bytes",
    "log.backup_count": "log_backup_count",
}

_cache_at = 0.0
_cache_settings: Settings | None = None
# 缓存读写锁与版本号：避免并发加载旧值与失效操作交错，写回时版本变化则放弃旧快照
_cache_lock = threading.Lock()
_cache_version = 0


def invalidate_runtime_cache() -> None:
    global _cache_at, _cache_settings, _cache_version
    with _cache_lock:
        _cache_version += 1
        _cache_at = 0.0
        _cache_settings = None


def _read_values(db: Session) -> dict[str, Any]:
    return {row.key: row.value for row in db.query(SystemSetting).all()}


def _approver_account_options(db: Session) -> list[str]:
    """审批人下拉选项：仅包含 approver 角色的账号，不包含 admin。"""
    rows = (
        db.query(User.username)
        .filter(User.role == "approver")
        .order_by(User.username.asc())
        .all()
    )
    return [row[0] for row in rows if row[0]]


def _build_setting_items(
    db: Session, definitions: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """按配置定义组装返回项：解析密码明文与下拉选项，系统设置与文件服务器共用。"""
    stored = _read_values(db)
    items: list[dict[str, Any]] = []
    for definition in definitions:
        item = dict(definition)
        if definition.get("type") == "password":
            # 仅管理员设置接口返回明文供页面掩码展示与点击眼睛查看，日志中不记录
            raw_value = stored.get(definition["key"])
            item["has_value"] = bool(raw_value)
            item["value"] = ""
            if raw_value:
                try:
                    item["value"] = decrypt_value(str(raw_value))
                except Exception:
                    logger.exception("解密系统设置密码失败: %s", definition["key"])
            items.append(item)
            continue
        options = definition.get("options") or []
        if definition.get("options_from") == "approver_accounts":
            options = _approver_account_options(db)
            item["options"] = options
        value = stored.get(definition["key"], definition["default"])
        if definition.get("type") == "multi_select":
            # 审批人多选按逗号分隔保存，仅保留当前审批角色账号中仍存在的项
            raw_parts = str(value or "").replace("，", ",").split(",")
            selected = [part.strip() for part in raw_parts if part.strip()]
            value = ",".join(dict.fromkeys(name for name in selected if name in options))
        elif options and value not in options:
            value = definition["default"]
        item["value"] = value
        items.append(item)
    return items


def get_settings_items(db: Session) -> list[dict[str, Any]]:
    """系统设置页面配置项（不含文件服务器配置）。"""
    return _build_setting_items(db, SETTING_DEFINITIONS)


def get_file_server_items(db: Session) -> list[dict[str, Any]]:
    """「服务器配置 → 文件服务器」页面配置项。"""
    return _build_setting_items(db, FILE_SERVER_SETTING_DEFINITIONS)


def get_public_settings(db: Session, user: Any = None) -> dict[str, Any]:
    stored = _read_values(db)

    def value(key: str) -> Any:
        return stored.get(key, DEFINITION_BY_KEY[key]["default"])

    from app.services.network.config import network_public_settings

    return {
        "password_min_length": int(value("security.password_min_length")),
        "force_change_on_first_login": bool(
            value("security.force_change_on_first_login")
        ),
        "danger_check_enabled": bool(value("security.danger_check_enabled")),
        "network": network_public_settings(db, user),
    }


def _coerce_value(definition: dict[str, Any], value: Any) -> Any:
    kind = definition["type"]
    if kind == "bool":
        if isinstance(value, bool):
            return value
        raise ValueError(f"{definition['label']} 必须是布尔值")
    if kind == "int":
        if isinstance(value, bool):
            raise ValueError(f"{definition['label']} 必须是整数")
        try:
            parsed = int(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{definition['label']} 必须是整数") from exc
        minimum = definition.get("min")
        maximum = definition.get("max")
        if minimum is not None and parsed < minimum:
            raise ValueError(f"{definition['label']} 不能小于 {minimum}")
        if maximum is not None and parsed > maximum:
            raise ValueError(f"{definition['label']} 不能大于 {maximum}")
        return parsed
    if kind == "select":
        normalized = str(value)
        options = definition.get("options") or []
        if normalized not in options:
            raise ValueError(f"{definition['label']} 必须是以下之一: {', '.join(options)}")
        return normalized
    if kind == "str":
        return str(value)
    if kind == "password":
        if not isinstance(value, str):
            raise ValueError(f"{definition['label']} 必须是字符串")
        if len(value) > 128:
            raise ValueError(f"{definition['label']} 不能超过 128 个字符")
        return value
    return value


def _save_setting_values(
    db: Session,
    definitions: dict[str, dict[str, Any]],
    values: dict[str, Any],
    username: str,
) -> None:
    """校验并保存一组配置项，密码留空保持原值、传 null 表示清空。"""
    for key, raw_value in values.items():
        definition = definitions.get(key)
        if definition is None:
            raise ValueError(f"未知配置项: {key}")
        row = db.get(SystemSetting, key)
        if definition.get("type") == "password":
            if raw_value is None:
                # 明确传 null 表示清空密码（前端「恢复默认」后保存）
                if row is not None:
                    db.delete(row)
                continue
            if raw_value == "":
                # 留空保存表示保持已有密码，避免编辑其他字段时误清空
                continue
            value = encrypt_value(_coerce_value(definition, raw_value))
        else:
            if raw_value is None:
                if row is not None:
                    db.delete(row)
                continue
            value = _coerce_value(definition, raw_value)
        if row is None:
            row = SystemSetting(
                key=key,
                value=value,
                group_name=definition["group"],
                updated_by=username,
            )
            db.add(row)
        else:
            row.value = value
            row.group_name = definition["group"]
            row.updated_by = username
    db.commit()
    invalidate_runtime_cache()
    try:
        from app.core.log_setup import setup_logging

        setup_logging(runtime=True)
    except Exception:
        # 日志重配置失败不应阻止设置保存
        pass


def update_settings(
    db: Session, values: dict[str, Any], username: str = ""
) -> list[dict[str, Any]]:
    """保存「系统设置」页面的运行期配置，不接受文件服务器配置项。"""
    _save_setting_values(db, SYSTEM_DEFINITION_BY_KEY, values, username)
    return get_settings_items(db)


def update_file_server_settings(
    db: Session, values: dict[str, Any], username: str = ""
) -> list[dict[str, Any]]:
    """保存文件服务器配置；独立文件服务器进程会轮询数据库自动应用最新配置。"""
    _save_setting_values(db, FILE_SERVER_DEFINITION_BY_KEY, values, username)
    return get_file_server_items(db)


def get_runtime_settings(db: Session | None = None) -> Settings:
    """返回环境变量 + 数据库覆盖后的有效配置。"""
    global _cache_at, _cache_settings
    now = time.monotonic()
    with _cache_lock:
        if _cache_settings is not None and now - _cache_at < CACHE_TTL_SECONDS:
            return _cache_settings.model_copy(deep=True)
        version = _cache_version

    own_session = db is None
    session = db or SessionLocal()
    try:
        stored = _read_values(session)
    finally:
        if own_session:
            session.close()

    runtime = get_settings().model_copy(deep=True)
    for key, attr in _ATTR_MAP.items():
        if key in stored and stored[key] is not None:
            setattr(runtime, attr, stored[key])
    with _cache_lock:
        # 加载期间若发生缓存失效（设置保存），不写回旧快照
        if _cache_version == version:
            _cache_at = time.monotonic()
            _cache_settings = runtime
    return runtime.model_copy(deep=True)
