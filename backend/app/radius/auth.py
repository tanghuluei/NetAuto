"""RADIUS 认证源与授权策略评估。

- 认证源：平台本地用户（users 表 local 账号）与 AD 域（复用 ldap.* 配置）；
- 授权策略：按优先级匹配用户 / AD 组 / 平台角色，返回权限等级、VLAN、超时与自定义属性；
- 模拟认证测试：按与真实 Access-Request 相同的认证 / 授权逻辑执行（不经过 UDP）。
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.security import verify_password
from app.models import RadiusNasClient, User
from app.radius.config import get_radius_builtin_config_dict, get_policy_list
from app.radius.constants import (
    RADIUS_ACCESS_ACCEPT,
    RADIUS_ACCESS_REJECT,
    VENDOR_VALUES,
)
from app.radius.protocol import build_authorization_attributes
from app.services.ldap_service import (
    LdapSyncError,
    authenticate_ldap_user,
    get_ad_user_groups,
)

logger = logging.getLogger(__name__)


def _group_match_keys(groups: list[str] | None) -> set[str]:
    """把 AD 组 DN / CN 展开为比较键：完整 DN、首段 RDN、CN 名称均支持匹配。"""
    keys: set[str] = set()
    for raw in groups or []:
        text = str(raw or "").strip()
        if not text:
            continue
        keys.add(text.casefold())
        first = text.split(",", 1)[0].strip()
        if first:
            keys.add(first.casefold())
            if "=" in first:
                keys.add(first.split("=", 1)[1].strip().casefold())
        if text.casefold().startswith("cn="):
            keys.add(text[3:].split(",", 1)[0].strip().casefold())
    keys.discard("")
    return keys


def evaluate_authorization(
    db: Session,
    username: str,
    groups: list[str] | None = None,
    role: str = "",
) -> dict[str, Any]:
    """按优先级匹配授权策略（数值越小越先匹配），未命中任何策略默认拒绝。"""
    name = str(username or "").strip().casefold()
    group_keys = _group_match_keys(groups)
    role_key = str(role or "").strip().casefold()
    for policy in get_policy_list(db):
        if not policy.enabled:
            continue
        matched = False
        if policy.match_type == "all":
            matched = True
        elif policy.match_type == "user":
            matched = name == str(policy.match_value or "").strip().casefold()
        elif policy.match_type == "group":
            expected = str(policy.match_value or "").strip()
            if expected:
                matched = _group_match_keys([expected]).intersection(group_keys) != set()
        elif policy.match_type == "role":
            expected = str(policy.match_value or "").strip().casefold()
            matched = bool(expected) and role_key == expected
        if not matched:
            continue
        return {
            "matched": True,
            "policy_id": policy.id,
            "policy_name": policy.name,
            "action": policy.action,
            "privilege": policy.privilege,
            "vlan_id": policy.vlan_id,
            "filter_id": policy.filter_id or "",
            "session_timeout": policy.session_timeout,
            "idle_timeout": policy.idle_timeout,
            "custom_attrs": policy.custom_attrs or [],
        }
    return {
        "matched": False,
        "policy_id": None,
        "policy_name": "",
        "action": "deny",
        "privilege": 0,
        "vlan_id": 0,
        "filter_id": "",
        "session_timeout": 0,
        "idle_timeout": 0,
        "custom_attrs": [],
        "reason": "未命中任何授权策略，默认拒绝",
    }


def _username_candidates(raw: str) -> list[str]:
    r"""兼容 DOMAIN\user、user@domain 写法，返回用于查找 / AD 绑定的候选用户名。"""
    name = str(raw or "").strip()
    result: list[str] = []
    if "\\" in name:
        result.append(name.split("\\", 1)[1].strip())
    if "@" in name:
        result.append(name.split("@", 1)[0].strip())
    result.append(name)
    deduped: list[str] = []
    seen: set[str] = set()
    for item in result:
        if item and item.casefold() not in seen:
            seen.add(item.casefold())
            deduped.append(item)
    return deduped


def _find_radius_user(db: Session, raw_username: str) -> User | None:
    for candidate in _username_candidates(raw_username):
        user = db.query(User).filter(User.username == candidate).first()
        if user is not None:
            return user
        user = (
            db.query(User)
            .filter(func.lower(User.username) == candidate.lower())
            .first()
        )
        if user is not None:
            return user
    return None


def authenticate_radius_user(
    db: Session,
    username: str,
    password: str,
    config: dict[str, Any] | None = None,
) -> tuple[bool, str, str, str, User | None]:
    """按配置认证本地用户或 AD 域账号。

    返回 (是否通过, 失败原因, 认证源 local/ldap, 实际认证用户名, User 或 None)。
    AD 认证源直接使用 ldap.* 配置与 bind 校验，可认证未同步到平台但存在于 AD 的账号。
    """
    raw = str(username or "").strip()
    pwd = str(password or "")
    candidates = _username_candidates(raw)
    resolved = candidates[0] if candidates else raw
    if not raw or not pwd:
        return False, "用户名或密码错误", "", resolved, None
    config = config or get_radius_builtin_config_dict(db)
    user = _find_radius_user(db, raw)
    if user is not None:
        resolved = user.username
    if user is not None and (user.source or "local") == "ldap" and not config.get("allow_ldap"):
        return (
            False,
            "该账号为 AD 域账号，RADIUS 服务端未启用 AD 域认证源",
            "ldap",
            resolved,
            user,
        )
    sources = (
        ["local", "ldap"]
        if config.get("auth_order") != "ldap_first"
        else ["ldap", "local"]
    )
    allowed = {
        "local": bool(config.get("allow_local")),
        "ldap": bool(config.get("allow_ldap")),
    }
    last_reason = "用户名或密码错误"
    for source in sources:
        if not allowed.get(source):
            continue
        if source == "local":
            if user is None or (user.source or "local") != "local":
                continue
            if not user.is_active:
                return False, "账号已禁用", "local", resolved, user
            if verify_password(pwd, user.hashed_password):
                return True, "", "local", resolved, user
            last_reason = "用户名或密码错误"
            continue
        # AD 域认证
        if user is not None and (user.source or "local") == "ldap" and not user.is_active:
            return False, "账号已禁用", "ldap", resolved, user
        try:
            ok, reason = authenticate_ldap_user(db, resolved, pwd)
        except LdapSyncError as exc:
            last_reason = str(exc)
            continue
        except Exception:
            logger.exception("AD 域用户 %s 认证异常", resolved)
            last_reason = "AD 域认证异常，请检查 AD 域配置"
            continue
        if ok:
            return True, "", "ldap", resolved, user
        if "未找到" in (reason or ""):
            # 本地同名账号已存在时保持通用提示，避免对外泄露账号是否存在
            if user is None:
                last_reason = reason or "AD 域中未找到该账号"
            continue
        return False, reason or "AD 域认证失败", "ldap", resolved, user
    return False, last_reason, "", resolved, user


def parse_groups_input(raw: Any) -> list[str]:
    """解析测试表单中逗号分隔的 AD 组字符串。"""
    text = str(raw or "").replace("，", ",")
    return [item.strip() for item in text.split(",") if item.strip()]


def simulate_radius_auth(db: Session, payload: dict[str, Any]) -> dict[str, Any]:
    """不经过 UDP，按与真实 Access-Request 相同的认证 / 授权逻辑模拟一次认证测试。"""
    username = str(payload.get("username") or "").strip()
    password = str(payload.get("password") or "")
    config = get_radius_builtin_config_dict(db)
    nas_client: RadiusNasClient | None = None
    nas_client_id = payload.get("nas_client_id")
    if nas_client_id:
        try:
            nas_client = db.get(RadiusNasClient, int(nas_client_id))
        except (TypeError, ValueError):
            nas_client = None
    vendor = (
        nas_client.vendor
        if nas_client is not None and (nas_client.vendor or "") in VENDOR_VALUES
        else config["default_vendor"]
    )
    ok, reason, auth_source, resolved_username, user = authenticate_radius_user(
        db, username, password, config
    )
    if not ok:
        return {
            "ok": False,
            "status": "reject",
            "reply_code": RADIUS_ACCESS_REJECT,
            "reply_message": reason or "认证失败",
            "auth_source": auth_source,
            "username": resolved_username or username,
            "groups": [],
            "authorization": None,
            "reply_attributes": [],
            "vendor": vendor,
        }
    groups: list[str] = []
    if payload.get("groups"):
        groups = parse_groups_input(payload.get("groups"))
    elif auth_source == "ldap" and resolved_username:
        groups = get_ad_user_groups(db, resolved_username)
    role = user.role if user is not None else ""
    authorization = evaluate_authorization(db, resolved_username, groups, role)
    if authorization.get("action") != "allow":
        return {
            "ok": False,
            "status": "reject",
            "reply_code": RADIUS_ACCESS_REJECT,
            "reply_message": authorization.get("reason") or "未命中授权策略，默认拒绝",
            "auth_source": auth_source,
            "username": resolved_username,
            "groups": groups,
            "authorization": authorization,
            "reply_attributes": [],
            "vendor": vendor,
        }
    _, described = build_authorization_attributes(authorization, vendor)
    return {
        "ok": True,
        "status": "accept",
        "reply_code": RADIUS_ACCESS_ACCEPT,
        "reply_message": "认证通过",
        "auth_source": auth_source,
        "username": resolved_username,
        "groups": groups,
        "role": role,
        "authorization": authorization,
        "reply_attributes": described,
        "vendor": vendor,
    }
