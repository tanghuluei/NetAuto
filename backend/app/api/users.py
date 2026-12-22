from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.orm import Session

from app.api.serializers import user_dict
from app.core.system_log import write_system_log
from app.core.db import get_db
from app.core.deps import require_admin
from app.core.security import hash_password, validate_password_policy
from app.models import LdapSyncRun, User
from app.models.base import utcnow
from app.schemas import (
    LdapBatchIdsIn,
    LdapBatchUpdateIn,
    LdapConfigUpdate,
    UserCreate,
    UserUpdate,
)
from app.services.auth_session_service import revoke_all_user_refresh_tokens
from app.services.ldap_service import (
    LDAP_SYNC_LOCK_NAME,
    LdapSyncError,
    browse_ldap_directory,
    create_ldap_sync_run,
    get_ldap_config,
    save_ldap_config,
    serialize_ldap_sync_run,
    validate_ldap_sync_ready,
)
from app.services.locks import LockBusyError, named_lock
from app.services.task_runner import dispatch_ldap_sync

router = APIRouter(prefix="/users", tags=["用户管理"])


def _ensure_password_policy(password: str) -> None:
    """按内置密码策略（最小 8 位、至少 3 种字符类型）校验本地用户密码。"""
    message = validate_password_policy(password)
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
    _ensure_password_policy(payload.password)
    user = User(
        username=payload.username,
        full_name=payload.full_name,
        role=payload.role,
        is_active=payload.is_active,
        hashed_password=hash_password(payload.password),
        # 首次登录改密由弹窗开关逐用户控制，默认开启
        must_change_password=bool(payload.must_change_password),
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
        _ensure_password_policy(password)
        user.hashed_password = hash_password(password)
        # 管理员改密默认标记待改密；调用方显式传入开关时以开关为准
        if "must_change_password" not in data:
            user.must_change_password = True
        user.token_version = (user.token_version or 0) + 1
    for key, value in data.items():
        setattr(user, key, value)
    if user.id == admin.id and not user.is_active:
        raise HTTPException(status_code=400, detail="不能禁用当前登录账号")
    if password or data.get("is_active") is False:
        # 管理员改密或禁用账号时，立即撤销该账号所有设备的 Refresh 会话
        revoke_all_user_refresh_tokens(db, user.id)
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
    revoke_all_user_refresh_tokens(db, user.id)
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


@router.get("/sync/browse")
def browse_sync_directory(
    dn: str = "",
    q: str = "",
    _: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """只读浏览 / 搜索 AD 目录（OU / 容器 / 组 / 用户明细），用于选择同步范围。"""
    try:
        return browse_ldap_directory(db, dn, q)
    except LdapSyncError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/sync/batch-update")
def batch_update_synced_users(
    payload: LdapBatchUpdateIn,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """批量修改平台同步用户的角色 / 启用状态，不向 AD 域发送任何写操作。"""
    if payload.role is None and payload.is_active is None:
        raise HTTPException(status_code=400, detail="请至少选择一项要批量修改的内容（角色 / 启用状态）")
    ids = sorted({int(item) for item in payload.ids})
    if not ids:
        raise HTTPException(status_code=400, detail="请至少选择一个同步用户")
    users = (
        db.query(User)
        .filter(User.id.in_(ids), User.source == "ldap")
        .all()
    )
    if not users:
        raise HTTPException(status_code=404, detail="同步用户不存在")
    if payload.is_active is False and any(user.id == admin.id for user in users):
        raise HTTPException(status_code=400, detail="不能禁用当前登录账号")
    for user in users:
        if payload.role is not None:
            user.role = payload.role
        if payload.is_active is not None:
            user.is_active = payload.is_active
        if payload.is_active is False:
            # 禁用同步账号时撤销其 Refresh 会话，避免重新启用后旧会话仍可续期
            revoke_all_user_refresh_tokens(db, user.id)
    db.commit()
    changes: dict[str, Any] = {"count": len(users)}
    if payload.role is not None:
        changes["role"] = payload.role
    if payload.is_active is not None:
        changes["is_active"] = payload.is_active
    write_system_log(
        admin,
        "ldap.batch_update",
        "user",
        {
            "count": len(users),
            "usernames": [user.username for user in users[:20]],
            "truncated": len(users) > 20,
            **{k: v for k, v in changes.items() if k != "count"},
        },
        request,
    )
    return {"updated": len(users)}


@router.post("/sync/batch-delete")
def batch_delete_synced_users(
    payload: LdapBatchIdsIn,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """批量删除平台同步账号记录：仅删除本地 users 表中的同步账号，绝不影响 AD 域。"""
    ids = sorted({int(item) for item in payload.ids})
    if not ids:
        raise HTTPException(status_code=400, detail="请至少选择一个同步用户")
    users = (
        db.query(User)
        .filter(User.id.in_(ids), User.source == "ldap")
        .all()
    )
    if not users:
        raise HTTPException(status_code=404, detail="同步用户不存在")
    if any(user.id == admin.id for user in users):
        raise HTTPException(status_code=400, detail="不能删除当前登录账号")
    usernames = [user.username for user in users]
    for user in users:
        revoke_all_user_refresh_tokens(db, user.id)
        db.delete(user)
    db.commit()
    write_system_log(
        admin,
        "ldap.batch_delete",
        "user",
        {
            "count": len(usernames),
            "usernames": usernames[:20],
            "truncated": len(usernames) > 20,
        },
        request,
    )
    return {"deleted": len(usernames)}


@router.get("/sync/config")
def get_sync_config(
    _: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    # 管理员页面返回解密后的绑定密码供 * 掩码展示与按住眼睛查看明文（仅管理员接口）
    return get_ldap_config(db, include_password=True)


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
    return get_ldap_config(db, include_password=True)


@router.post("/sync/run")
def run_sync(
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """提交 AD 域手动同步到后台执行，立即返回运行记录 ID，由页面轮询同步状态。"""
    try:
        validate_ldap_sync_ready(db)
        # 提交前探测互斥锁：已有同步（手动或定时任务）执行中时直接返回 409，避免误建失败记录
        try:
            with named_lock(LDAP_SYNC_LOCK_NAME, timeout=0):
                pass
        except LockBusyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
    except LdapSyncError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    run = create_ldap_sync_run(db, admin.username)
    # 先记录“已提交”审计日志再派发：本地线程可能很快完成并写入结果日志，
    # 先写提交日志可避免系统日志顺序倒置
    write_system_log(
        admin,
        "ldap.sync",
        "user",
        {"ok": True, "pending": True, "run_id": run.id},
        request,
    )
    try:
        dispatch_ldap_sync(run.id)
    except Exception as exc:
        run.status = "failed"
        run.error = f"任务派发失败: {exc}"[:4000]
        run.finished_at = utcnow()
        db.commit()
        write_system_log(
            admin,
            "ldap.sync",
            "user",
            {
                "ok": False,
                "error": str(exc),
                "run_id": run.id,
                "trigger": "manual",
            },
            request,
        )
        raise HTTPException(status_code=500, detail="同步任务派发失败，请稍后重试") from exc
    return {
        "ok": True,
        "pending": True,
        "run_id": run.id,
        "message": "同步已提交后台执行",
        "run": serialize_ldap_sync_run(run),
    }


@router.get("/sync/runs/{run_id}")
def get_sync_run(
    run_id: int,
    _: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """查询 AD 域手动同步后台运行状态与结果，供页面轮询。"""
    run = db.get(LdapSyncRun, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="同步运行记录不存在")
    return serialize_ldap_sync_run(run)


@router.get("/sync/runs")
def list_sync_runs(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    _: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """分页查询 AD 域手动同步后台运行记录（最新在前）。"""
    query = db.query(LdapSyncRun)
    total = query.count()
    runs = (
        query.order_by(LdapSyncRun.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    return {
        "items": [serialize_ldap_sync_run(run) for run in runs],
        "total": total,
    }
