from typing import Any

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import OAuth2PasswordBearer
import jwt
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.db import get_db
from app.core.security import decode_token
from app.models import User

settings = get_settings()

oauth2_scheme = OAuth2PasswordBearer(tokenUrl=f"{settings.api_prefix}/auth/login")

_CREDENTIALS_EXC = HTTPException(
    status_code=status.HTTP_401_UNAUTHORIZED,
    detail="登录状态无效或已过期",
    headers={"WWW-Authenticate": "Bearer"},
)

_PASSWORD_CHANGE_REQUIRED_EXC = HTTPException(
    status_code=status.HTTP_403_FORBIDDEN,
    detail="当前账号需先修改密码后再继续操作",
)

# 待改密状态下后端仅放行的认证接口（logout / refresh 不依赖本依赖，本身可调用）
_PASSWORD_CHANGE_ALLOWED_SUFFIXES = ("/auth/me", "/auth/change-password")


def requires_password_change(user: User) -> bool:
    """本地账号处于待改密状态时返回 True；AD 域同步用户由域控管理，不参与强制改密。"""
    source = getattr(user, "source", "local") or "local"
    return bool(getattr(user, "must_change_password", False)) and source != "ldap"


def is_password_change_allowed_path(path: str) -> bool:
    """判断当前请求路径是否属于待改密状态下允许访问的白名单接口。

    兼容两种传入形式：路由模板路径（如 /auth/me，可能不含 api_prefix）
    与完整请求路径（如 /api/auth/me），仅做精确匹配防止后缀误放行。
    """
    prefix = (get_settings().api_prefix or "/api").rstrip("/")
    normalized = path.rstrip("/") or "/"
    allowed = {
        candidate
        for suffix in _PASSWORD_CHANGE_ALLOWED_SUFFIXES
        for candidate in (f"{prefix}{suffix}", suffix)
    }
    return normalized in allowed


def get_current_user(
    request: Request,
    token: str = Depends(oauth2_scheme),
    db: Session = Depends(get_db),
) -> User:
    try:
        payload = decode_token(token)
    except jwt.PyJWTError:
        raise _CREDENTIALS_EXC
    # 历史 Access Token 未携带 type 字段，按兼容处理；仅拒绝明确非 access 的令牌
    if payload.get("type", "access") != "access":
        raise _CREDENTIALS_EXC
    username = payload.get("sub")
    if not username:
        raise _CREDENTIALS_EXC
    user = db.query(User).filter(User.username == username).first()
    if not user or not user.is_active:
        raise _CREDENTIALS_EXC
    try:
        token_version = int(payload.get("ver", 0))
    except (TypeError, ValueError):
        raise _CREDENTIALS_EXC
    if token_version != int(user.token_version or 0):
        # 修改密码或管理员重置密码后，旧 Token 立即失效
        raise _CREDENTIALS_EXC
    if requires_password_change(user):
        # 后端强制首次改密：仅允许查看本人信息和修改密码，其余业务接口一律拒绝
        route = request.scope.get("route")
        route_path = getattr(route, "path", None) or request.url.path
        if not is_password_change_allowed_path(route_path):
            raise _PASSWORD_CHANGE_REQUIRED_EXC
    return user


def require_roles(*roles: str):
    def checker(user: User = Depends(get_current_user)) -> User:
        if user.role not in roles:
            raise HTTPException(status_code=403, detail="当前角色无此操作权限")
        return user

    return checker


require_admin = require_roles("admin")
# 三种角色下仅管理员拥有网络自动化与系统管理权限；
# 审批用户只能访问工单审批，普通用户（viewer）只能访问工单申请。
require_approver = require_roles("admin", "approver")
require_applicant = require_roles("admin", "viewer")


def get_or_404(db: Session, model: Any, obj_id: int, detail: str = "记录不存在") -> Any:
    """按主键取记录，不存在时返回 404；执行记录不再按账号隔离。"""
    obj = db.get(model, obj_id)
    if obj is None:
        raise HTTPException(status_code=404, detail=detail)
    return obj
