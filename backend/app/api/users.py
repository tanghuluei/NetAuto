from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.orm import Session

from app.api.serializers import user_dict
from app.core.system_log import write_system_log
from app.core.db import get_db
from app.core.deps import require_admin
from app.core.security import hash_password, validate_password_policy
from app.models import User
from app.schemas import LdapConfigUpdate, UserCreate, UserUpdate
from app.services.ldap_service import (
    LdapSyncError,
    get_ldap_config,
    save_ldap_config,
    sync_ldap_users,
)
from app.services.settings_service import get_runtime_settings

router = APIRouter(prefix="/users", tags=["用户管理"])


def _ensure_password_policy(db: Session, password: str) -> None:
    min_length = int(
        getattr(get_runtime_settings(db), "password_min_length", 6) or 6
    )
    message = validate_password_policy(password, min_length)
    if message:
        raise HTTPException(status_code=400, detail=message)


def _get_local_user(db: Session, user_id: int) -> User:
    user = (
        db.query(User)
        .filter(User.id == user_id, User.source == "local")
        .first()
    )
    if user is None:
        raise HTTPException(status_code=404, detail="本地用户不存在")
    return user


@router.get("/local")
def list_local_users(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=500),
    q: str = "",
    _: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    query = db.query(User).filter(User.source == "local")
    if q:
        term = f"%{q}%"
        query = query.filter(User.username.ilike(term) | User.full_name.ilike(term))
    total = query.count()
    users = (
        query.order_by(User.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    return {"items": [user_dict(u) for u in users], "total": total}


@router.post("/local")
def create_local_user(
    payload: UserCreate,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    if db.query(User).filter(User.username == payload.username).first():
        raise HTTPException(status_code=409, detail="用户名已存在")
    _ensure_password_policy(db, payload.password)
    user = User(
        username=payload.username,
        full_name=payload.full_name,
        email=payload.email,
        role=payload.role,
        is_active=payload.is_active,
        hashed_password=hash_password(payload.password),
        must_change_password=bool(
            getattr(get_runtime_settings(db), "force_change_on_first_login", True)
        ),
        source="local",
        ldap_dn="",
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    write_system_log(admin, "user.create", "user", {"username": user.username}, request)
    return user_dict(user)


@router.put("/local/{user_id}")
def update_local_user(
    user_id: int,
    payload: UserUpdate,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    user = _get_local_user(db, user_id)
    data = payload.model_dump(exclude_unset=True)
    data = {k: v for k, v in data.items() if v is not None}
    password = data.pop("password", None)
    if password:
        _ensure_password_policy(db, password)
        user.hashed_password = hash_password(password)
        user.must_change_password = True
        user.token_version = (user.token_version or 0) + 1
    for key, value in data.items():
        setattr(user, key, value)
    if user.id == admin.id and not user.is_active:
        raise HTTPException(status_code=400, detail="不能禁用当前登录账号")
    db.commit()
    write_system_log(admin, "user.update", "user", data, request)
    return user_dict(user)


@router.delete("/local/{user_id}")
def delete_local_user(
    user_id: int,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    user = _get_local_user(db, user_id)
    if user.id == admin.id:
        raise HTTPException(status_code=400, detail="不能删除当前登录账号")
    db.delete(user)
    db.commit()
    write_system_log(admin, "user.delete", "user", {"username": user.username}, request)
    return {"ok": True}


@router.get("/sync")
def list_synced_users(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=500),
    q: str = "",
    _: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    query = db.query(User).filter(User.source == "ldap")
    if q:
        term = f"%{q}%"
        query = query.filter(
            User.username.ilike(term)
            | User.full_name.ilike(term)
            | User.email.ilike(term)
            | User.ldap_dn.ilike(term)
        )
    total = query.count()
    users = (
        query.order_by(User.username.asc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    return {"items": [user_dict(u) for u in users], "total": total}


@router.get("/sync/config")
def get_sync_config(
    _: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    # 管理员页面只接收是否已设置密码，不返回明文绑定密码
    return get_ldap_config(db, include_password=False)


@router.put("/sync/config")
def update_sync_config(
    payload: LdapConfigUpdate,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    values = payload.model_dump(exclude={"clear_bind_password"})
    password_provided = False
    if payload.clear_bind_password:
        values["bind_password"] = ""
        password_provided = True
    elif payload.bind_password:
        # 密码留空表示保持原绑定密码
        password_provided = True
    else:
        values.pop("bind_password", None)
    try:
        save_ldap_config(
            db,
            values,
            admin.username,
            password_provided=password_provided,
        )
    except LdapSyncError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    detail = {
        key: value
        for key, value in values.items()
        if key != "bind_password"
    }
    detail["bind_password_changed"] = password_provided
    write_system_log(admin, "ldap.config_update", "user", detail, request)
    return get_ldap_config(db, include_password=False)


@router.post("/sync/run")
def run_sync(
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    try:
        stats = sync_ldap_users(db)
    except LdapSyncError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    write_system_log(admin, "ldap.sync", "user", stats, request)
    return {"ok": True, "stats": stats}
