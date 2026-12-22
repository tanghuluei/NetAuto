from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy import func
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
from app.services.bootstrap import DEFAULT_INITIAL_ADMIN_PASSWORD
from app.services.ldap_service import LdapSyncError, authenticate_ldap_user
from app.services.settings_service import get_runtime_settings

router = APIRouter(prefix="/auth", tags=["认证"])


def _find_login_user(db: Session, raw_username: str) -> User | None:
    """按用户名查找账号：兼容 AD 域常见的 DOMAIN\\user、user@domain 写法，并忽略大小写。"""
    name = raw_username.strip()
    if not name:
        return None
    candidates = [name]
    if "\\" in name:
        # 去掉 NetBIOS 域名前缀
        candidates.insert(0, name.split("\\", 1)[1].strip())
    if "@" in name:
        candidates.append(name.split("@", 1)[0].strip())
    for candidate in dict.fromkeys(item for item in candidates if item):
        user = db.query(User).filter(User.username == candidate).first()
        if user is not None:
            return user
    for candidate in dict.fromkeys(item for item in candidates if item):
        user = db.query(User).filter(func.lower(User.username) == candidate.lower()).first()
        if user is not None:
            return user
    return None


def _audit_login(db: Session, username: str, success: bool, message: str = "") -> None:
    """平台登录结果同步写入 RADIUS 审计日志，写入失败不影响登录主流程。"""
    try:
        from app.services.radius_service import record_platform_login_audit

        record_platform_login_audit(db, username, success, message)
    except Exception:
        db.rollback()


def _write_web_login_log(
    request: Request,
    username: str,
    success: bool,
    message: str,
) -> None:
    """把 Web 平台登录成功 / 失败结果写入系统日志（含账号、结果、原因与来源 IP）。"""
    write_system_log(
        None,
        "login",
        "user",
        {
            "username": username.strip(),
            "success": bool(success),
            "message": message,
        },
        request,
        username=username,
    )


@router.post("/login")
def login(
    request: Request,
    form: OAuth2PasswordRequestForm = Depends(),
    db: Session = Depends(get_db),
):
    user = _find_login_user(db, form.username)
    if user is None:
        _audit_login(db, form.username, False, "用户名或密码错误")
        _write_web_login_log(request, form.username, False, "用户名或密码错误")
        raise HTTPException(status_code=401, detail="用户名或密码错误")
    if (getattr(user, "source", "local") or "local") == "ldap":
        # AD 域同步用户由域控校验密码，本地随机密码不参与登录
        try:
            ok, reason = authenticate_ldap_user(db, user.username, form.password)
        except LdapSyncError as exc:
            _audit_login(db, user.username, False, str(exc))
            _write_web_login_log(request, user.username, False, str(exc))
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        if not ok:
            message = reason or "AD 域账号或密码错误"
            _audit_login(db, user.username, False, message)
            _write_web_login_log(request, user.username, False, message)
            raise HTTPException(status_code=401, detail=message)
    elif not verify_password(form.password, user.hashed_password):
        _audit_login(db, form.username, False, "用户名或密码错误")
        _write_web_login_log(request, form.username, False, "用户名或密码错误")
        raise HTTPException(status_code=401, detail="用户名或密码错误")
    else:
        # 无论运行环境，只要仍使用默认密码 admin 登录就标记待改密（兼容历史遗留账号）
        if form.password == DEFAULT_INITIAL_ADMIN_PASSWORD and not user.must_change_password:
            user.must_change_password = True
            db.commit()
            db.refresh(user)
    if not user.is_active:
        _audit_login(db, user.username, False, "账号已被禁用")
        _write_web_login_log(request, user.username, False, "账号已被禁用")
        raise HTTPException(status_code=403, detail="账号已被禁用")
    _audit_login(db, user.username, True, "登录成功")
    _write_web_login_log(request, user.username, True, "登录成功")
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
    if (getattr(user, "source", "local") or "local") == "ldap":
        # AD 域同步用户的姓名 / 邮箱以 AD 同步结果为准，只允许查看不允许在平台修改
        raise HTTPException(
            status_code=400,
            detail="AD 域同步用户资料由 AD 域同步，不允许在平台修改",
        )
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
