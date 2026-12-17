from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.orm import Session

from app.api.serializers import user_dict
from app.core.system_log import write_system_log
from app.core.db import get_db
from app.core.deps import require_admin
from app.core.security import hash_password, validate_password_policy
from app.models import User
from app.schemas import UserCreate, UserUpdate
from app.services.settings_service import get_runtime_settings

router = APIRouter(prefix="/users", tags=["系统管理-用户管理"])


def _ensure_password_policy(db: Session, password: str) -> None:
    min_length = int(
        getattr(get_runtime_settings(db), "password_min_length", 6) or 6
    )
    message = validate_password_policy(password, min_length)
    if message:
        raise HTTPException(status_code=400, detail=message)


@router.get("")
def list_users(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=500),
    q: str = "",
    _: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    query = db.query(User)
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


@router.post("")
def create_user(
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
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    write_system_log(admin, "user.create", "user", {"username": user.username}, request)
    return user_dict(user)


@router.put("/{user_id}")
def update_user(
    user_id: int,
    payload: UserUpdate,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="用户不存在")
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


@router.delete("/{user_id}")
def delete_user(
    user_id: int,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="用户不存在")
    if user.id == admin.id:
        raise HTTPException(status_code=400, detail="不能删除当前登录账号")
    db.delete(user)
    db.commit()
    write_system_log(admin, "user.delete", "user", {"username": user.username}, request)
    return {"ok": True}
