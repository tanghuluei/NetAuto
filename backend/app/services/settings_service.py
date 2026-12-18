"""运行期系统设置：数据库覆盖环境变量，并带短 TTL 缓存。"""

from __future__ import annotations

import logging
import time
from typing import Any

from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.crypto import encrypt_value
from app.core.db import SessionLocal
from app.models import SystemSetting, User

logger = logging.getLogger(__name__)
CACHE_TTL_SECONDS = 3.0

SETTING_DEFINITIONS: list[dict[str, Any]] = [
    {
        "key": "device.connect_timeout",
        "group": "device",
        "group_label": "设备连接",
        "label": "连接超时（秒）",
        "type": "int",
        "default": 10,
        "min": 1,
        "max": 300,
        "description": "SSH/Telnet 建立连接的超时时间。",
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
        "description": "单条 show/exec 命令的读取超时时间。",
    },
    {
        "key": "device.config_timeout",
        "group": "device",
        "group_label": "设备连接",
        "label": "配置超时（秒）",
        "type": "int",
        "default": 180,
        "min": 1,
        "max": 3600,
        "description": "读取完整配置、下发配置和保存配置的超时时间。",
    },
    {
        "key": "task.default_max_concurrency",
        "group": "task",
        "group_label": "任务执行",
        "label": "默认并发数",
        "type": "int",
        "default": 20,
        "min": 1,
        "max": 200,
        "description": "批量下发时默认填入的并发数。",
    },
    {
        "key": "task.default_stop_on_error",
        "group": "task",
        "group_label": "任务执行",
        "label": "默认失败即停",
        "type": "bool",
        "default": True,
        "description": "批量下发时，设备命令报错是否停止下发该设备的后续命令；连接异常不会跳过其他设备。",
    },
    {
        "key": "task.backup_before_deploy",
        "group": "task",
        "group_label": "任务执行",
        "label": "下发前自动备份",
        "type": "bool",
        "default": True,
        "description": "仅对批量下发生效：实际写入设备前自动保存当前配置，失败时可尝试回滚。采集、定时任务不涉及。",
    },
    {
        "key": "poll.batch_deploy_interval",
        "group": "poll",
        "group_label": "页面刷新",
        "label": "批量下发轮询间隔（秒）",
        "type": "int",
        "default": 5,
        "min": 1,
        "max": 120,
        "description": "前端批量下发列表/详情的自动刷新间隔。",
    },
    {
        "key": "poll.collection_interval",
        "group": "poll",
        "group_label": "页面刷新",
        "label": "采集任务轮询间隔（秒）",
        "type": "int",
        "default": 5,
        "min": 1,
        "max": 120,
        "description": "前端采集运行记录的自动刷新间隔。",
    },
    {
        "key": "poll.dashboard_interval",
        "group": "poll",
        "group_label": "页面刷新",
        "label": "仪表盘刷新间隔（秒）",
        "type": "int",
        "default": 30,
        "min": 5,
        "max": 600,
        "description": "前端仪表盘统计的自动刷新间隔。",
    },
    {
        "key": "log.rotation",
        "group": "log",
        "group_label": "日志轮转",
        "label": "轮转方式",
        "type": "select",
        "default": "time",
        "options": ["time", "size", "time+size"],
        "description": "time = 按时间轮转；size = 按大小轮转；time+size = 同时。保存后立即应用。",
    },
    {
        "key": "log.when",
        "group": "log",
        "group_label": "日志轮转",
        "label": "时间轮转周期",
        "type": "select",
        "default": "weekly",
        "options": ["weekly", "monthly"],
        "description": "按时间轮转时的周期：weekly=每周一 00:00 轮转，monthly=每月 1 日 00:00 轮转。",
    },
    {
        "key": "log.max_bytes",
        "group": "log",
        "group_label": "日志轮转",
        "label": "单文件大小上限（字节）",
        "type": "int",
        "default": 10485760,
        "min": 1024,
        "max": 1073741824,
        "description": "按大小轮转时使用；默认 10 MB。",
    },
    {
        "key": "log.backup_count",
        "group": "log",
        "group_label": "日志轮转",
        "label": "保留历史日志文件数",
        "type": "int",
        "default": 14,
        "min": 0,
        "max": 3650,
        "description": "所有类型日志（应用日志、任务日志、采集日志、系统日志）统一按此数量保留最近的日志文件，超出部分自动清理；0 表示不清理。",
    },
    {
        "key": "backup.retention_days",
        "group": "backup",
        "group_label": "备份保留",
        "label": "备份保留天数",
        "type": "int",
        "default": 0,
        "min": 0,
        "max": 3650,
        "description": "0 表示不按天数清理；超过天数的备份会自动删除。",
    },
    {
        "key": "backup.retention_count",
        "group": "backup",
        "group_label": "备份保留",
        "label": "每台设备保留份数",
        "type": "int",
        "default": 0,
        "min": 0,
        "max": 10000,
        "description": "0 表示不按份数清理；每台设备只保留最近的 N 份备份。",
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
        "description": "下拉框仅显示审批用户（approver）角色的账号，可多选；留空表示全部审批用户可审批；admin 始终可审批。",
    },
    {
        "key": "network.ip_binding_approvers",
        "group": "network",
        "group_label": "业务工单",
        "label": "IP-MAC绑定审批人",
        "type": "multi_select",
        "options_from": "approver_accounts",
        "default": "",
        "description": "下拉框仅显示审批用户（approver）角色的账号，可多选；留空表示全部审批用户可审批；admin 始终可审批。",
    },
    {
        "key": "network.international_approvers",
        "group": "network",
        "group_label": "业务工单",
        "label": "国际网权限审批人",
        "type": "multi_select",
        "options_from": "approver_accounts",
        "default": "",
        "description": "下拉框仅显示审批用户（approver）角色的账号，可多选；留空表示全部审批用户可审批；admin 始终可审批。",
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
    {
        "key": "file_server.root_dir",
        "group": "file_server",
        "group_label": "FTP/TFTP 服务器",
        "label": "共享根目录",
        "type": "str",
        "default": "file_server",
        "description": "FTP 与 TFTP 共用目录，支持上传 / 下载 / 覆盖；相对路径基于 DATA_DIR，也可填写绝对路径；保存后自动创建。",
    },
    {
        "key": "file_server.ftp_enabled",
        "group": "file_server",
        "group_label": "FTP/TFTP 服务器",
        "label": "启用 FTP 服务器",
        "type": "bool",
        "default": False,
        "description": "内嵌 FTP 服务，强制账号密码登录，禁止匿名访问；保存后立即启停，应用重启后按保存状态自动恢复。",
    },
    {
        "key": "file_server.ftp_port",
        "group": "file_server",
        "group_label": "FTP/TFTP 服务器",
        "label": "FTP 端口",
        "type": "int",
        "default": 21,
        "min": 1,
        "max": 65535,
        "description": "FTP 控制连接监听端口（TCP）；修改后保存立即重启 FTP 服务，Docker 部署需同步调整端口映射。",
    },
    {
        "key": "file_server.ftp_username",
        "group": "file_server",
        "group_label": "FTP/TFTP 服务器",
        "label": "FTP 账号",
        "type": "str",
        "default": "netauto",
        "description": "FTP 登录账号；启用 FTP 时不能为空。",
    },
    {
        "key": "file_server.ftp_password",
        "group": "file_server",
        "group_label": "FTP/TFTP 服务器",
        "label": "FTP 密码",
        "type": "password",
        "default": "",
        "description": "启用 FTP 前必须设置；加密保存且接口不回显，留空保存表示保持原密码，恢复默认并保存表示清空密码。",
    },
    {
        "key": "file_server.ftp_passive_ports",
        "group": "file_server",
        "group_label": "FTP/TFTP 服务器",
        "label": "FTP 被动端口范围",
        "type": "str",
        "default": "30000-30100",
        "description": "被动模式数据端口，格式 起始-结束 或单个端口；防火墙 / Docker 部署需放行相同范围。",
    },
    {
        "key": "file_server.tftp_enabled",
        "group": "file_server",
        "group_label": "FTP/TFTP 服务器",
        "label": "启用 TFTP 服务器",
        "type": "bool",
        "default": False,
        "description": "内嵌 TFTP 服务（UDP，协议本身无认证），文件访问范围限制在共享根目录内；保存后立即启停，重启自动恢复。",
    },
    {
        "key": "file_server.tftp_port",
        "group": "file_server",
        "group_label": "FTP/TFTP 服务器",
        "label": "TFTP 端口（UDP）",
        "type": "int",
        "default": 69,
        "min": 1,
        "max": 65535,
        "description": "TFTP 监听端口（UDP）；修改后保存立即重启 TFTP 服务，Docker 部署需同步调整端口映射。",
    },
]

DEFINITION_BY_KEY = {item["key"]: item for item in SETTING_DEFINITIONS}

_ATTR_MAP = {
    "device.connect_timeout": "device_connect_timeout",
    "device.command_timeout": "command_timeout",
    "device.config_timeout": "config_timeout",
    "task.backup_before_deploy": "config_backup_on_deploy",
    "backup.retention_days": "backup_retention_days",
    "backup.retention_count": "backup_retention_count",
    "security.password_min_length": "password_min_length",
    "security.force_change_on_first_login": "force_change_on_first_login",
    "security.danger_check_enabled": "danger_check_enabled",
    "log.rotation": "log_rotation",
    "log.when": "log_when",
    "log.max_bytes": "log_max_bytes",
    "log.backup_count": "log_backup_count",
}

_cache_at = 0.0
_cache_settings: Settings | None = None


def invalidate_runtime_cache() -> None:
    global _cache_at, _cache_settings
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


def get_settings_items(db: Session) -> list[dict[str, Any]]:
    stored = _read_values(db)
    items: list[dict[str, Any]] = []
    for definition in SETTING_DEFINITIONS:
        item = dict(definition)
        if definition.get("type") == "password":
            # 加密凭据只回传是否已配置，不向前端或日志暴露密文 / 明文
            item["value"] = ""
            item["has_value"] = bool(stored.get(definition["key"]))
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


def get_public_settings(db: Session, user: Any = None) -> dict[str, Any]:
    stored = _read_values(db)

    def value(key: str) -> Any:
        return stored.get(key, DEFINITION_BY_KEY[key]["default"])

    from app.services.network.config import network_public_settings

    return {
        "batch_deploy_poll_interval": int(value("poll.batch_deploy_interval")),
        "collection_poll_interval": int(value("poll.collection_interval")),
        "dashboard_poll_interval": int(value("poll.dashboard_interval")),
        "password_min_length": int(value("security.password_min_length")),
        "force_change_on_first_login": bool(
            value("security.force_change_on_first_login")
        ),
        "task_default_max_concurrency": int(
            value("task.default_max_concurrency")
        ),
        "task_default_stop_on_error": bool(value("task.default_stop_on_error")),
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


def update_settings(
    db: Session, values: dict[str, Any], username: str = ""
) -> list[dict[str, Any]]:
    for key, raw_value in values.items():
        definition = DEFINITION_BY_KEY.get(key)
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
    if any(str(key).startswith("file_server.") for key in values):
        # FTP/TFTP 开关或参数保存后立即应用；启动失败写入服务状态，不阻断配置保存
        try:
            from app.services.file_server_service import sync_file_servers

            sync_file_servers(db)
        except Exception:
            logger.exception("应用 FTP/TFTP 服务配置失败")
    return get_settings_items(db)


def get_runtime_settings(db: Session | None = None) -> Settings:
    """返回环境变量 + 数据库覆盖后的有效配置。"""
    global _cache_at, _cache_settings
    now = time.monotonic()
    if _cache_settings is not None and now - _cache_at < CACHE_TTL_SECONDS:
        return _cache_settings.model_copy(deep=True)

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
    _cache_at = now
    _cache_settings = runtime
    return runtime.model_copy(deep=True)
