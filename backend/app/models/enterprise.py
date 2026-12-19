"""扩展模块数据模型：3A 认证、外部通知与报表中心。

说明：
- 3A 认证包含 RADIUS 服务器、认证分权策略与认证 / 计费审计日志；
- 外部通知包含邮件 / Webhook / 企业微信 / 钉钉 / 飞书渠道与发送记录；
- 报表中心保存配置 / 合规 / 审计 / 巡检报表的生成参数、汇总与明细内容。
敏感凭据（RADIUS 共享密钥、SMTP 密码、Webhook 签名密钥等）统一使用 Fernet 加密后保存在 *_enc 或配置 JSON 中。
"""
from datetime import datetime

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base
from app.models.base import TimestampMixin


class RadiusServer(Base, TimestampMixin):
    """RADIUS 服务器配置，用于发起认证 / 计费测试与审计。"""

    __tablename__ = "radius_servers"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    host: Mapped[str] = mapped_column(String(255), default="")
    auth_port: Mapped[int] = mapped_column(Integer, default=1812)
    acct_port: Mapped[int] = mapped_column(Integer, default=1813)
    shared_secret_enc: Mapped[str] = mapped_column(Text, default="")
    timeout: Mapped[int] = mapped_column(Integer, default=3)
    retries: Mapped[int] = mapped_column(Integer, default=2)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    description: Mapped[str] = mapped_column(Text, default="")


class RadiusPolicy(Base, TimestampMixin):
    """认证分权策略：按用户 / 组匹配后授权平台角色或拒绝登录。"""

    __tablename__ = "radius_policies"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    # 优先级数值越小越先匹配
    priority: Mapped[int] = mapped_column(Integer, default=100)
    # all=全部用户 / user=按用户名 / group=按 AD 组名或 DN
    match_type: Mapped[str] = mapped_column(String(16), default="all")
    match_value: Mapped[str] = mapped_column(String(255), default="")
    # allow=放行并按 role 授权 / deny=拒绝
    action: Mapped[str] = mapped_column(String(16), default="allow")
    # 授权后的平台角色，与平台 RBAC 保持一致
    role: Mapped[str] = mapped_column(String(32), default="viewer")
    # 授权范围说明（设备范围 / 命令权限等，仅记录与展示）
    scope: Mapped[str] = mapped_column(String(255), default="")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    remark: Mapped[str] = mapped_column(Text, default="")


class RadiusAuditLog(Base, TimestampMixin):
    """AAA 审计日志：记录 RADIUS 认证测试、计费事件与平台登录审计。"""

    __tablename__ = "radius_audit_logs"
    __table_args__ = (
        Index("ix_radius_audit_event_created", "event_type", "created_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    server_id: Mapped[int | None] = mapped_column(
        ForeignKey("radius_servers.id", ondelete="SET NULL"), nullable=True, index=True
    )
    server_name: Mapped[str] = mapped_column(String(128), default="")
    username: Mapped[str] = mapped_column(String(128), default="", index=True)
    # auth=RADIUS 认证 / accounting=计费 / platform=平台登录审计
    event_type: Mapped[str] = mapped_column(String(24), default="auth", index=True)
    # accept / reject / error / success / failed
    status: Mapped[str] = mapped_column(String(16), default="failed", index=True)
    reply_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    reply_message: Mapped[str] = mapped_column(Text, default="")
    nas_ip: Mapped[str] = mapped_column(String(64), default="")
    nas_identifier: Mapped[str] = mapped_column(String(128), default="")
    calling_station_id: Mapped[str] = mapped_column(String(128), default="")
    called_station_id: Mapped[str] = mapped_column(String(128), default="")
    session_id: Mapped[str] = mapped_column(String(128), default="")
    # 请求属性、授权结果与额外诊断信息
    detail: Mapped[dict] = mapped_column(JSON, default=dict)
    created_by: Mapped[str] = mapped_column(String(64), default="")


class NotificationChannel(Base, TimestampMixin):
    """外部通知渠道配置（邮件 / Webhook / 企微 / 钉钉 / 飞书）。"""

    __tablename__ = "notification_channels"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    # email | webhook | wecom | dingtalk | feishu
    channel_type: Mapped[str] = mapped_column(String(24), default="webhook", index=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    # 渠道参数；敏感字段（密码 / 密钥 / token）保存为 Fernet 密文，接口返回掩码标记
    config: Mapped[dict] = mapped_column(JSON, default=dict)
    description: Mapped[str] = mapped_column(Text, default="")


class NotificationLog(Base, TimestampMixin):
    """外部通知发送记录，保存发送状态、响应与失败原因。"""

    __tablename__ = "notification_logs"
    __table_args__ = (
        Index("ix_notification_logs_channel_created", "channel_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    channel_id: Mapped[int | None] = mapped_column(
        ForeignKey("notification_channels.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    channel_name: Mapped[str] = mapped_column(String(128), default="")
    channel_type: Mapped[str] = mapped_column(String(24), default="")
    title: Mapped[str] = mapped_column(String(255), default="")
    content: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    error: Mapped[str] = mapped_column(Text, default="")
    response: Mapped[str] = mapped_column(Text, default="")
    created_by: Mapped[str] = mapped_column(String(64), default="")
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class ReportRecord(Base, TimestampMixin):
    """报表中心记录：配置 / 合规 / 审计 / 巡检四类报表。"""

    __tablename__ = "report_records"
    __table_args__ = (
        Index("ix_report_records_type_created", "report_type", "created_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(255), default="")
    # config | compliance | audit | inspection
    report_type: Mapped[str] = mapped_column(String(24), default="config", index=True)
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    params: Mapped[dict] = mapped_column(JSON, default=dict)
    summary: Mapped[dict] = mapped_column(JSON, default=dict)
    content: Mapped[dict] = mapped_column(JSON, default=dict)
    error: Mapped[str] = mapped_column(Text, default="")
    created_by: Mapped[str] = mapped_column(String(64), default="")
    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
