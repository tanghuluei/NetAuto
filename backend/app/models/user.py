from sqlalchemy import Boolean, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base
from app.models.base import TimestampMixin

# 角色：admin 管理员（全部权限）/ approver 审批用户（仅工单审批）/ viewer 普通用户（仅工单申请）
# operator 已移除，历史 operator 账号在 ensure_admin 中迁移为 viewer
ROLES = ("admin", "approver", "viewer")


class User(Base, TimestampMixin):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    full_name: Mapped[str] = mapped_column(String(128), default="")
    email: Mapped[str] = mapped_column(String(128), default="")
    hashed_password: Mapped[str] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(String(32), default="viewer", index=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    # 管理员重置密码或使用初始密码创建时，强制用户登录后修改密码
    must_change_password: Mapped[bool] = mapped_column(Boolean, default=False)
    # 修改密码后递增，使旧 JWT 自动失效
    token_version: Mapped[int] = mapped_column(Integer, default=0)
    # 账号来源：local=本地账号，ldap=AD 域（LDAP）同步账号
    source: Mapped[str] = mapped_column(String(16), default="local", index=True)
    # AD 域同步用户的 LDAP DN，用于排查与后续扩展认证
    ldap_dn: Mapped[str] = mapped_column(String(512), default="")
