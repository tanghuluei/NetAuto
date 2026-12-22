"""业务工单工作台统计：按角色返回待办与工单概览。"""

from __future__ import annotations

from sqlalchemy.orm import Session

from app.api.serializers import iso
from app.models import InternationalRequest, IpBinding, MacWhitelist, User
from app.services.network.config import can_approve, can_view_all

MODULES = {
    "mac_whitelist": (MacWhitelist, "MAC白名单"),
    "ip_binding": (IpBinding, "IP-MAC绑定"),
    "international": (InternationalRequest, "国际网权限"),
}

STATUSES = ("pending", "approved", "deploying", "deployed", "failed", "rejected")


def _title(item, module: str) -> str:
    if module == "ip_binding":
        return f"{item.ip_address} ({item.mac_address})"
    if module == "international":
        return item.mac_address
    return f"{item.mac_address} ({item.user_name})"


def _location(item, module: str) -> str:
    if module == "ip_binding":
        return item.campus or ""
    return "/".join(item.locations or [])


def stats(db: Session, user: User) -> dict:
    view_all = can_view_all(user)
    modules: dict[str, dict[str, int]] = {}
    for module, (model, _label) in MODULES.items():
        query = db.query(model)
        if not view_all:
            query = query.filter(model.applicant_id == user.id)
        counts = {
            status: query.filter(model.status == status).count() for status in STATUSES
        }
        # 已撤销工单不再计入“已生效”，与列表状态展示保持一致
        counts["deployed"] = (
            query.filter(model.status == "deployed")
            .filter(model.undo_status != "undone")
            .count()
        )
        counts["total"] = query.count()
        modules[module] = counts

    totals = {status: sum(module[status] for module in modules.values()) for status in STATUSES}
    totals["total"] = sum(module["total"] for module in modules.values())
    return {
        "scope": "all" if view_all else "mine",
        "modules": modules,
        "totals": totals,
    }


def my_requests(db: Session, user: User, limit: int = 20) -> list[dict]:
    items: list[dict] = []
    for module, (model, label) in MODULES.items():
        rows = (
            db.query(model)
            .filter(model.applicant_id == user.id)
            .order_by(model.id.desc())
            .limit(max(1, limit))
            .all()
        )
        for row in rows:
            items.append(
                {
                    "module": module,
                    "type_label": label,
                    "id": row.id,
                    "title": _title(row, module),
                    "biz_type": row.biz_type,
                    "location": _location(row, module),
                    "status": row.status,
                    "undo_status": row.undo_status or "",
                    "created_at": iso(row.created_at),
                }
            )
    items.sort(key=lambda entry: entry["created_at"] or "", reverse=True)
    return items[: max(1, limit)]


def pending_tasks(db: Session, user: User, limit: int = 50) -> list[dict]:
    tasks: list[dict] = []
    for module, (model, label) in MODULES.items():
        if can_approve(db, module, user):
            rows = (
                db.query(model)
                .filter(model.status == "pending")
                .order_by(model.id.desc())
                .limit(max(1, limit))
                .all()
            )
            for row in rows:
                tasks.append(
                    {
                        "module": module,
                        "action": "approve",
                        "type_label": f"{label}审批",
                        "id": row.id,
                        "title": _title(row, module),
                        "biz_type": row.biz_type,
                        "location": _location(row, module),
                        "created_at": iso(row.created_at),
                    }
                )

    if user.role == "admin":
        for module, (model, label) in MODULES.items():
            rows = (
                db.query(model)
                .filter(model.status == "approved")
                .order_by(model.id.desc())
                .limit(max(1, limit))
                .all()
            )
            for row in rows:
                tasks.append(
                    {
                        "module": module,
                        "action": "deploy",
                        "type_label": f"{label}下发",
                        "id": row.id,
                        "title": _title(row, module),
                        "biz_type": row.biz_type,
                        "location": _location(row, module),
                        "created_at": iso(row.created_at),
                    }
                )

    tasks.sort(key=lambda entry: entry["created_at"] or "", reverse=True)
    return tasks
