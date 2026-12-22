from datetime import datetime

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, Integer, String, Text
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


class RefreshToken(Base, TimestampMixin):
    """登录会话的可轮换 Refresh Token。

    原始令牌只保存在浏览器 HttpOnly Cookie 中，数据库仅保存哈希；
    每次刷新都会作废旧记录并生成同 family_id 的新记录，旧令牌被重放时撤销整组会话。
    """

    __tablename__ = "refresh_tokens"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    # SHA-256(raw_token)，唯一索引用于按 Cookie 快速定位会话
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    # 同一登录会话族：首次登录生成，后续轮换沿用；检测到重放时按族整体撤销
    family_id: Mapped[str] = mapped_column(String(32), index=True)
    # 签发时账号的 token_version，改密后与用户表不一致即失效
    token_version: Mapped[int] = mapped_column(Integer, default=0)
    # 滑动过期时间：每次刷新按当前时间重新计算
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    # 已撤销 / 已轮换时间；非空记录再次出现视为重放
    revoked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )
    # 轮换后指向新记录，便于审计排查
    replaced_by_id: Mapped[int | None] = mapped_column(Integer, nullable=True)


class LdapSyncRun(Base, TimestampMixin):
    """AD 域手动同步后台运行记录。

    手动「立即同步」提交后先写入 pending 记录再派发后台任务执行，页面据此轮询状态；
    执行期间刷新 heartbeat_at 供僵尸任务回收，终态记录由历史任务清理按保留天数清理。
    """

    __tablename__ = "ldap_sync_runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    # pending / queued=等待后台执行，running=执行中，success / failed=终态
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    # 触发方式：manual=页面/接口手动触发
    trigger: Mapped[str] = mapped_column(String(16), default="manual")
    # 同步统计结果（新增 / 更新 / 删除 / 停用 / 冲突 / 跳过等）
    stats: Mapped[dict] = mapped_column(JSON, default=dict)
    # 失败原因
    error: Mapped[str] = mapped_column(Text, default="")
    created_by: Mapped[str] = mapped_column(String(64), default="")
    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # 最近一次后台任务心跳时间（执行期间定期刷新，用于僵尸任务回收）
    heartbeat_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
