from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy.orm import Session

from app.api.serializers import user_dict
from app.core.system_log import write_system_log
from app.core.db import get_db
from app.core.deps import get_current_user
from app.core.security import (
    create_access_token,
    hash_password,
    validate_password_policy,
    verify_password,
)
from app.models import User
from app.schemas import ChangePasswordIn, ProfileUpdate
from app.services.ldap_service import verify_ldap_user
from app.services.settings_service import get_runtime_settings

router = APIRouter(prefix="/auth", tags=["认证"])


@router.post("/login")
def login(
    form: OAuth2PasswordRequestForm = Depends(),
    db: Session = Depends(get_db),
):
    user = db.query(User).filter(User.username == form.username.strip()).first()
    if user is None:
        raise HTTPException(status_code=401, detail="用户名或密码错误")
    if (getattr(user, "source", "local") or "local") == "ldap":
        # AD 域同步用户由域控校验密码，本地随机密码不参与登录
        if not verify_ldap_user(db, user.username, form.password):
            raise HTTPException(status_code=401, detail="用户名或密码错误")
    elif not verify_password(form.password, user.hashed_password):
        raise HTTPException(status_code=401, detail="用户名或密码错误")
    if not user.is_active:
        raise HTTPException(status_code=403, detail="账号已被禁用")
    token = create_access_token(user.username, user.role, user.token_version or 0)
    return {"access_token": token, "token_type": "bearer", "user": user_dict(user)}


@router.get("/me")
def me(user: User = Depends(get_current_user)):
    return user_dict(user)


@router.put("/profile")
def update_profile(
    payload: ProfileUpdate,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    data = payload.model_dump(exclude_unset=True)
    for key, value in data.items():
        if value is not None:
            setattr(user, key, value.strip())
    db.commit()
    db.refresh(user)
    write_system_log(user, "auth.update_profile", "user", data, request)
    return user_dict(user)


@router.post("/change-password")
def change_password(
    payload: ChangePasswordIn,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if (getattr(user, "source", "local") or "local") == "ldap":
        raise HTTPException(status_code=400, detail="AD 域同步用户请在 AD 域中修改密码")
    if not verify_password(payload.old_password, user.hashed_password):
        raise HTTPException(status_code=400, detail="原密码不正确")
    if payload.old_password == payload.new_password:
        raise HTTPException(status_code=400, detail="新密码不能与原密码相同")
    min_length = int(
        getattr(get_runtime_settings(db), "password_min_length", 6) or 6
    )
    policy_error = validate_password_policy(payload.new_password, min_length)
    if policy_error:
        raise HTTPException(status_code=400, detail=policy_error)
    user.hashed_password = hash_password(payload.new_password)
    user.must_change_password = False
    # 递增版本号，让其他设备上的旧 Token 立即失效
    user.token_version = (user.token_version or 0) + 1
    db.commit()
    db.refresh(user)
    write_system_log(user, "auth.change_password", "user", request=request)
    token = create_access_token(user.username, user.role, user.token_version)
    return {
        "ok": True,
        "access_token": token,
        "token_type": "bearer",
        "user": user_dict(user),
    }
