"""业务工单运行期配置：审批开关、下发确认、审批人、DHCP 超时。"""

from typing import Any

from sqlalchemy.orm import Session

from app.models import SystemSetting, User

MODULE_KEYS = {
    "mac_whitelist": "network.mac_whitelist_require_approval",
    "ip_binding": "network.ip_binding_require_approval",
    "international": "network.international_require_approval",
}

DEPLOY_CONFIRM_KEYS = {
    "mac_whitelist": "network.mac_whitelist_deploy_confirm",
    "ip_binding": "network.ip_binding_deploy_confirm",
    "international": "network.international_deploy_confirm",
}

APPROVERS_KEYS = {
    "mac_whitelist": "network.mac_whitelist_approvers",
    "ip_binding": "network.ip_binding_approvers",
    "international": "network.international_approvers",
}

MODULE_LABELS = {
    "mac_whitelist": "MAC白名单",
    "ip_binding": "IP-MAC绑定",
    "international": "国际网权限",
}

# 与 settings_service.SETTING_DEFINITIONS 中的默认值保持一致
APPROVAL_DEFAULTS = {
    "mac_whitelist": False,
    "ip_binding": False,
    "international": True,
}


def get_setting_value(db: Session, key: str, default: Any = None) -> Any:
    row = db.get(SystemSetting, key)
    if row is None or row.value is None:
        return default
    return row.value


def is_approval_required(db: Session, module: str) -> bool:
    key = MODULE_KEYS.get(module)
    if not key:
        return False
    return bool(get_setting_value(db, key, APPROVAL_DEFAULTS.get(module, False)))


def initial_status(db: Session, module: str) -> str:
    """根据审批开关返回提交后的初始状态：pending=待审批 / approved=待下发。"""
    return "pending" if is_approval_required(db, module) else "approved"


def deploy_confirm_enabled(db: Session, module: str) -> bool:
    """下发前确认开关：开启时 approved 显示下发按钮，点击预览确认后下发。"""
    key = DEPLOY_CONFIRM_KEYS.get(module)
    if not key:
        return True
    return bool(get_setting_value(db, key, True))


def get_approvers(db: Session, module: str) -> list[str]:
    """自定义审批人用户名列表（逗号分隔），空列表表示默认 approver 角色可审批。"""
    key = APPROVERS_KEYS.get(module)
    if not key:
        return []
    raw = get_setting_value(db, key, "")
    if isinstance(raw, (list, tuple)):
        return [str(item).strip() for item in raw if str(item).strip()]
    return [part.strip() for part in str(raw or "").replace("，", ",").split(",") if part.strip()]


def can_approve(db: Session, module: str, user: User) -> bool:
    """管理员恒可审批；配置了审批人列表时按用户名；列表为空时默认 approver 角色。"""
    if getattr(user, "role", "") == "admin":
        return True
    approvers = get_approvers(db, module)
    if approvers:
        return getattr(user, "username", "") in approvers
    return getattr(user, "role", "") == "approver"


def can_view_all(user: User) -> bool:
    """工单列表可见范围：管理员/审批人看全部，操作员/查看者只看自己的。"""
    return getattr(user, "role", "") in ("admin", "approver")


def dhcp_ps_timeout(db: Session) -> int:
    try:
        return int(get_setting_value(db, "network.dhcp_ps_timeout", 60))
    except (TypeError, ValueError):
        return 60


def network_public_settings(db: Session, user: User) -> dict[str, Any]:
    """返回给前端的业务工单开关与当前用户审批权限。"""
    return {
        "mac_whitelist_require_approval": is_approval_required(db, "mac_whitelist"),
        "ip_binding_require_approval": is_approval_required(db, "ip_binding"),
        "international_require_approval": is_approval_required(db, "international"),
        "mac_whitelist_deploy_confirm": deploy_confirm_enabled(db, "mac_whitelist"),
        "ip_binding_deploy_confirm": deploy_confirm_enabled(db, "ip_binding"),
        "international_deploy_confirm": deploy_confirm_enabled(db, "international"),
        "import_export_enabled": bool(
            get_setting_value(db, "network.import_export_enabled", True)
        ),
        "can_approve": {
            module: can_approve(db, module, user)
            for module in MODULE_KEYS
        },
    }
