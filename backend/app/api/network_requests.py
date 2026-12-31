"""业务工单接口：MAC 白名单 / IP-MAC 绑定 / 国际网权限。

三类工单共享同一套路由与流程，仅请求模型和业务标签不同。
"""

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.api.serializers import network_deploy_task_dict
from app.core.db import get_db
from app.core.deps import require_admin, require_applicant, require_approver
from app.models import NetworkDeployTask, User
from app.schemas_network import (
    ApprovalAction,
    BatchDeletePayload,
    InternationalPayload,
    InternationalUpdate,
    IpBindingPayload,
    IpBindingUpdate,
    MacWhitelistPayload,
    MacWhitelistUpdate,
    ScopeResolvePayload,
)
from app.services.network import workflow
from app.services.network.config import can_approve, can_view_all

MODULE_CONFIG = {
    "mac_whitelist": {
        "prefix": "/network/mac-whitelist",
        "label": "MAC白名单",
        "create": MacWhitelistPayload,
        "update": MacWhitelistUpdate,
    },
    "ip_binding": {
        "prefix": "/network/ip-binding",
        "label": "IP-MAC绑定",
        "create": IpBindingPayload,
        "update": IpBindingUpdate,
    },
    "international": {
        "prefix": "/network/international",
        "label": "国际网权限",
        "create": InternationalPayload,
        "update": InternationalUpdate,
    },
}


def _list_filters(module: str, model, query, status: str, keyword: str, location: str, campus: str):
    if status == "undone":
        # 已撤销工单使用独立 undo_status 标记，状态筛选单独支持
        query = query.filter(model.undo_status == "undone")
    elif status == "undo_failed":
        # 撤销失败工单同样由独立 undo_status 标记，便于管理员筛选后重试撤销
        query = query.filter(model.undo_status == "undo_failed")
    elif status:
        query = query.filter(model.status == status, model.undo_status != "undone")
    if keyword:
        # 关键词统一覆盖证件字段、事由与申请人，列表与待审批搜索保持一致
        if module == "ip_binding":
            query = query.filter(
                or_(
                    model.ip_address.contains(keyword),
                    model.mac_address.contains(keyword),
                    model.user_name.contains(keyword),
                    model.reason.contains(keyword),
                    model.applicant_name.contains(keyword),
                )
            )
        elif module == "international":
            query = query.filter(
                or_(
                    model.mac_address.contains(keyword),
                    model.reason.contains(keyword),
                    model.applicant_name.contains(keyword),
                )
            )
        else:
            query = query.filter(
                or_(
                    model.mac_address.contains(keyword),
                    model.user_name.contains(keyword),
                    model.reason.contains(keyword),
                    model.applicant_name.contains(keyword),
                )
            )
    if location and module in ("mac_whitelist", "international"):
        query = query.filter(model.locations.contains(location))
    if campus and module == "ip_binding":
        query = query.filter(model.campus == campus)
    return query


def _build_router(module: str, prefix: str, label: str, create_model, update_model) -> APIRouter:
    model = workflow.MODULE_MODELS[module]
    router = APIRouter(prefix=prefix, tags=[label])

    def list_items(
        status: str = "",
        keyword: str = "",
        location: str = "",
        campus: str = "",
        page: int = 1,
        page_size: int = 20,
        db: Session = Depends(get_db),
        user: User = Depends(require_applicant),
    ):
        query = db.query(model)
        if not can_view_all(user):
            query = query.filter(model.applicant_id == user.id)
        query = _list_filters(module, model, query, status, keyword, location, campus)
        page = max(1, page)
        page_size = min(max(1, page_size), 200)
        total = query.count()
        items = (
            query.order_by(model.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
            .all()
        )
        return {
            "items": workflow.batch_request_dict(items, module, db),
            "total": total,
            "page": page,
            "page_size": page_size,
        }

    list_items.__name__ = f"network_{module}_list"
    router.add_api_route("", list_items, methods=["GET"], summary=f"{label}列表")

    def pending_approval(
        keyword: str = "",
        page: int = Query(1, ge=1),
        page_size: int = Query(20, ge=1, le=200),
        db: Session = Depends(get_db),
        user: User = Depends(require_approver),
    ):
        if not can_approve(db, module, user):
            raise HTTPException(status_code=403, detail=f"您没有被授权审批{label}申请")
        query = _list_filters(
            module, model, db.query(model), "pending", keyword, "", ""
        )
        total = query.count()
        items = (
            query.order_by(model.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
            .all()
        )
        return {
            "items": workflow.batch_request_dict(items, module, db),
            "total": total,
            "page": page,
            "page_size": page_size,
        }

    pending_approval.__name__ = f"network_{module}_pending_approval"
    router.add_api_route(
        "/pending-approval", pending_approval, methods=["GET"], summary=f"{label}待审批列表"
    )

    def create_item(
        payload: create_model,
        db: Session = Depends(get_db),
        user: User = Depends(require_applicant),
    ):
        item = workflow.create_request(db, module, payload, user)
        response = {
            "id": item.id,
            "message": f"{label}申请已提交",
            "status": item.status,
        }
        if module == "ip_binding":
            response["scope_id"] = item.scope_id
            response["dhcp_server_name"] = item.dhcp_server.name if item.dhcp_server else ""
        response.update(workflow.auto_deploy_response(db, module, item, user))
        return response

    create_item.__name__ = f"network_{module}_create"
    router.add_api_route("", create_item, methods=["POST"], summary=f"提交{label}申请")

    def update_item(
        item_id: int,
        payload: update_model,
        db: Session = Depends(get_db),
        user: User = Depends(require_applicant),
    ):
        item = workflow.get_request_or_404(db, module, item_id)
        item = workflow.update_request(db, module, item, payload, user)
        response = {
            "message": "修改成功, 已重新提交审批",
            "status": item.status,
        }
        response.update(workflow.auto_deploy_response(db, module, item, user))
        return response

    update_item.__name__ = f"network_{module}_update"
    router.add_api_route("/{item_id}", update_item, methods=["PUT"], summary=f"编辑被驳回的{label}申请")

    def approve_item(
        item_id: int,
        payload: ApprovalAction,
        db: Session = Depends(get_db),
        user: User = Depends(require_approver),
    ):
        if not can_approve(db, module, user):
            raise HTTPException(status_code=403, detail=f"您没有被授权审批{label}申请")
        item = workflow.get_request_or_404(db, module, item_id)
        item = workflow.approve_request(db, module, item, payload.approved, payload.comment, user)
        response = {"message": "审批通过" if payload.approved else "已驳回"}
        if payload.approved:
            extra = workflow.auto_deploy_response(db, module, item, user)
            if extra:
                extra["message"] = f"审批通过, {extra['message']}"
                response.update(extra)
        return response

    approve_item.__name__ = f"network_{module}_approve"
    router.add_api_route("/{item_id}/approve", approve_item, methods=["POST"], summary=f"审批{label}申请")

    def preview_item(
        item_id: int,
        action: str = Query("deploy", description="deploy=下发预览 / undo=撤销预览"),
        db: Session = Depends(get_db),
        _: User = Depends(require_admin),
    ):
        return workflow.preview_request(db, module, item_id, action)

    preview_item.__name__ = f"network_{module}_preview"
    router.add_api_route(
        "/deploy-preview/{item_id}",
        preview_item,
        methods=["GET"],
        summary=f"{label}下发/撤销预览",
    )

    def deploy_item(
        item_id: int,
        db: Session = Depends(get_db),
        user: User = Depends(require_admin),
    ):
        return workflow.do_deploy(db, module, item_id, user)

    deploy_item.__name__ = f"network_{module}_deploy"
    router.add_api_route("/deploy/{item_id}", deploy_item, methods=["POST"], summary=f"下发{label}")

    def retry_item(
        item_id: int,
        db: Session = Depends(get_db),
        user: User = Depends(require_admin),
    ):
        # 重试只克隆最近一次下发任务的失败目标，已成功目标不重复执行
        return workflow.retry_deploy(db, module, item_id, user)

    retry_item.__name__ = f"network_{module}_retry"
    router.add_api_route("/retry/{item_id}", retry_item, methods=["POST"], summary=f"重试{label}下发")

    def undo_item(
        item_id: int,
        db: Session = Depends(get_db),
        user: User = Depends(require_admin),
    ):
        # 独立撤销：成功后工单才允许删除，失败保留工单并支持仅重试失败目标
        return workflow.undo_request(db, module, item_id, user)

    undo_item.__name__ = f"network_{module}_undo"
    router.add_api_route("/undo/{item_id}", undo_item, methods=["POST"], summary=f"撤销{label}")

    def delete_item(
        item_id: int,
        db: Session = Depends(get_db),
        user: User = Depends(require_admin),
    ):
        return workflow.delete_request(db, module, item_id, user)

    delete_item.__name__ = f"network_{module}_delete"
    router.add_api_route("/{item_id}", delete_item, methods=["DELETE"], summary=f"删除{label}工单")

    def batch_delete(
        payload: BatchDeletePayload,
        db: Session = Depends(get_db),
        user: User = Depends(require_admin),
    ):
        return workflow.batch_delete_requests(db, module, payload.ids, user)

    batch_delete.__name__ = f"network_{module}_batch_delete"
    router.add_api_route(
        "/batch-delete", batch_delete, methods=["POST"], summary=f"批量删除{label}工单"
    )

    return router


router = APIRouter()
for _module, _config in MODULE_CONFIG.items():
    router.include_router(
        _build_router(
            _module,
            _config["prefix"],
            _config["label"],
            _config["create"],
            _config["update"],
        )
    )

# IP-MAC 绑定提交前按 IP/园区/业务类型试解析 DHCP Scope，仅用于前端表单提示，
# 正式提交时仍由 workflow.create_request 重新解析并以提交结果为准。
scope_router = APIRouter(prefix="/network/ip-binding", tags=["IP-MAC绑定"])


def _resolve_scope_preview(
    payload: ScopeResolvePayload,
    db: Session = Depends(get_db),
    _: User = Depends(require_applicant),
):
    server, scope_id = workflow.resolve_scope(db, payload.ip_address, payload.campus, payload.biz_type)
    if not server:
        return {"matched": False, "scope_id": "", "server_name": "", "server_ip": ""}
    return {
        "matched": True,
        "scope_id": scope_id or "",
        "server_name": server.name,
        "server_ip": server.ip_address,
    }


_resolve_scope_preview.__name__ = "network_ip_binding_resolve_scope"
scope_router.add_api_route(
    "/resolve-scope",
    _resolve_scope_preview,
    methods=["POST"],
    summary="试解析 IP-MAC 绑定 DHCP Scope",
)

router.include_router(scope_router)

# 业务工单下发任务查询：下发/重试提交后前端轮询任务进度与结果
deploy_task_router = APIRouter(prefix="/network/deploy-tasks", tags=["业务工单-下发任务"])


def _get_deploy_task(
    task_id: int,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    task = db.get(NetworkDeployTask, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="下发任务不存在")
    return network_deploy_task_dict(task, with_targets=True)


_get_deploy_task.__name__ = "network_deploy_task_detail"
deploy_task_router.add_api_route(
    "/{task_id}",
    _get_deploy_task,
    methods=["GET"],
    summary="查询业务工单下发任务",
)

router.include_router(deploy_task_router)
