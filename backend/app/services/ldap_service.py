"""AD 域（LDAP）用户同步与认证。

配置保存在 system_settings 表的 ldap.* 键中，绑定密码加密存储。
同步仅维护 source='ldap' 的账号，不覆盖本地账号；缩小同步范围时删除范围外的平台同步账号；
同步用户登录时由 AD 验证密码。
"""

from __future__ import annotations

import logging
import re
import secrets
import time
from typing import Any
from urllib.parse import urlparse

from sqlalchemy.orm import Session

from app.core.crypto import decrypt_value, encrypt_value
from app.core.db import SessionLocal
from app.core.system_log import write_system_log
from app.models import LdapSyncRun, SystemSetting, User
from app.models.base import utcnow
from app.services.locks import LockBusyError, named_lock
from app.services.settings_service import invalidate_runtime_cache
from app.services.task_heartbeat import TaskHeartbeat

logger = logging.getLogger(__name__)

LDAP_GROUP = "ldap"
LDAP_KEY_PREFIX = "ldap."
# AD 域同步范围可指定的角色，与平台 users.role 保持一致
LDAP_ROLE_VALUES = ("admin", "approver", "viewer")
LDAP_DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "server_url": "ldap://localhost:389",
    "base_dn": "",
    "bind_dn": "",
    "bind_password": "",
    "user_filter": "(&(objectCategory=person)(objectClass=user))",
    "username_attribute": "sAMAccountName",
    "display_name_attribute": "displayName",
    "email_attribute": "mail",
    "default_role": "viewer",
    "connect_timeout": 1,
    # 同步范围：多选 OU / 容器、AD 组与指定用户，全部留空表示同步 Base DN 下全部用户
    "sync_ous": [],
    "sync_groups": [],
    "sync_users": [],
    # 同步范围对应的角色：键为规范化后的 DN（与 _dn_key 一致），值为 admin / approver / viewer
    "scope_roles": {},
}
# 不能通过通用系统设置接口修改的 LDAP 配置键，统一在同步用户页面维护
LDAP_CONFIG_KEYS = tuple(LDAP_DEFAULTS.keys())


class LdapSyncError(RuntimeError):
    """LDAP 配置或同步过程错误，由 API 转换为 400 提示。"""


def _import_ldap3():
    try:
        import ldap3  # type: ignore
        from ldap3.utils.conv import escape_filter_chars  # type: ignore
    except ImportError as exc:  # pragma: no cover - 依赖缺失时给出明确提示
        raise LdapSyncError("未安装 ldap3 依赖，请先重新安装后端依赖") from exc
    return ldap3, escape_filter_chars


def _ldap_password_placeholder() -> str:
    """AD 同步用户只走 LDAP 绑定认证，本地密码哈希不参与校验。

    使用不可解析的随机占位值，避免首次同步大量域账号时逐个执行 PBKDF2 哈希导致接口超时。
    """
    return f"!ldap!{secrets.token_urlsafe(24)}"


def _full_key(key: str) -> str:
    return key if key.startswith(LDAP_KEY_PREFIX) else LDAP_KEY_PREFIX + key


def _dn_key(dn: Any) -> str:
    """DN 比较键：忽略大小写与逗号两侧空白，用于范围校验与去重。"""
    parts = [part.strip() for part in str(dn or "").split(",")]
    return ",".join(part for part in parts if part).lower()


def _dn_within(dn: str, base_dn: str) -> bool:
    key = _dn_key(dn)
    base = _dn_key(base_dn)
    if not key or not base:
        return False
    return key == base or key.endswith("," + base)


def _dedupe_dns(raw: Any) -> list[str]:
    if not isinstance(raw, (list, tuple)):
        return []
    result: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            continue
        dn = item.strip()
        if not dn:
            continue
        key = _dn_key(dn)
        if key in seen:
            continue
        seen.add(key)
        result.append(dn)
    return result


def _normalize_scope_list(
    raw: Any, label: str, base_dn: str, *, max_items: int = 200
) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, (list, tuple)):
        raise LdapSyncError(f"{label}格式不正确")
    result: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            raise LdapSyncError(f"{label}格式不正确")
        dn = item.strip()
        if not dn:
            continue
        if len(dn) > 512:
            raise LdapSyncError(f"{label}不能超过 512 个字符")
        if "=" not in dn:
            raise LdapSyncError(f"{label}不是合法的 DN：{dn}")
        if base_dn and not _dn_within(dn, base_dn):
            raise LdapSyncError(f"{label}必须在 Base DN 范围内：{dn}")
        key = _dn_key(dn)
        if key in seen:
            continue
        seen.add(key)
        result.append(dn)
    if len(result) > max_items:
        raise LdapSyncError(f"{label}最多选择 {max_items} 项")
    return result


def _read_rows(db: Session) -> dict[str, Any]:
    keys = [_full_key(key) for key in LDAP_CONFIG_KEYS]
    rows = db.query(SystemSetting).filter(SystemSetting.key.in_(keys)).all()
    return {row.key: row.value for row in rows}


def _sanitize_scope_roles(
    raw: Any, base_dn: str, scope_dns: list[str]
) -> dict[str, str]:
    """容错读取已保存的范围角色配置：丢弃非法值或不再属于当前同步范围的条目。"""
    if not isinstance(raw, dict):
        return {}
    allowed = {_dn_key(dn) for dn in scope_dns}
    result: dict[str, str] = {}
    for raw_dn, raw_role in raw.items():
        dn = str(raw_dn or "").strip()
        role = str(raw_role or "").strip()
        if not dn or "=" not in dn or role not in LDAP_ROLE_VALUES:
            continue
        if base_dn and not _dn_within(dn, base_dn):
            continue
        key = _dn_key(dn)
        if allowed and key not in allowed:
            continue
        result[key] = role
    return result


def _normalize_scope_roles(
    raw: Any, label: str, base_dn: str, scope_dns: list[str]
) -> dict[str, str]:
    """校验并规范化同步范围角色配置，只保留当前同步范围中 DN 对应的角色。"""
    if raw is None or raw == "":
        return {}
    if not isinstance(raw, dict):
        raise LdapSyncError(f"{label}格式不正确")
    allowed = {_dn_key(dn) for dn in scope_dns}
    result: dict[str, str] = {}
    for raw_dn, raw_role in raw.items():
        dn = str(raw_dn or "").strip()
        if not dn:
            continue
        if len(dn) > 512:
            raise LdapSyncError(f"{label}不能超过 512 个字符")
        if "=" not in dn:
            raise LdapSyncError(f"{label}不是合法的 DN：{dn}")
        if base_dn and not _dn_within(dn, base_dn):
            raise LdapSyncError(f"{label}必须在 Base DN 范围内：{dn}")
        role = str(raw_role or "").strip()
        if role not in LDAP_ROLE_VALUES:
            raise LdapSyncError(f"{label}角色不正确：{role or '空'}")
        key = _dn_key(dn)
        if allowed and key not in allowed:
            # 取消勾选后残留的角色配置直接忽略，避免保存时报错
            continue
        result[key] = role
    return result


def _decrypt_password(raw: Any) -> str:
    if not raw:
        return ""
    try:
        return decrypt_value(str(raw))
    except Exception:
        logger.exception("解密 LDAP 绑定密码失败")
        return ""


def get_ldap_config(db: Session, *, include_password: bool = True) -> dict[str, Any]:
    stored = _read_rows(db)
    config: dict[str, Any] = {}
    for key, default in LDAP_DEFAULTS.items():
        value = stored.get(_full_key(key), default)
        if isinstance(default, list):
            # 同步范围为 JSON 数组，兼容历史空值
            config[key] = _dedupe_dns(value)
            continue
        if isinstance(default, dict):
            config[key] = value if isinstance(value, dict) else {}
            continue
        config[key] = default if value is None else value
    config["enabled"] = bool(config["enabled"])
    try:
        config["connect_timeout"] = max(1, min(int(config["connect_timeout"] or 1), 60))
    except (TypeError, ValueError):
        config["connect_timeout"] = 1
    base_dn = str(config.get("base_dn") or "").strip()
    scope_dns = [
        *config.get("sync_ous", []),
        *config.get("sync_groups", []),
        *config.get("sync_users", []),
    ]
    config["scope_roles"] = _sanitize_scope_roles(
        config.get("scope_roles"), base_dn, scope_dns
    )
    raw_password = stored.get(_full_key("bind_password"))
    has_password = bool(raw_password)
    if include_password:
        config["bind_password"] = _decrypt_password(raw_password)
    else:
        config["bind_password"] = ""
    config["has_bind_password"] = has_password
    return config


def validate_ldap_config(config: dict[str, Any]) -> None:
    timeout = config.get("connect_timeout", 1)
    try:
        timeout_int = int(timeout)
    except (TypeError, ValueError) as exc:
        raise LdapSyncError("连接超时必须是整数") from exc
    if timeout_int < 1 or timeout_int > 60:
        raise LdapSyncError("连接超时必须在 1-60 秒之间")
    if config.get("default_role") not in LDAP_ROLE_VALUES:
        raise LdapSyncError("默认角色不正确")
    server_url = str(config.get("server_url") or "").strip()
    if not server_url:
        if config.get("enabled"):
            raise LdapSyncError("启用 AD 域同步时必须填写服务器地址")
        return
    if "://" not in server_url:
        server_url = "ldap://" + server_url
    parsed = urlparse(server_url)
    if parsed.scheme.lower() not in ("ldap", "ldaps"):
        raise LdapSyncError("服务器地址仅支持 ldap:// 或 ldaps://")
    if not parsed.hostname:
        raise LdapSyncError("服务器地址格式不正确，例如 ldap://ad.example.com:389")
    for field, label in (
        ("base_dn", "Base DN"),
        ("user_filter", "用户过滤条件"),
        ("username_attribute", "用户名属性"),
    ):
        if not str(config.get(field) or "").strip():
            if config.get("enabled"):
                raise LdapSyncError(f"启用 AD 域同步时必须填写{label}")
    user_filter = str(config.get("user_filter") or "").strip()
    if user_filter and not (user_filter.startswith("(") and user_filter.endswith(")")):
        raise LdapSyncError("用户过滤条件必须是完整的 LDAP 过滤表达式，例如 (&(objectClass=user))")
    base_dn = str(config.get("base_dn") or "").strip()
    sync_ous = _normalize_scope_list(config.get("sync_ous") or [], "同步 OU/容器", base_dn)
    sync_groups = _normalize_scope_list(config.get("sync_groups") or [], "同步组", base_dn)
    sync_users = _normalize_scope_list(
        config.get("sync_users") or [], "同步用户", base_dn, max_items=1000
    )
    if (sync_ous or sync_groups or sync_users) and not base_dn:
        raise LdapSyncError("配置同步范围前必须填写 Base DN")
    _normalize_scope_roles(
        config.get("scope_roles") or {},
        "同步范围角色",
        base_dn,
        [*sync_ous, *sync_groups, *sync_users],
    )


def save_ldap_config(
    db: Session,
    values: dict[str, Any],
    username: str = "",
    *,
    password_provided: bool = False,
) -> dict[str, Any]:
    existing = get_ldap_config(db, include_password=True)
    next_config = dict(existing)
    for key in LDAP_CONFIG_KEYS:
        if key == "bind_password" and not password_provided:
            continue
        if key in values and values[key] is not None:
            next_config[key] = values[key]
    next_config["enabled"] = bool(next_config.get("enabled"))
    next_config["server_url"] = str(next_config.get("server_url") or "").strip()
    for key in (
        "base_dn",
        "bind_dn",
        "user_filter",
        "username_attribute",
        "display_name_attribute",
        "email_attribute",
        "default_role",
    ):
        next_config[key] = str(next_config.get(key) or "").strip()
    base_dn = next_config["base_dn"]
    next_config["sync_ous"] = _normalize_scope_list(
        next_config.get("sync_ous"), "同步 OU/容器", base_dn
    )
    next_config["sync_groups"] = _normalize_scope_list(
        next_config.get("sync_groups"), "同步组", base_dn
    )
    next_config["sync_users"] = _normalize_scope_list(
        next_config.get("sync_users"), "同步用户", base_dn, max_items=1000
    )
    next_config["scope_roles"] = _normalize_scope_roles(
        next_config.get("scope_roles") or {},
        "同步范围角色",
        base_dn,
        [
            *next_config["sync_ous"],
            *next_config["sync_groups"],
            *next_config["sync_users"],
        ],
    )
    for key, default in (
        ("username_attribute", "sAMAccountName"),
        ("display_name_attribute", "displayName"),
        ("email_attribute", "mail"),
        ("default_role", "viewer"),
        ("user_filter", LDAP_DEFAULTS["user_filter"]),
    ):
        if not next_config.get(key):
            next_config[key] = default
    try:
        next_config["connect_timeout"] = int(next_config.get("connect_timeout") or 1)
    except (TypeError, ValueError) as exc:
        raise LdapSyncError("连接超时必须是整数") from exc
    validate_ldap_config(next_config)

    # 未修改绑定密码时直接保留原密文，避免每次保存都重新加密
    stored_password_raw = _read_rows(db).get(_full_key("bind_password"), "") or ""
    for key in LDAP_CONFIG_KEYS:
        full_key = _full_key(key)
        row = db.get(SystemSetting, full_key)
        if key == "bind_password":
            if password_provided:
                new_password = str(values.get("bind_password") or "")
                value: Any = encrypt_value(new_password) if new_password else ""
            else:
                value = stored_password_raw
        else:
            value = next_config.get(key, LDAP_DEFAULTS[key])
        if row is None:
            db.add(
                SystemSetting(
                    key=full_key,
                    value=value,
                    group_name=LDAP_GROUP,
                    updated_by=username,
                )
            )
        else:
            row.value = value
            row.group_name = LDAP_GROUP
            row.updated_by = username
    db.commit()
    invalidate_runtime_cache()
    return get_ldap_config(db, include_password=True)


def _parse_server(server_url: str) -> dict[str, Any]:
    raw = (server_url or "").strip()
    if not raw:
        raise LdapSyncError("尚未配置 AD 域服务器地址")
    if "://" not in raw:
        raw = "ldap://" + raw
    parsed = urlparse(raw)
    scheme = parsed.scheme.lower()
    if scheme not in ("ldap", "ldaps"):
        raise LdapSyncError("服务器地址仅支持 ldap:// 或 ldaps://")
    if not parsed.hostname:
        raise LdapSyncError("服务器地址格式不正确")
    use_ssl = scheme == "ldaps"
    port = parsed.port or (636 if use_ssl else 389)
    return {"host": parsed.hostname, "port": port, "use_ssl": use_ssl}


def _build_server(ldap3, config: dict[str, Any]):
    server_info = _parse_server(str(config.get("server_url") or ""))
    timeout = int(config.get("connect_timeout") or 1)
    return ldap3.Server(
        server_info["host"],
        port=server_info["port"],
        use_ssl=server_info["use_ssl"],
        connect_timeout=timeout,
        get_info=ldap3.NONE,
    )


def _connect(ldap3, config: dict[str, Any], *, user: str | None, password: str):
    server = _build_server(ldap3, config)
    timeout = int(config.get("connect_timeout") or 1)
    conn = ldap3.Connection(
        server,
        user=user or None,
        password=password or None,
        auto_bind=False,
        # 操作接收超时与连接超时保持同一级别，不再强制抬到 10 秒以上，避免 AD 异常时长时间阻塞
        receive_timeout=max(timeout, 1),
        raise_exceptions=False,
        # 强制只读：AD 域仅用于查询与绑定认证，任何 add/modify/delete 都会被 ldap3 拒绝
        read_only=True,
    )
    try:
        ok = conn.bind()
    except Exception as exc:
        try:
            conn.unbind()
        except Exception:
            pass
        raise LdapSyncError(f"连接 AD 域服务器失败：{exc}") from exc
    if not ok:
        result = getattr(conn, "result", None) or {}
        try:
            conn.unbind()
        except Exception:
            pass
        description = result.get("description") or result.get("message") or "绑定失败"
        raise LdapSyncError(f"AD 域认证失败：{description}")
    return conn


def _first_value(entry, attribute: str) -> str:
    if not attribute:
        return ""
    try:
        raw = entry.entry_attributes_as_dict or {}
    except Exception:
        raw = {}
    for key, value in raw.items():
        if str(key).lower() != attribute.lower():
            continue
        values = value if isinstance(value, (list, tuple)) else [value]
        for item in values:
            if item is None:
                continue
            text = str(item).strip()
            if text:
                return text
    return ""


def _is_disabled_account(entry) -> bool:
    raw = _first_value(entry, "userAccountControl")
    try:
        return bool(int(raw) & 0x2)
    except (TypeError, ValueError):
        return False


# 单次分页查询总时限（秒）与最大页数，防止异常 AD 返回无限 cookie 或超长分页拖死请求
LDAP_SEARCH_TOTAL_TIMEOUT_SECONDS = 60.0
LDAP_SEARCH_MAX_PAGES = 200


def _ldap_search(
    conn,
    *,
    search_base: str,
    search_filter: str,
    attributes: list[str],
    search_scope: str = "SUBTREE",
    error_prefix: str,
    max_entries: int | None = None,
):
    """统一的分页只读查询：AD 域所有查询都走这里，不执行任何写操作。"""
    cookie = None
    entries = []
    deadline = time.monotonic() + LDAP_SEARCH_TOTAL_TIMEOUT_SECONDS
    pages = 0
    while True:
        pages += 1
        if pages > LDAP_SEARCH_MAX_PAGES or time.monotonic() > deadline:
            raise LdapSyncError(f"{error_prefix}：查询分页过多或超时，已中止")
        try:
            ok = conn.search(
                search_base=search_base,
                search_filter=search_filter,
                search_scope=search_scope,
                attributes=attributes,
                paged_size=500,
                paged_cookie=cookie,
            )
        except Exception as exc:
            raise LdapSyncError(f"{error_prefix}：{exc}") from exc
        result = getattr(conn, "result", None) or {}
        # ldap3 在搜索成功但没有任何条目时返回 False，需结合 result=0 判断真正成功
        result_code = result.get("result")
        if not ok and result_code != 0:
            raise LdapSyncError(
                f"{error_prefix}：{result.get('description') or result.get('message') or '未知错误'}"
            )
        entries.extend(list(conn.entries))
        if max_entries is not None and len(entries) >= max_entries:
            # 关键词搜索限制返回数量，避免通配关键词匹配过多对象导致卡顿
            entries = entries[:max_entries]
            break
        controls = result.get("controls", {}) or {}
        paged = controls.get("1.2.840.113556.1.4.319") or {}
        value = paged.get("value") if isinstance(paged, dict) else None
        cookie = value.get("cookie") if isinstance(value, dict) else None
        if not cookie:
            break
    return entries


def _search_entries(
    conn,
    config: dict[str, Any],
    *,
    search_base: str | None = None,
    search_filter: str | None = None,
    error_prefix: str = "查询 AD 域用户失败",
):
    base_dn = str(
        config.get("base_dn") if search_base is None else search_base
    ).strip()
    user_filter = str(
        config.get("user_filter") if search_filter is None else search_filter
    ).strip()
    username_attr = str(config.get("username_attribute") or "sAMAccountName").strip()
    display_attr = str(config.get("display_name_attribute") or "displayName").strip()
    email_attr = str(config.get("email_attribute") or "mail").strip()
    attributes = [
        attr
        for attr in dict.fromkeys([username_attr, display_attr, email_attr, "userAccountControl"])
        if attr
    ]
    return _ldap_search(
        conn,
        search_base=base_dn,
        search_filter=user_filter,
        attributes=attributes,
        search_scope="SUBTREE",
        error_prefix=error_prefix,
    )


def _all_values(entry, attribute: str) -> list[str]:
    if not attribute:
        return []
    try:
        raw = entry.entry_attributes_as_dict or {}
    except Exception:
        raw = {}
    for key, value in raw.items():
        if str(key).lower() != attribute.lower():
            continue
        values = value if isinstance(value, (list, tuple)) else [value]
        return [str(item).strip() for item in values if item is not None and str(item).strip()]
    return []


def _rdn_name(dn: str) -> str:
    first = str(dn or "").split(",", 1)[0].strip()
    if "=" in first:
        return first.split("=", 1)[1].strip()
    return first


def browse_ldap_directory(
    db: Session, parent_dn: str = "", keyword: str = ""
) -> dict[str, Any]:
    """只读浏览 Base DN 下的 OU / 容器 / 组 / 用户明细，供前端目录树选择同步范围。

    传入 keyword 时忽略 parent_dn，在整个 Base DN 下按名称 / 账号 / 邮箱模糊搜索，返回扁平的匹配结果。
    """
    ldap3, escape_filter_chars = _import_ldap3()
    config = get_ldap_config(db, include_password=True)
    base_dn = str(config.get("base_dn") or "").strip()
    if not base_dn:
        raise LdapSyncError("请先填写并保存 Base DN")
    if not str(config.get("server_url") or "").strip():
        raise LdapSyncError("请先填写并保存服务器地址")
    parent = str(parent_dn or "").strip() or base_dn
    if not _dn_within(parent, base_dn):
        raise LdapSyncError("只能浏览 Base DN 范围内的目录")
    username_attr = str(config.get("username_attribute") or "sAMAccountName").strip()
    display_attr = str(config.get("display_name_attribute") or "displayName").strip()
    email_attr = str(config.get("email_attribute") or "mail").strip()
    user_filter = (
        str(config.get("user_filter") or "").strip()
        or "(&(objectCategory=person)(objectClass=user))"
    )
    attributes = list(
        dict.fromkeys(
            [
                "ou",
                "name",
                "distinguishedName",
                "objectClass",
                "description",
                username_attr,
                display_attr,
                email_attr,
                "userAccountControl",
            ]
        )
    )
    attributes = [attr for attr in attributes if attr]
    keyword = str(keyword or "").strip()
    node_filter = (
        "(|(objectClass=organizationalUnit)(objectClass=container)"
        f"(objectClass=group){user_filter})"
    )
    search_base = parent
    search_scope = "LEVEL"
    search_filter = node_filter
    error_prefix = "读取 AD 目录失败"
    max_entries: int | None = None
    if keyword:
        # 关键词搜索：在整个 Base DN 下匹配 OU / 容器 / 组 / 用户，限制返回数量
        escaped_keyword = escape_filter_chars(keyword)
        search_attrs = [
            "ou",
            "name",
            display_attr,
            username_attr,
            email_attr,
            "description",
        ]
        keyword_filter = "(|" + "".join(
            f"({attr}=*{escaped_keyword}*)"
            for attr in dict.fromkeys(attr for attr in search_attrs if attr)
        ) + ")"
        search_base = base_dn
        search_scope = "SUBTREE"
        search_filter = f"(&{node_filter}{keyword_filter})"
        error_prefix = "搜索 AD 目录失败"
        max_entries = 300
    conn = _connect(
        ldap3,
        config,
        user=str(config.get("bind_dn") or "").strip(),
        password=str(config.get("bind_password") or ""),
    )
    try:
        entries = _ldap_search(
            conn,
            search_base=search_base,
            # 列出目录节点、组与用户（使用配置的用户过滤条件），不读取密码等敏感属性
            search_filter=search_filter,
            attributes=attributes,
            search_scope=search_scope,
            error_prefix=error_prefix,
            max_entries=max_entries,
        )
    finally:
        try:
            conn.unbind()
        except Exception:
            pass
    items: list[dict[str, Any]] = []
    # 目录浏览不逐条展示用户，只统计当前节点直接包含的有效用户数量；
    # 关键词搜索结果仍返回匹配用户明细，便于按用户姓名 / 账号精准搜索同步范围。
    direct_user_count = 0
    for entry in entries:
        dn = _first_value(entry, "distinguishedName") or str(
            getattr(entry, "entry_dn", "") or ""
        ).strip()
        if not dn:
            continue
        object_classes = {item.lower() for item in _all_values(entry, "objectClass")}
        if not object_classes:
            object_classes = {
                str(item).lower() for item in (getattr(entry, "object_class", None) or [])
            }
        if "group" in object_classes:
            node_type = "group"
        elif "user" in object_classes:
            # AD 计算机对象也继承 user，按对象类排除，避免出现在用户列表与统计中
            if "computer" in object_classes:
                continue
            node_type = "user"
        elif "organizationalunit" in object_classes:
            node_type = "ou"
        elif "container" in object_classes:
            node_type = "container"
        else:
            continue
        if node_type == "user":
            username = _first_value(entry, username_attr)
            # 无用户名或超出平台字段长度的用户无法同步，不展示且不计入统计
            if not username or len(username) > 64:
                continue
            if not keyword:
                direct_user_count += 1
                continue
            full_name = _first_value(entry, display_attr)
            items.append(
                {
                    "dn": dn,
                    "name": full_name or username or _rdn_name(dn),
                    "type": "user",
                    "is_leaf": True,
                    "description": _first_value(entry, "description"),
                    "username": username,
                    "full_name": full_name,
                    "email": _first_value(entry, email_attr),
                    "disabled": _is_disabled_account(entry),
                }
            )
            continue
        name = (
            _first_value(entry, "ou")
            or _first_value(entry, "name")
            or _rdn_name(dn)
        )
        items.append(
            {
                "dn": dn,
                "name": name,
                "type": node_type,
                # 组作为叶子节点，OU / 容器可继续展开子目录
                "is_leaf": node_type == "group",
                "description": _first_value(entry, "description"),
            }
        )
    if not keyword and direct_user_count > 0:
        # 用统计信息节点代替逐个用户条目，仅展示数量且不可勾选
        items.append(
            {
                "dn": f"user-count:{_dn_key(parent)}",
                "name": f"用户数量：{direct_user_count}",
                "type": "user_count",
                "is_leaf": True,
                "description": f"当前目录下共 {direct_user_count} 个用户",
                "user_count": direct_user_count,
            }
        )
    type_rank = {"ou": 0, "container": 0, "group": 1, "user": 2, "user_count": 3}
    items.sort(key=lambda item: (type_rank.get(item["type"], 9), item["name"].casefold()))
    return {
        "parent_dn": parent,
        "items": items,
        "keyword": keyword,
        "user_count": direct_user_count,
        "truncated": bool(max_entries and len(entries) >= max_entries),
    }


def _prune_scope_dns(
    dns: list[str], scope_roles: dict[str, str] | None = None
) -> list[str]:
    """去除被已选上级 OU / 容器包含、且角色相同的重复下级范围，减少重复查询。

    若下级 OU 单独指定了不同角色，必须保留下来单独查询，用于覆盖上级 OU 的角色。
    """
    scope_roles = scope_roles or {}
    kept: list[str] = []
    for index, dn in enumerate(dns):
        dn_role = scope_roles.get(_dn_key(dn))
        covered = False
        for other_index, other in enumerate(dns):
            if other_index == index or _dn_key(dn) == _dn_key(other):
                continue
            if _dn_within(dn, other) and scope_roles.get(_dn_key(other)) == dn_role:
                covered = True
                break
        if not covered:
            kept.append(dn)
    return kept


def _collect_scoped_entries(
    conn, config: dict[str, Any], escape_filter_chars
) -> list[tuple[Any, str | None]]:
    """按同步范围收集 AD 用户条目与范围指定角色。

    返回 (entry, role_override) 列表：多 OU / 容器、多组与指定用户取并集去重；
    同一用户命中多个范围时按「指定用户 > 组 > OU/容器」优先，同类型取更具体的 DN 或先勾选的范围。
    role_override 为空表示该范围未单独指定角色（沿用默认角色策略）。
    """
    sync_ous = _dedupe_dns(config.get("sync_ous") or [])
    sync_groups = _dedupe_dns(config.get("sync_groups") or [])
    sync_users = _dedupe_dns(config.get("sync_users") or [])
    if not sync_ous and not sync_groups and not sync_users:
        return [(entry, None) for entry in _search_entries(conn, config)]
    base_dn = str(config.get("base_dn") or "").strip()
    user_filter = str(config.get("user_filter") or "").strip() or "(objectClass=*)"
    username_attr = str(config.get("username_attribute") or "sAMAccountName").strip()
    scope_roles = {
        key: str(value)
        for key, value in (config.get("scope_roles") or {}).items()
        if str(value) in LDAP_ROLE_VALUES
    }
    collected: dict[str, dict[str, Any]] = {}

    def add_entries(found, role_override: str | None, priority: tuple[int, int, int]) -> None:
        for entry in found:
            dn = str(getattr(entry, "entry_dn", "") or "").strip()
            key = _dn_key(dn) if dn else ""
            if not key:
                key = "user:" + _first_value(entry, username_attr).casefold()
            current = collected.get(key)
            if current is None or priority > current["priority"]:
                collected[key] = {
                    "entry": entry,
                    "role": role_override,
                    "priority": priority,
                }

    for index, dn in enumerate(_prune_scope_dns(sync_ous, scope_roles)):
        dn_key = _dn_key(dn)
        add_entries(
            _search_entries(conn, config, search_base=dn, search_filter=user_filter),
            scope_roles.get(dn_key),
            # OU / 容器：DN 越长表示目录越具体，优先覆盖上级目录的角色
            (1, len(dn_key), -index),
        )
    for index, group_dn in enumerate(sync_groups):
        # AD 的 memberOf 链式匹配规则会递归包含嵌套子组，只读查询不修改组关系
        escaped_group = escape_filter_chars(group_dn)
        group_filter = (
            f"(&{user_filter}(memberOf:1.2.840.113556.1.4.1941:={escaped_group}))"
        )
        add_entries(
            _search_entries(
                conn,
                config,
                search_base=base_dn,
                search_filter=group_filter,
            ),
            scope_roles.get(_dn_key(group_dn)),
            (2, 0, -index),
        )
    for index, user_dn in enumerate(sync_users):
        add_entries(
            _search_entries(
                conn,
                config,
                search_base=user_dn,
                search_filter=user_filter,
            ),
            scope_roles.get(_dn_key(user_dn)),
            (3, 0, -index),
        )
    return [(item["entry"], item["role"]) for item in collected.values()]


# 全局 AD 域同步互斥锁名称：手动同步与定时任务 ldap_sync 共用，避免并发写 users 表
LDAP_SYNC_LOCK_NAME = "ldap-sync"


def sync_ldap_users(db: Session) -> dict[str, int]:
    """从 AD 域同步用户：新增/更新同步账号；缩小范围时直接删除范围外的平台同步账号。

    整个同步过程持有全局命名互斥锁（手动同步与定时任务 ldap_sync 共用），同时触发时
    只有一个执行，另一个直接返回“任务正在执行中”错误，避免并发写 users 表导致
    重复创建同名账号或误删除范围外同步账号。
    """
    ldap3, escape_filter_chars = _import_ldap3()
    config = get_ldap_config(db, include_password=True)
    if not config.get("enabled"):
        raise LdapSyncError("请先启用 AD 域同步并保存配置")
    validate_ldap_config(config)
    try:
        lock_handle = named_lock(LDAP_SYNC_LOCK_NAME, timeout=0)
    except LockBusyError as exc:
        raise LdapSyncError(str(exc)) from exc
    with lock_handle:
        return _sync_ldap_users_locked(
            db, ldap3, escape_filter_chars, config
        )


def _sync_ldap_users_locked(
    db: Session,
    ldap3,
    escape_filter_chars,
    config: dict[str, Any],
) -> dict[str, int]:
    """在已持有 AD 域同步互斥锁的前提下执行实际同步逻辑。"""
    # 存在任一同步范围时，未在当前范围内的历史同步账号直接删除；未配置范围时保持原停用逻辑
    has_scope = bool(
        _dedupe_dns(config.get("sync_ous") or [])
        or _dedupe_dns(config.get("sync_groups") or [])
        or _dedupe_dns(config.get("sync_users") or [])
    )
    conn = _connect(
        ldap3,
        config,
        user=str(config.get("bind_dn") or "").strip(),
        password=str(config.get("bind_password") or ""),
    )
    try:
        entries_with_roles = _collect_scoped_entries(
            conn, config, escape_filter_chars
        )
    finally:
        try:
            conn.unbind()
        except Exception:
            pass

    username_attr = str(config.get("username_attribute") or "sAMAccountName")
    display_attr = str(config.get("display_name_attribute") or "displayName")
    email_attr = str(config.get("email_attribute") or "mail")
    default_role = str(config.get("default_role") or "viewer")
    if default_role not in LDAP_ROLE_VALUES:
        default_role = "viewer"

    discovered: dict[str, dict[str, Any]] = {}
    # 本次范围内返回的全部有效用户名（含 AD 中已禁用账号），用于区分“范围外”与“范围内禁用”
    in_scope_names: set[str] = set()
    skipped = 0
    for entry, role_override in entries_with_roles:
        username = _first_value(entry, username_attr).strip()
        if not username:
            skipped += 1
            continue
        if len(username) > 64:
            # users.username 最大 64 字符，超长 AD 账号跳过
            skipped += 1
            continue
        key = username.lower()
        in_scope_names.add(key)
        if _is_disabled_account(entry):
            skipped += 1
            continue
        role = role_override if role_override in LDAP_ROLE_VALUES else ""
        discovered[key] = {
            "username": username,
            "full_name": _first_value(entry, display_attr),
            "email": _first_value(entry, email_attr),
            "ldap_dn": str(getattr(entry, "entry_dn", "") or ""),
            # 范围单独指定的角色；为空表示未指定，仅新建用户时使用默认角色
            "role": role,
        }

    created = 0
    updated = 0
    disabled = 0
    deleted = 0
    conflicts = 0
    existing_ldap = db.query(User).filter(User.source == "ldap").all()
    # 按不区分大小写的用户名匹配所有账号，避免与本地账号同名冲突
    existing_by_username = {
        user.username.lower(): user for user in db.query(User).all()
    }
    existing_ldap_by_username = {
        user.username.lower(): user for user in existing_ldap
    }
    matched_names: set[str] = set()
    for key, info in discovered.items():
        username = info["username"]
        existing = existing_by_username.get(key)
        if existing is not None and existing.source != "ldap":
            # 本地账号优先，同名 AD 账号不覆盖本地账号
            conflicts += 1
            continue
        matched_names.add(key)
        assigned_role = info.get("role") or ""
        if existing is None:
            db.add(
                User(
                    username=username,
                    full_name=info["full_name"],
                    email=info["email"],
                    hashed_password=_ldap_password_placeholder(),
                    role=assigned_role or default_role,
                    is_active=True,
                    must_change_password=False,
                    source="ldap",
                    ldap_dn=info["ldap_dn"],
                )
            )
            created += 1
        else:
            changed = False
            if not existing.is_active:
                # AD 中重新启用或恢复出现的账号，同步时重新启用
                existing.is_active = True
                changed = True
            if (existing.full_name or "") != info["full_name"]:
                existing.full_name = info["full_name"]
                changed = True
            if (existing.email or "") != info["email"]:
                existing.email = info["email"]
                changed = True
            if (existing.ldap_dn or "") != info["ldap_dn"]:
                existing.ldap_dn = info["ldap_dn"]
                changed = True
            if assigned_role and existing.role != assigned_role:
                # 同步范围单独指定了角色时，已有同步用户也按范围角色更新
                existing.role = assigned_role
                changed = True
            if existing.must_change_password:
                # 同步用户由 AD 域管理密码，不允许走平台强制改密流程
                existing.must_change_password = False
                changed = True
            if changed:
                updated += 1
    for key, user in existing_ldap_by_username.items():
        if key in matched_names:
            continue
        if has_scope and key not in in_scope_names:
            # 缩小同步范围后，不在当前范围内的平台同步账号直接删除（仅删平台记录，不修改 AD）
            db.delete(user)
            deleted += 1
            continue
        if user.is_active:
            user.is_active = False
            disabled += 1
    db.commit()
    return {
        "total": len(entries_with_roles),
        "created": created,
        "updated": updated,
        "disabled": disabled,
        "deleted": deleted,
        "conflicts": conflicts,
        "skipped": skipped,
        "synced": len(discovered),
    }


def validate_ldap_sync_ready(db: Session) -> None:
    """提交后台同步前的配置预校验：未启用或配置不合法时立即返回 400 提示。

    真正的执行仍会在后台任务中再次读取最新配置并校验，避免提交后配置被修改。
    """
    config = get_ldap_config(db, include_password=True)
    if not config.get("enabled"):
        raise LdapSyncError("请先启用 AD 域同步并保存配置")
    validate_ldap_config(config)


def serialize_ldap_sync_run(run: LdapSyncRun) -> dict[str, Any]:
    """序列化 AD 域手动同步后台运行记录，供接口轮询状态。"""
    from app.api.serializers import iso

    return {
        "id": run.id,
        "status": run.status,
        "trigger": run.trigger,
        "stats": run.stats or {},
        "error": run.error or "",
        "created_by": run.created_by or "",
        "created_at": iso(run.created_at),
        "started_at": iso(run.started_at),
        "finished_at": iso(run.finished_at),
        "heartbeat_at": iso(run.heartbeat_at),
    }


def create_ldap_sync_run(db: Session, created_by: str = "") -> LdapSyncRun:
    """创建待后台执行的 AD 域手动同步记录。"""
    run = LdapSyncRun(
        status="pending",
        trigger="manual",
        stats={},
        error="",
        created_by=created_by or "",
    )
    db.add(run)
    db.commit()
    db.refresh(run)
    return run


def execute_ldap_sync_run(run_id: int) -> None:
    """后台执行 AD 域手动同步并回写运行记录与系统日志（Celery 或本地线程均可调用）。

    原子抢占 pending/queued -> running，重复派发时只执行一次；执行期间刷新心跳，
    异常时先回滚事务再用独立更新落库失败状态，避免记录长期停留在执行中。
    """
    db = SessionLocal()
    heartbeat: TaskHeartbeat | None = None
    try:
        run = db.get(LdapSyncRun, run_id)
        if run is None:
            logger.warning("AD 域同步运行记录不存在或已删除: run=%s", run_id)
            return
        claimed = (
            db.query(LdapSyncRun)
            .filter(
                LdapSyncRun.id == run_id,
                LdapSyncRun.status.in_(("pending", "queued")),
            )
            .update(
                {
                    LdapSyncRun.status: "running",
                    LdapSyncRun.started_at: utcnow(),
                    LdapSyncRun.error: "",
                },
                synchronize_session=False,
            )
            == 1
        )
        db.commit()
        if not claimed:
            return
        db.refresh(run)
        heartbeat = TaskHeartbeat(LdapSyncRun, run_id)
        heartbeat.start()
        username = run.created_by or ""
        try:
            stats = sync_ldap_users(db)
        except Exception as exc:
            logger.exception("后台执行 AD 域同步失败: run=%s", run_id)
            db.rollback()
            error = str(exc) or "AD 域同步失败"
            db.query(LdapSyncRun).filter(
                LdapSyncRun.id == run_id, LdapSyncRun.status == "running"
            ).update(
                {
                    LdapSyncRun.status: "failed",
                    LdapSyncRun.error: error[:4000],
                    LdapSyncRun.finished_at: utcnow(),
                },
                synchronize_session=False,
            )
            db.commit()
            # 后台执行无法直接弹窗，失败结果写入系统日志供管理员排查
            write_system_log(
                None,
                "ldap.sync",
                "user",
                {"ok": False, "error": error, "run_id": run_id, "trigger": "manual"},
                username=username,
            )
            return
        db.query(LdapSyncRun).filter(
            LdapSyncRun.id == run_id, LdapSyncRun.status == "running"
        ).update(
            {
                LdapSyncRun.status: "success",
                LdapSyncRun.stats: stats,
                LdapSyncRun.error: "",
                LdapSyncRun.finished_at: utcnow(),
            },
            synchronize_session=False,
        )
        db.commit()
        write_system_log(
            None,
            "ldap.sync",
            "user",
            {**stats, "ok": True, "run_id": run_id, "trigger": "manual"},
            username=username,
        )
    except Exception as exc:
        logger.exception("处理 AD 域同步运行记录失败: run=%s", run_id)
        try:
            db.rollback()
            db.query(LdapSyncRun).filter(
                LdapSyncRun.id == run_id, LdapSyncRun.status == "running"
            ).update(
                {
                    LdapSyncRun.status: "failed",
                    LdapSyncRun.error: str(exc)[:4000],
                    LdapSyncRun.finished_at: utcnow(),
                },
                synchronize_session=False,
            )
            db.commit()
        except Exception:
            db.rollback()
    finally:
        if heartbeat is not None:
            heartbeat.stop()
        db.close()


# AD 认证失败时扩展错误诊断码（data xxx）对应的提示，便于区分密码错误、锁定、过期等情况
_AD_AUTH_REASON_HINTS = {
    "52e": "AD 域账号或密码错误",
    "533": "账号在 AD 域中已禁用",
    "775": "账号在 AD 域中已锁定，请稍后重试或联系域管理员",
    "532": "AD 域密码已过期，请在 AD 域中修改密码",
    "773": "AD 域要求修改密码，请先在 AD 域中修改密码",
    "701": "AD 域账号已过期",
    "530": "当前时间不允许该账号登录 AD 域",
    "531": "该账号不允许从当前设备登录 AD 域",
}


def _ad_auth_failure_reason(result: dict[str, Any]) -> str:
    message = str(result.get("message") or "")
    match = re.search(r"data\s+([0-9a-fA-F]{3,4})", message)
    if match:
        hint = _AD_AUTH_REASON_HINTS.get(match.group(1).lower())
        if hint:
            return hint
    if result.get("result") == 49:
        return "AD 域账号或密码错误"
    description = result.get("description") or message or "认证失败"
    return f"AD 域认证失败：{description}"


def get_ad_user_groups(db: Session, username: str) -> list[str]:
    """只读查询 AD 账号的 memberOf 组，返回组 DN 与组名（CN），供 RADIUS 授权策略匹配。

    仅返回账号直接所属组；AD 嵌套组或主组不在此处展开，策略可按组名或 DN 匹配。
    查询失败仅记录告警并返回空列表，不影响认证结果。
    """
    name = str(username or "").strip()
    if not name:
        return []
    try:
        config = get_ldap_config(db, include_password=True)
        if not config.get("enabled"):
            return []
        base_dn = str(config.get("base_dn") or "").strip()
        if not str(config.get("server_url") or "").strip() or not base_dn:
            return []
        ldap3, escape_filter_chars = _import_ldap3()
        conn = _connect(
            ldap3,
            config,
            user=str(config.get("bind_dn") or "").strip(),
            password=str(config.get("bind_password") or ""),
        )
        try:
            username_attr = str(config.get("username_attribute") or "sAMAccountName").strip()
            base_filter = str(config.get("user_filter") or "").strip() or "(objectClass=*)"
            escaped = escape_filter_chars(name)
            combined_filter = f"(&{base_filter}({username_attr}={escaped}))"
            ok = conn.search(
                search_base=base_dn,
                search_filter=combined_filter,
                search_scope="SUBTREE",
                attributes=[username_attr, "memberOf"],
                size_limit=2,
            )
            result = getattr(conn, "result", None) or {}
            if not ok and result.get("result") != 0:
                logger.warning(
                    "查询 AD 域用户组失败 %s: %s",
                    name,
                    result.get("description") or result.get("message") or "未知错误",
                )
                return []
            entry = None
            for item in conn.entries:
                if _first_value(item, username_attr).casefold() == name.casefold():
                    entry = item
                    break
            if entry is None and conn.entries:
                entry = conn.entries[0]
            if entry is None:
                return []
            member_dns = _all_values(entry, "memberOf")
        finally:
            try:
                conn.unbind()
            except Exception:
                pass
    except Exception as exc:
        logger.warning("查询 AD 域用户 %s 所属组失败: %s", name, exc)
        return []
    groups: list[str] = []
    seen: set[str] = set()
    for dn in member_dns:
        for value in (dn, _rdn_name(dn)):
            text = str(value or "").strip()
            if text and text.casefold() not in seen:
                seen.add(text.casefold())
                groups.append(text)
    return groups


def authenticate_ldap_user(db: Session, username: str, password: str) -> tuple[bool, str]:
    """AD 同步用户登录认证：查询用户 DN 后用该 DN 与用户输入的密码向 AD 发起简单绑定。

    返回 (是否通过, 失败原因)；AD 服务器不可达 / 配置缺失等环境问题抛出 LdapSyncError。
    """
    if not username or not password:
        return False, "请输入用户名和密码"
    config = get_ldap_config(db, include_password=True)
    if not config.get("enabled"):
        raise LdapSyncError("AD 域同步未启用，请先在「AD 域配置」中启用并保存")
    if not str(config.get("server_url") or "").strip() or not str(config.get("base_dn") or "").strip():
        raise LdapSyncError("AD 域配置不完整，请先在「AD 域配置」中填写服务器地址与 Base DN")
    ldap3, escape_filter_chars = _import_ldap3()
    conn = _connect(
        ldap3,
        config,
        user=str(config.get("bind_dn") or "").strip(),
        password=str(config.get("bind_password") or ""),
    )
    try:
        username_attr = str(config.get("username_attribute") or "sAMAccountName").strip()
        base_filter = str(config.get("user_filter") or "").strip() or "(objectClass=*)"
        escaped = escape_filter_chars(username)
        combined_filter = f"(&{base_filter}({username_attr}={escaped}))"
        try:
            ok = conn.search(
                search_base=str(config.get("base_dn") or "").strip(),
                search_filter=combined_filter,
                search_scope="SUBTREE",
                attributes=[username_attr, "userAccountControl"],
                size_limit=2,
            )
        except Exception as exc:
            raise LdapSyncError(f"查询 AD 域用户失败：{exc}") from exc
        result = getattr(conn, "result", None) or {}
        result_code = result.get("result")
        if not ok and result_code != 0:
            raise LdapSyncError(
                f"查询 AD 域用户失败：{result.get('description') or result.get('message') or '未知错误'}"
            )
        if not conn.entries:
            return False, "AD 域中未找到该账号"
        # 优先选择用户名完全匹配（忽略大小写）的条目
        entry = None
        for item in conn.entries:
            if _first_value(item, username_attr).casefold() == username.casefold():
                entry = item
                break
        if entry is None:
            entry = conn.entries[0]
        user_dn = str(getattr(entry, "entry_dn", "") or "").strip()
        if not user_dn:
            raise LdapSyncError("查询 AD 域用户失败：未获取到用户 DN")
        if _is_disabled_account(entry):
            logger.warning("AD 域用户 %s 认证失败：账号已在 AD 域中禁用", username)
            return False, "账号在 AD 域中已禁用"
    finally:
        try:
            conn.unbind()
        except Exception:
            pass
    # 使用搜索到的用户 DN 与用户输入的密码单独建立连接绑定，由 AD 域真正校验账号密码
    server = _build_server(ldap3, config)
    timeout = int(config.get("connect_timeout") or 1)
    verify_conn = ldap3.Connection(
        server,
        user=user_dn,
        password=password,
        auto_bind=False,
        receive_timeout=max(timeout, 1),
        raise_exceptions=False,
        read_only=True,
    )
    try:
        ok = verify_conn.bind()
    except Exception as exc:
        try:
            verify_conn.unbind()
        except Exception:
            pass
        raise LdapSyncError(f"连接 AD 域服务器失败：{exc}") from exc
    result = getattr(verify_conn, "result", None) or {}
    try:
        verify_conn.unbind()
    except Exception:
        pass
    if ok:
        return True, ""
    # 日志记录 AD 返回码与诊断信息，便于排查密码错误 / 账号锁定 / 过期等原因
    logger.warning(
        "AD 域用户 %s (DN=%s) 认证失败: result=%s description=%s message=%s",
        username,
        user_dn,
        result.get("result"),
        result.get("description"),
        result.get("message"),
    )
    return False, _ad_auth_failure_reason(result)


def verify_ldap_user(db: Session, username: str, password: str) -> bool:
    """兼容旧调用的布尔包装：任何异常都视为认证失败。"""
    try:
        ok, _ = authenticate_ldap_user(db, username, password)
        return ok
    except Exception as exc:
        logger.warning("AD 域用户 %s 认证失败: %s", username, exc)
        return False
