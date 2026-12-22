"""扩展模块数据模型：服务器管理、外部通知与报表中心。

说明：
- 服务器管理提供内置 RADIUS 服务（内置 RADIUS 配置、外部 RADIUS 对接与主备回退、NAS 客户端、授权策略、计费会话与认证 / 计费审计日志）与文件服务器功能；
- 外部通知包含邮件 / Webhook / 企业微信 / 钉钉 / 飞书渠道与发送记录；
- 报表中心保存配置 / 合规 / 审计 / 巡检报表的生成参数、汇总与明细内容。
敏感凭据（RADIUS 共享密钥、SMTP 密码、Webhook 签名密钥等）统一使用 Fernet 加密后保存在 *_enc 或配置 JSON 中。
"""
from datetime import datetime

from sqlalchemy import (
    JSON,
    BigInteger,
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


class RadiusBuiltinConfig(Base, TimestampMixin):
    """内置 RADIUS 全局配置（单行记录，id 固定为 1）。

    平台自身作为 RADIUS 服务端为交换机提供认证、授权与计费；
    未显式配置独立密钥的 NAS 使用这里的全局默认共享密钥。
    """

    __tablename__ = "radius_builtin_configs"

    id: Mapped[int] = mapped_column(primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    bind_host: Mapped[str] = mapped_column(String(64), default="0.0.0.0")
    auth_port: Mapped[int] = mapped_column(Integer, default=1812)
    acct_port: Mapped[int] = mapped_column(Integer, default=1813)
    # 全局默认共享密钥；按 NAS / 网段配置了独立密钥时优先使用独立密钥
    default_secret_enc: Mapped[str] = mapped_column(Text, default="")
    # 未匹配到 NAS 客户端时用于生成厂商属性的默认厂商
    default_vendor: Mapped[str] = mapped_column(String(16), default="generic")
    # 认证源开关与尝试顺序：本地用户（users 表 local 账号）/ AD 域（ldap.* 配置）
    allow_local: Mapped[bool] = mapped_column(Boolean, default=True)
    allow_ldap: Mapped[bool] = mapped_column(Boolean, default=False)
    # local_first=先本地后 AD / ldap_first=先 AD 后本地
    auth_order: Mapped[str] = mapped_column(String(16), default="local_first")
    updated_by: Mapped[str] = mapped_column(String(64), default="")


class RadiusRoutingConfig(Base, TimestampMixin):
    """RADIUS 主备路由配置（单行记录，id 固定为 1）。

    primary_source 选择当前主用内置 RADIUS 还是外部 RADIUS，另一侧自动作为备用；
    探测间隔 / 超时用于独立 RADIUS 服务进程主动探测外部 RADIUS 在线状态与转发等待。
    """

    __tablename__ = "radius_routing_configs"

    id: Mapped[int] = mapped_column(primary_key=True)
    # builtin=当前主用内置 RADIUS（外部自动备用）/ external=当前主用外部 RADIUS（内置自动备用）
    primary_source: Mapped[str] = mapped_column(String(16), default="builtin")
    # 外部 RADIUS 主动 UDP 心跳探测间隔（秒）
    probe_interval_seconds: Mapped[int] = mapped_column(Integer, default=30)
    # 单次 UDP 心跳探测等待响应超时（秒）
    probe_timeout_seconds: Mapped[int] = mapped_column(Integer, default=2)
    # 转发认证 / 计费请求等待外部 RADIUS 响应超时（秒）
    proxy_timeout_seconds: Mapped[int] = mapped_column(Integer, default=3)
    # 多台外部服务器转发共享的整体时间预算（秒），避免依次超时拖慢 NAS 响应
    proxy_total_timeout_seconds: Mapped[int] = mapped_column(Integer, default=6)
    # 转发外部 RADIUS 时绑定的本机出口源 IP，留空由系统路由自动选择
    proxy_source_ip: Mapped[str] = mapped_column(String(64), default="")
    updated_by: Mapped[str] = mapped_column(String(64), default="")


class RadiusExternalServer(Base, TimestampMixin):
    """可对接的外部 RADIUS 服务器：支持多台按优先级主备，心跳状态由主动 UDP 探测维护。

    独立 RADIUS 服务进程把父级 Access-Request / Accounting-Request 按配置转发到在线外部服务器，
    全部不可用时按当前主用方式回退到内置 RADIUS；共享密钥 Fernet 加密保存。
    """

    __tablename__ = "radius_external_servers"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    host: Mapped[str] = mapped_column(String(255), default="")
    auth_port: Mapped[int] = mapped_column(Integer, default=1812)
    acct_port: Mapped[int] = mapped_column(Integer, default=1813)
    shared_secret_enc: Mapped[str] = mapped_column(Text, default="")
    # 优先级数值越小越优先（主备顺序）
    priority: Mapped[int] = mapped_column(Integer, default=100)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    description: Mapped[str] = mapped_column(Text, default="")
    # 主动 UDP 心跳探测结果：online / latency_ms / heartbeat_at 为最近一次成功时间
    online: Mapped[bool] = mapped_column(Boolean, default=False)
    latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    last_probe_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    heartbeat_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_error: Mapped[str] = mapped_column(Text, default="")
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0)
    # 最近一次成功探测实际使用的探测方式：status-server / access-request
    probe_method: Mapped[str] = mapped_column(String(16), default="")


class RadiusNasClient(Base, TimestampMixin):
    """允许接入的交换机 / NAS 客户端：支持单台 IP 或网段，独立共享密钥按 Fernet 加密保存。"""

    __tablename__ = "radius_nas_clients"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    # 单台 IP 或 CIDR 网段，例如 10.0.0.1 / 10.0.0.0/24
    ip_cidr: Mapped[str] = mapped_column(String(128), default="", index=True)
    # 交换机厂商：cisco / huawei / h3c / ruijie / generic
    vendor: Mapped[str] = mapped_column(String(16), default="generic")
    # 该 NAS / 网段独立共享密钥
    shared_secret_enc: Mapped[str] = mapped_column(Text, default="")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    description: Mapped[str] = mapped_column(Text, default="")


class RadiusPolicy(Base, TimestampMixin):
    """RADIUS 授权策略：认证通过后按用户 / AD 组 / 角色匹配，下发权限等级、VLAN 与厂商属性或拒绝。"""

    __tablename__ = "radius_policies"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    # 优先级数值越小越先匹配
    priority: Mapped[int] = mapped_column(Integer, default=100)
    # all=全部用户 / user=按用户名 / group=按 AD 组名或 DN / role=按平台角色
    match_type: Mapped[str] = mapped_column(String(16), default="all")
    match_value: Mapped[str] = mapped_column(String(255), default="")
    # allow=放行并下发授权属性 / deny=拒绝
    action: Mapped[str] = mapped_column(String(16), default="allow")
    # 交换机命令权限等级（不同厂商映射为对应 VSA，例如 Cisco shell:priv-lvl）
    privilege: Mapped[int] = mapped_column(Integer, default=1)
    # 动态 VLAN ID，0 表示不下发
    vlan_id: Mapped[int] = mapped_column(Integer, default=0)
    # 标准属性 Filter-Id (11)，留空不下发
    filter_id: Mapped[str] = mapped_column(String(255), default="")
    # Session-Timeout (27) / Idle-Timeout (28)，单位秒，0 表示不下发
    session_timeout: Mapped[int] = mapped_column(Integer, default=0)
    idle_timeout: Mapped[int] = mapped_column(Integer, default=0)
    # 自定义厂商属性数组：[{vendor, attr, type, value}]，vendor=0 表示标准属性，用于未知厂商兜底
    custom_attrs: Mapped[list] = mapped_column(JSON, default=list)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    remark: Mapped[str] = mapped_column(Text, default="")


class RadiusSession(Base, TimestampMixin):
    """计费会话表：由 RADIUS 计费 start / interim / stop 维护，用于会话审计。"""

    __tablename__ = "radius_sessions"
    __table_args__ = (
        Index("ix_radius_sessions_session_user", "session_id", "username"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    nas_client_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    nas_name: Mapped[str] = mapped_column(String(128), default="")
    session_id: Mapped[str] = mapped_column(String(128), default="", index=True)
    username: Mapped[str] = mapped_column(String(128), default="", index=True)
    nas_ip: Mapped[str] = mapped_column(String(64), default="")
    nas_identifier: Mapped[str] = mapped_column(String(128), default="")
    calling_station_id: Mapped[str] = mapped_column(String(128), default="")
    called_station_id: Mapped[str] = mapped_column(String(128), default="")
    framed_ip: Mapped[str] = mapped_column(String(64), default="")
    # active=在线 / stopped=已停止
    status: Mapped[str] = mapped_column(String(16), default="active", index=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_update_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    stopped_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    acct_session_time: Mapped[int] = mapped_column(Integer, default=0)
    input_octets: Mapped[int] = mapped_column(BigInteger, default=0)
    output_octets: Mapped[int] = mapped_column(BigInteger, default=0)
    terminate_cause: Mapped[str] = mapped_column(String(128), default="")
    detail: Mapped[dict] = mapped_column(JSON, default=dict)


class RadiusRuntimeState(Base):
    """RADIUS 服务进程运行状态心跳（单行记录），供管理页面判断服务是否在线。"""

    __tablename__ = "radius_runtime_states"

    id: Mapped[int] = mapped_column(primary_key=True)
    instance_id: Mapped[str] = mapped_column(String(64), default="")
    hostname: Mapped[str] = mapped_column(String(128), default="")
    pid: Mapped[int] = mapped_column(Integer, default=0)
    # 当前实际监听的地址与端口（热重载后同步更新）
    bind_host: Mapped[str] = mapped_column(String(64), default="")
    auth_port: Mapped[int] = mapped_column(Integer, default=1812)
    acct_port: Mapped[int] = mapped_column(Integer, default=1813)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # 已生效监听配置摘要与最近一次热重载结果
    listen_config_hash: Mapped[str] = mapped_column(String(64), default="")
    config_reloaded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_reload_error: Mapped[str] = mapped_column(Text, default="")
    auth_requests: Mapped[int] = mapped_column(Integer, default=0)
    auth_accepts: Mapped[int] = mapped_column(Integer, default=0)
    auth_rejects: Mapped[int] = mapped_column(Integer, default=0)
    # 认证挑战 / 异常、计费成功 / 异常、重传去重命中与限流 / 过载丢弃计数
    auth_challenges: Mapped[int] = mapped_column(Integer, default=0)
    auth_errors: Mapped[int] = mapped_column(Integer, default=0)
    acct_requests: Mapped[int] = mapped_column(Integer, default=0)
    acct_accepts: Mapped[int] = mapped_column(Integer, default=0)
    acct_errors: Mapped[int] = mapped_column(Integer, default=0)
    dedup_hits: Mapped[int] = mapped_column(Integer, default=0)
    dropped_rate_limit: Mapped[int] = mapped_column(Integer, default=0)
    dropped_overload: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class FileServerRuntimeState(Base):
    """独立文件服务器进程运行状态心跳（单行记录），供管理页面判断进程与服务状态。"""

    __tablename__ = "file_server_runtime_states"

    id: Mapped[int] = mapped_column(primary_key=True)
    instance_id: Mapped[str] = mapped_column(String(64), default="")
    hostname: Mapped[str] = mapped_column(String(128), default="")
    pid: Mapped[int] = mapped_column(Integer, default=0)
    root_dir: Mapped[str] = mapped_column(String(1024), default="")
    ftp_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    ftp_running: Mapped[bool] = mapped_column(Boolean, default=False)
    ftp_port: Mapped[int] = mapped_column(Integer, default=21)
    ftp_username: Mapped[str] = mapped_column(String(128), default="")
    ftp_passive_ports: Mapped[str] = mapped_column(String(128), default="")
    ftp_error: Mapped[str] = mapped_column(Text, default="")
    tftp_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    tftp_running: Mapped[bool] = mapped_column(Boolean, default=False)
    tftp_port: Mapped[int] = mapped_column(Integer, default=69)
    tftp_error: Mapped[str] = mapped_column(Text, default="")
    # 最近一次应用的配置摘要，保存配置接口据此等待独立进程完成热加载
    config_hash: Mapped[str] = mapped_column(String(64), default="")
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class RadiusAuditLog(Base, TimestampMixin):
    """RADIUS 审计日志：记录 RADIUS 认证 / 授权、计费请求、审计测试与平台登录审计。"""

    __tablename__ = "radius_audit_logs"
    __table_args__ = (
        Index("ix_radius_audit_event_created", "event_type", "created_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    nas_client_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    # 匹配到的 NAS 客户端名称；未匹配到独立客户端时记录来源地址
    nas_name: Mapped[str] = mapped_column(String(128), default="")
    username: Mapped[str] = mapped_column(String(128), default="", index=True)
    # auth=RADIUS 认证 / accounting=计费 / platform=平台登录审计
    event_type: Mapped[str] = mapped_column(String(24), default="auth", index=True)
    # accept / reject / error / success / failed / pending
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
    # 后台认证测试执行期间定期刷新，用于判断 pending 记录是否仍在运行
    heartbeat_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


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
    # 最近一次任务心跳时间（后台执行期间定期刷新，用于僵尸任务回收）
    heartbeat_at: Mapped[datetime | None] = mapped_column(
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
    # 最近一次任务心跳时间（后台执行期间定期刷新，用于僵尸任务回收）
    heartbeat_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

