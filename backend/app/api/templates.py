from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.api.serializers import template_dict, version_dict
from app.core.system_log import write_system_log
from app.core.db import get_db
from app.core.deps import get_current_user, require_operator
from app.drivers import VENDORS
from app.models import ConfigTemplate, TemplateVersion, User
from app.models.base import utcnow
from app.schemas import RenderIn, TemplateIn, TemplateUpdate, TemplateVersionIn
from app.services.template_service import TemplateRenderError, render_template

router = APIRouter(prefix="/templates", tags=["网络自动化-配置生成"])


def _get_template(db: Session, template_id: int) -> ConfigTemplate:
    template = db.get(ConfigTemplate, template_id)
    if template is None:
        raise HTTPException(status_code=404, detail="模板不存在")
    return template


def _validate_vendor(vendor: str) -> None:
    if vendor and vendor not in VENDORS:
        raise HTTPException(status_code=400, detail=f"不支持的厂商类型: {vendor}")


@router.get("")
def list_templates(
    q: str = "",
    vendor: str = "",
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=500),
    _: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    query = db.query(ConfigTemplate)
    if q:
        term = f"%{q}%"
        query = query.filter(ConfigTemplate.name.ilike(term))
    if vendor:
        query = query.filter(ConfigTemplate.vendor == vendor)
    total = query.count()
    items = (
        query.order_by(ConfigTemplate.updated_at.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    return {"items": [template_dict(t) for t in items], "total": total}


@router.post("")
def create_template(
    payload: TemplateIn,
    request: Request,
    user: User = Depends(require_operator),
    db: Session = Depends(get_db),
):
    if db.query(ConfigTemplate).filter(ConfigTemplate.name == payload.name).first():
        raise HTTPException(status_code=409, detail="模板名称已存在")
    _validate_vendor(payload.vendor)
    template = ConfigTemplate(
        name=payload.name,
        vendor=payload.vendor,
    )
    template.versions.append(
        TemplateVersion(
            version=1,
            body=payload.body,
            variables_schema=payload.variables_schema,
            changelog=payload.changelog or "创建模板",
            created_by=user.username,
        )
    )
    db.add(template)
    db.commit()
    db.refresh(template)
    write_system_log(user, "template.create", "template", template.id, {"name": template.name}, request)
    return template_dict(template, with_versions=True)


@router.get("/{template_id}")
def get_template(
    template_id: int,
    _: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return template_dict(_get_template(db, template_id), with_versions=True)


@router.put("/{template_id}")
def update_template(
    template_id: int,
    payload: TemplateUpdate,
    request: Request,
    user: User = Depends(require_operator),
    db: Session = Depends(get_db),
):
    template = _get_template(db, template_id)
    data = payload.model_dump(exclude_unset=True)
    body = data.pop("body", None)
    data = {k: v for k, v in data.items() if v is not None}
    if body is not None:
        if not body.strip():
            raise HTTPException(status_code=400, detail="模板内容不能为空")
        current_body = template.versions[0].body if template.versions else ""
        if template.versions:
            # 去掉版本概念后，保存时直接覆盖当前（最新）内容，不再新增版本
            template.versions[0].body = body
            template.versions[0].created_by = user.username
        else:
            template.versions.append(
                TemplateVersion(
                    version=1,
                    body=body,
                    changelog="创建模板",
                    created_by=user.username,
                )
            )
        # 模板内容变化后，旧的已生成配置不再可信，必须重新生成
        if body != current_body:
            template.generated_config = ""
            template.generated_at = None
    if "name" in data and data["name"] != template.name:
        if db.query(ConfigTemplate).filter(ConfigTemplate.name == data["name"]).first():
            raise HTTPException(status_code=409, detail="模板名称已存在")
    if "vendor" in data:
        _validate_vendor(data["vendor"] or "")
    for key, value in data.items():
        setattr(template, key, value)
    db.commit()
    db.refresh(template)
    write_system_log(user, "template.update", "template", template.id, data, request)
    return template_dict(template, with_versions=True)


@router.post("/{template_id}/versions")
def add_version(
    template_id: int,
    payload: TemplateVersionIn,
    request: Request,
    user: User = Depends(require_operator),
    db: Session = Depends(get_db),
):
    template = _get_template(db, template_id)
    if not payload.body.strip():
        raise HTTPException(status_code=400, detail="模板内容不能为空")
    current = (
        db.query(func.max(TemplateVersion.version))
        .filter(TemplateVersion.template_id == template_id)
        .scalar()
        or 0
    )
    version = TemplateVersion(
        template_id=template.id,
        version=current + 1,
        body=payload.body,
        variables_schema=payload.variables_schema,
        changelog=payload.changelog or f"版本 {current + 1}",
        created_by=user.username,
    )
    db.add(version)
    # 新版本意味着模板内容变更，旧生成配置失效
    template.generated_config = ""
    template.generated_at = None
    db.commit()
    db.refresh(version)
    write_system_log(user, "template.version.create", "template", template.id, {"version": version.version}, request)
    return version_dict(version)


@router.post("/{template_id}/render")
def render(
    template_id: int,
    payload: RenderIn,
    _: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    template = _get_template(db, template_id)
    version = None
    if payload.version_id:
        version = db.get(TemplateVersion, payload.version_id)
        if version is None or version.template_id != template.id:
            raise HTTPException(status_code=404, detail="模板版本不存在")
    elif template.versions:
        version = template.versions[0]
    if version is None:
        raise HTTPException(status_code=400, detail="模板还没有版本")
    try:
        rendered = render_template(
            version.body, payload.variables, version.variables_schema
        )
    except TemplateRenderError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"rendered": rendered, "version_id": version.id, "version": version.version}


@router.post("/{template_id}/generate")
def generate_config(
    template_id: int,
    payload: RenderIn,
    request: Request,
    user: User = Depends(require_operator),
    db: Session = Depends(get_db),
):
    """渲染模板并把结果保存为该模板最新的「已生成配置」。"""
    template = _get_template(db, template_id)
    version = None
    if payload.version_id:
        version = db.get(TemplateVersion, payload.version_id)
        if version is None or version.template_id != template.id:
            raise HTTPException(status_code=404, detail="模板版本不存在")
    elif template.versions:
        version = template.versions[0]
    if version is None:
        raise HTTPException(status_code=400, detail="模板还没有内容")
    try:
        rendered = render_template(
            version.body, payload.variables, version.variables_schema
        )
    except TemplateRenderError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not rendered.strip():
        raise HTTPException(status_code=400, detail="渲染结果为空，无法生成配置")
    template.generated_config = rendered
    template.generated_at = utcnow()
    db.commit()
    db.refresh(template)
    write_system_log(
        user,
        "template.generate",
        "template",
        template.id,
        {"name": template.name, "size": len(rendered)},
        request,
    )
    return template_dict(template, with_versions=True)


@router.delete("/{template_id}")
def delete_template(
    template_id: int,
    request: Request,
    user: User = Depends(require_operator),
    db: Session = Depends(get_db),
):
    template = _get_template(db, template_id)
    db.delete(template)
    db.commit()
    write_system_log(user, "template.delete", "template", template_id, {"name": template.name}, request)
    return {"ok": True}
