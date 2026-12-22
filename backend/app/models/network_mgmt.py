"""业务工单模型：网络设备、DHCP 服务器、命令模板、三类申请工单。

说明：
- 网络设备与 NetAuto 自动化设备（devices）是两套资产，互不影响。
- 设备/DHCP 登录密码统一使用 Fernet 加密存储，字段名以 _enc 结尾。
- 申请人/审批人使用 users.id 外键，并保存姓名快照，避免用户删除后工单无法展示。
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
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.db import Base
from app.models.base import TimestampMixin


class NetworkDevice(Base, TimestampMixin):
    """网络设备清单（业务设备，不是 NetAuto 自动化设备）。"""

    __tablename__ = "network_devices"
    __table_args__ = (
        Index("ix_network_devices_type_ip", "device_type", "management_ip"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    management_ip: Mapped[str] = mapped_column(String(64), index=True)
    # 远程执行协议：ssh / telnet；端口字段沿用 ssh_port 以兼容旧库与导入模板
    protocol: Mapped[str] = mapped_column(String(16), default="ssh")
    ssh_port: Mapped[int] = mapped_column(Integer, default=22)
    login_user: Mapped[str] = mapped_column(String(128), default="")
    login_password_enc: Mapped[str] = mapped_column(Text, default="")
    # 特权密码（enable/特权模式），与登录密码一样加密存储
    enable_password_enc: Mapped[str] = mapped_column(Text, default="")
    # 业务类型：OA / MES / ERP 等，用于申请单匹配
    device_type: Mapped[str] = mapped_column(String(64), index=True, default="")
    brand_model: Mapped[str] = mapped_column(String(128), default="")
    # 楼栋/位置标签，可多选
    location_tags: Mapped[list] = mapped_column(JSON, default=list)
    description: Mapped[str] = mapped_column(Text, default="")


class DhcpServer(Base, TimestampMixin):
    """DHCP 服务器清单（IP-MAC 绑定下发目标）。"""

    __tablename__ = "dhcp_servers"
    __table_args__ = (Index("ix_dhcp_servers_campus_type", "campus", "biz_type"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    # 设备型号，与命令模板 model 匹配
    model: Mapped[str] = mapped_column(String(128), default="")
    ip_address: Mapped[str] = mapped_column(String(64), index=True)
    login_user: Mapped[str] = mapped_column(String(128), default="")
    login_password_enc: Mapped[str] = mapped_column(Text, default="")
    biz_type: Mapped[str] = mapped_column(String(64), default="")
    campus: Mapped[str] = mapped_column(String(128), index=True, default="")
    subnets: Mapped[list] = mapped_column(JSON, default=list)
    description: Mapped[str] = mapped_column(String(255), default="")


class CommandTemplate(Base, TimestampMixin):
    """命令模板。

    device_type 表示命令类型：deploy=下发 / undo=撤销；
    business_type 表示申请类型：mac_whitelist / ip_binding / international。
    沿用原 network-mgmt-platform 字段语义，避免移植时产生歧义。
    """

    __tablename__ = "command_templates"
    __table_args__ = (
        Index("ix_command_templates_match", "business_type", "device_type", "model"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    device_type: Mapped[str] = mapped_column(String(20), nullable=False)
    business_type: Mapped[str] = mapped_column(String(32), nullable=False)
    template_content: Mapped[str] = mapped_column(Text, default="")
    model: Mapped[str] = mapped_column(String(128), default="")
    mac_format: Mapped[str] = mapped_column(String(32), default="")
    description: Mapped[str] = mapped_column(Text, default="")
    is_builtin: Mapped[bool] = mapped_column(Boolean, default=False)


class MacWhitelist(Base, TimestampMixin):
    """MAC 白名单申请工单。"""

    __tablename__ = "mac_whitelist"
    __table_args__ = (
        Index("ix_mac_whitelist_status_created", "status", "created_at"),
        Index("ix_mac_whitelist_applicant", "applicant_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    mac_address: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    user_name: Mapped[str] = mapped_column(String(128), nullable=False)
    biz_type: Mapped[str] = mapped_column(String(64), default="")
    locations: Mapped[list] = mapped_column(JSON, default=list)
    wifi_name: Mapped[str] = mapped_column(String(128), default="")
    reason: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)
    applicant_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    applicant_name: Mapped[str] = mapped_column(String(128), default="")
    approver_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    approver_name: Mapped[str] = mapped_column(String(128), default="")
    approval_comment: Mapped[str] = mapped_column(Text, default="")
    approved_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    deploy_log: Mapped[list] = mapped_column(JSON, default=list)

    applicant = relationship("User", foreign_keys=[applicant_id])
    approver = relationship("User", foreign_keys=[approver_id])


class IpBinding(Base, TimestampMixin):
    """IP-MAC 绑定申请工单（DHCP 保留）。"""

    __tablename__ = "ip_binding"
    __table_args__ = (
        Index("ix_ip_binding_status_created", "status", "created_at"),
        Index("ix_ip_binding_applicant", "applicant_id"),
        Index("ix_ip_binding_campus_type", "campus", "biz_type"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    ip_address: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    mac_address: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    user_name: Mapped[str] = mapped_column(String(128), nullable=False)
    biz_type: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    campus: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    scope_id: Mapped[str] = mapped_column(String(64), default="")
    dhcp_server_id: Mapped[int | None] = mapped_column(
        ForeignKey("dhcp_servers.id", ondelete="SET NULL"), nullable=True
    )
    reason: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)
    applicant_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    applicant_name: Mapped[str] = mapped_column(String(128), default="")
    approver_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    approver_name: Mapped[str] = mapped_column(String(128), default="")
    approval_comment: Mapped[str] = mapped_column(Text, default="")
    approved_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    deploy_log: Mapped[list] = mapped_column(JSON, default=list)

    applicant = relationship("User", foreign_keys=[applicant_id])
    approver = relationship("User", foreign_keys=[approver_id])
    dhcp_server = relationship("DhcpServer", foreign_keys=[dhcp_server_id])


class InternationalRequest(Base, TimestampMixin):
    """国际网权限申请工单。"""

    __tablename__ = "international_requests"
    __table_args__ = (
        Index("ix_intl_requests_status_created", "status", "created_at"),
        Index("ix_intl_requests_applicant", "applicant_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    mac_address: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    biz_type: Mapped[str] = mapped_column(String(64), default="", index=True)
    locations: Mapped[list] = mapped_column(JSON, default=list)
    wifi_name: Mapped[str] = mapped_column(String(128), default="")
    reason: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)
    applicant_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    applicant_name: Mapped[str] = mapped_column(String(128), default="")
    approver_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    approver_name: Mapped[str] = mapped_column(String(128), default="")
    approval_comment: Mapped[str] = mapped_column(Text, default="")
    approved_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    deploy_log: Mapped[list] = mapped_column(JSON, default=list)

    applicant = relationship("User", foreign_keys=[applicant_id])
    approver = relationship("User", foreign_keys=[approver_id])
