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
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.db import Base
from app.models.base import TimestampMixin


class ConfigTemplate(Base, TimestampMixin):
    __tablename__ = "config_templates"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128), unique=True, index=True)

    versions: Mapped[list["TemplateVersion"]] = relationship(
        back_populates="template",
        cascade="all, delete-orphan",
        order_by="desc(TemplateVersion.version)",
    )


class TemplateVersion(Base, TimestampMixin):
    __tablename__ = "template_versions"
    __table_args__ = (UniqueConstraint("template_id", "version", name="uq_template_version"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    template_id: Mapped[int] = mapped_column(
        ForeignKey("config_templates.id", ondelete="CASCADE"), index=True
    )
    version: Mapped[int] = mapped_column(Integer)
    body: Mapped[str] = mapped_column(Text, default="")
    variables_schema: Mapped[dict] = mapped_column(JSON, default=dict)
    changelog: Mapped[str] = mapped_column(String(255), default="")
    created_by: Mapped[str] = mapped_column(String(64), default="")

    template: Mapped[ConfigTemplate] = relationship(back_populates="versions")


class BatchDeployTask(Base, TimestampMixin):
    """批量下发：创建即执行，不再保留「等待开始」中间态。"""

    __tablename__ = "batch_deploy_tasks"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128))
    mode: Mapped[str] = mapped_column(String(16), default="template")  # template | raw
    template_version_id: Mapped[int | None] = mapped_column(
        ForeignKey("template_versions.id", ondelete="SET NULL"), nullable=True
    )
    variables: Mapped[dict] = mapped_column(JSON, default=dict)
    raw_config: Mapped[str] = mapped_column(Text, default="")

    max_concurrency: Mapped[int] = mapped_column(Integer, default=20)
    stop_on_error: Mapped[bool] = mapped_column(Boolean, default=True)
    # 下发前是否自动备份当前配置，创建 / 编辑时在弹窗中按任务选择
    backup_before_deploy: Mapped[bool] = mapped_column(Boolean, default=True)

    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    total: Mapped[int] = mapped_column(Integer, default=0)
    succeeded: Mapped[int] = mapped_column(Integer, default=0)
    failed: Mapped[int] = mapped_column(Integer, default=0)
    skipped: Mapped[int] = mapped_column(Integer, default=0)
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
    message: Mapped[str] = mapped_column(Text, default="")

    targets: Mapped[list["BatchDeployTarget"]] = relationship(
        back_populates="task", cascade="all, delete-orphan"
    )


class BatchDeployTarget(Base, TimestampMixin):
    __tablename__ = "batch_deploy_targets"

    id: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[int] = mapped_column(
        ForeignKey("batch_deploy_tasks.id", ondelete="CASCADE"), index=True
    )
    device_id: Mapped[int | None] = mapped_column(
        ForeignKey("devices.id", ondelete="SET NULL"), nullable=True
    )
    device_name: Mapped[str] = mapped_column(String(128), default="")
    device_ip: Mapped[str] = mapped_column(String(128), default="")
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    message: Mapped[str] = mapped_column(Text, default="")
    log: Mapped[str] = mapped_column(Text, default="")
    log_path: Mapped[str] = mapped_column(String(512), default="")
    backup_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    heartbeat_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    task: Mapped[BatchDeployTask] = relationship(back_populates="targets")


class Backup(Base, TimestampMixin):
    __tablename__ = "backups"
    __table_args__ = (Index("ix_backups_device_created", "device_id", "created_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    device_id: Mapped[int | None] = mapped_column(
        ForeignKey("devices.id", ondelete="CASCADE"), nullable=True, index=True
    )
    device_name: Mapped[str] = mapped_column(String(128), default="")
    source: Mapped[str] = mapped_column(String(32), default="manual")
    content: Mapped[str] = mapped_column(Text, default="")
    sha256: Mapped[str] = mapped_column(String(64), default="")
    size: Mapped[int] = mapped_column(Integer, default=0)
    is_changed: Mapped[bool] = mapped_column(Boolean, default=False)
    created_by: Mapped[str] = mapped_column(String(64), default="")


class Collector(Base, TimestampMixin):
    """采集模板：一个模板下按厂商维护多套「命令 + TextFSM」。"""

    __tablename__ = "collectors"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)

    variants: Mapped[list["CollectorVariant"]] = relationship(
        back_populates="collector",
        cascade="all, delete-orphan",
        order_by="CollectorVariant.id",
    )


class CollectorVariant(Base, TimestampMixin):
    """采集模板的厂商变体：采集时按设备厂商匹配对应命令与 TextFSM。"""

    __tablename__ = "collector_variants"
    __table_args__ = (
        UniqueConstraint("collector_id", "vendor", name="uq_collector_variant_vendor"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    collector_id: Mapped[int] = mapped_column(
        ForeignKey("collectors.id", ondelete="CASCADE"), index=True
    )
    vendor: Mapped[str] = mapped_column(String(32), default="")
    command: Mapped[str] = mapped_column(Text, default="")
    textfsm_template: Mapped[str] = mapped_column(Text, default="")
    # TextFSM 表头字段中文映射：键为 TextFSM 模板中的字段名，值为用户自定义的中文名称
    textfsm_header_cn: Mapped[dict] = mapped_column(JSON, default=dict)

    collector: Mapped[Collector] = relationship(back_populates="variants")


class CollectorRun(Base, TimestampMixin):
    __tablename__ = "collector_runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    collection_task_id: Mapped[int | None] = mapped_column(
        ForeignKey("collection_tasks.id", ondelete="SET NULL"), nullable=True, index=True
    )
    # 采集模板删除后历史采集结果保留，仅将引用置空；展示继续使用 collector_name 快照
    collector_id: Mapped[int | None] = mapped_column(
        ForeignKey("collectors.id", ondelete="SET NULL"), nullable=True, index=True
    )
    collector_name: Mapped[str] = mapped_column(String(128), default="")
    device_id: Mapped[int | None] = mapped_column(
        ForeignKey("devices.id", ondelete="SET NULL"), nullable=True
    )
    device_name: Mapped[str] = mapped_column(String(128), default="")
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    raw: Mapped[str] = mapped_column(Text, default="")
    result: Mapped[dict] = mapped_column(JSON, default=dict)
    log_path: Mapped[str] = mapped_column(String(512), default="")
    error: Mapped[str] = mapped_column(Text, default="")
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
    created_by: Mapped[str] = mapped_column(String(64), default="")

    collection_task: Mapped["CollectionTask | None"] = relationship(
        back_populates="runs"
    )


class CollectionTask(Base, TimestampMixin):
    """信息采集：一次「采集模板集合 × 目标设备集合」的批量执行记录。

    创建时立即生成 CollectorRun 并开始执行。
    """

    __tablename__ = "collection_tasks"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128), default="")
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    collector_ids: Mapped[list] = mapped_column(JSON, default=list)
    device_ids: Mapped[list] = mapped_column(JSON, default=list)
    max_concurrency: Mapped[int] = mapped_column(Integer, default=20)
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

    runs: Mapped[list[CollectorRun]] = relationship(
        back_populates="collection_task",
        cascade="all, delete-orphan",
    )


class TransferJob(Base, TimestampMixin):
    """文件传输：一次「协议 + 文件 + 设备集合」的传输作业。"""

    __tablename__ = "transfer_jobs"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128), default="")
    protocol: Mapped[str] = mapped_column(String(16), default="sftp")  # ftp|scp|sftp|tftp
    direction: Mapped[str] = mapped_column(String(16), default="upload")  # upload|download
    remote_path: Mapped[str] = mapped_column(String(512), default="")
    local_dir: Mapped[str] = mapped_column(String(512), default="")
    port: Mapped[int | None] = mapped_column(Integer, nullable=True)
    concurrency: Mapped[int] = mapped_column(Integer, default=5)
    # 作业级登录凭据；为空时回退使用设备管理中配置的账号密码
    username: Mapped[str] = mapped_column(String(128), default="")
    password_enc: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    total_files: Mapped[int] = mapped_column(Integer, default=0)
    total_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    transferred_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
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
    message: Mapped[str] = mapped_column(Text, default="")

    targets: Mapped[list["TransferTarget"]] = relationship(
        back_populates="job", cascade="all, delete-orphan"
    )


class TransferTarget(Base, TimestampMixin):
    """单个设备上的单个文件传输进度。"""

    __tablename__ = "transfer_targets"

    id: Mapped[int] = mapped_column(primary_key=True)
    job_id: Mapped[int] = mapped_column(
        ForeignKey("transfer_jobs.id", ondelete="CASCADE"), index=True
    )
    device_id: Mapped[int | None] = mapped_column(
        ForeignKey("devices.id", ondelete="SET NULL"), nullable=True
    )
    device_name: Mapped[str] = mapped_column(String(128), default="")
    device_host: Mapped[str] = mapped_column(String(128), default="")
    file_name: Mapped[str] = mapped_column(String(255), default="")
    local_path: Mapped[str] = mapped_column(String(512), default="")
    remote_path: Mapped[str] = mapped_column(String(512), default="")
    file_size: Mapped[int] = mapped_column(BigInteger, default=0)
    transferred: Mapped[int] = mapped_column(BigInteger, default=0)
    speed: Mapped[float] = mapped_column(default=0.0)
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    message: Mapped[str] = mapped_column(Text, default="")
    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    heartbeat_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    job: Mapped[TransferJob] = relationship(back_populates="targets")


class ScheduledTask(Base, TimestampMixin):
    __tablename__ = "scheduled_tasks"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128))
    kind: Mapped[str] = mapped_column(
        String(32), default="backup"
    )  # backup | collector | inspect | save | transfer_cleanup | discover | ldap_sync | history_cleanup
    # 自动巡检可选择多个采集模板
    collector_ids: Mapped[list] = mapped_column(JSON, default=list)
    cron: Mapped[str] = mapped_column(String(64), default="0 2 * * *")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    # 保留天数：transfer_cleanup（传输文件清理，默认 3 天）与
    # history_cleanup（历史任务记录清理，默认 90 天）使用
    retention_days: Mapped[int] = mapped_column(Integer, default=3)
    # 设备自动发现配置（仅 discover 使用），凭据加密保存
    discover_targets: Mapped[str] = mapped_column(Text, default="")
    # ssh | telnet | snmp | snmp+cli（SNMP + CLI 混合：SNMP → SSH → Telnet 逐级回退）
    discover_protocol: Mapped[str] = mapped_column(String(16), default="ssh")
    # 扫描端口：SSH/Telnet 单协议或 SNMP 单协议使用；snmp+cli 下为 SNMP 端口（默认 161）
    discover_port: Mapped[int] = mapped_column(Integer, default=22)
    # snmp+cli 混合协议的 SSH / Telnet 端口：既用于对应回退阶段扫描，也是命中后写入设备管理的登录端口（SNMP 命中同样按 ssh + SSH 端口加入）
    discover_ssh_port: Mapped[int] = mapped_column(Integer, default=22)
    discover_telnet_port: Mapped[int] = mapped_column(Integer, default=23)
    discover_username: Mapped[str] = mapped_column(String(128), default="")
    discover_password_enc: Mapped[str] = mapped_column(Text, default="")
    discover_enable_password_enc: Mapped[str] = mapped_column(Text, default="")
    # SNMP 自动发现团体名，加密保存
    discover_community_enc: Mapped[str] = mapped_column(Text, default="")
    # 任务并发数（自动备份 / 自动巡检 / 自动保存 / 设备自动发现使用；
    # transfer_cleanup / history_cleanup / ldap_sync 不使用），默认 20，上限 32
    max_concurrency: Mapped[int] = mapped_column(Integer, default=20)
    # 自动发现设备加入设备管理时的登录配置：SSH / Telnet 沿用扫描字段；仅纯 SNMP 单独配置登录协议 / 端口与凭据（snmp+cli 不再读取这些字段）
    discover_login_protocol: Mapped[str] = mapped_column(String(16), default="ssh")
    discover_login_port: Mapped[int] = mapped_column(Integer, default=22)
    discover_login_username: Mapped[str] = mapped_column(String(128), default="")
    discover_login_password_enc: Mapped[str] = mapped_column(Text, default="")
    discover_login_enable_password_enc: Mapped[str] = mapped_column(Text, default="")
    last_run_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    next_run_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    targets: Mapped[list["ScheduledTaskTarget"]] = relationship(
        back_populates="scheduled_task", cascade="all, delete-orphan"
    )
    # 自动发现分类策略：按 sort_order 从上到下匹配，首个命中的启用策略决定设备区域 / 类型
    discover_policies: Mapped[list["ScheduledTaskDiscoverPolicy"]] = relationship(
        back_populates="scheduled_task",
        cascade="all, delete-orphan",
        order_by="ScheduledTaskDiscoverPolicy.sort_order, ScheduledTaskDiscoverPolicy.id",
    )
    runs: Mapped[list["ScheduledTaskRun"]] = relationship(
        back_populates="scheduled_task", cascade="all, delete-orphan"
    )


class ScheduledTaskDiscoverPolicy(Base, TimestampMixin):
    """自动发现策略：按目标 IP / 设备名称 / 厂商 / 型号条件匹配后指定设备区域与类型。"""

    __tablename__ = "scheduled_task_discover_policies"

    id: Mapped[int] = mapped_column(primary_key=True)
    scheduled_task_id: Mapped[int] = mapped_column(
        ForeignKey("scheduled_tasks.id", ondelete="CASCADE"), index=True
    )
    name: Mapped[str] = mapped_column(String(128), default="")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    # 显式兜底：不配置任何条件，匹配全部设备
    match_all: Mapped[bool] = mapped_column(Boolean, default=False)
    # 条件关系：any=满足任一条件（默认，IP 或名称）；all=全部已配置条件同时满足
    match_mode: Mapped[str] = mapped_column(String(8), default="any")
    # 目标 IP 条件：eq 等于 / ne 不等于 / in_network 在网段或范围内 / not_in_network 不在网段或范围内
    ip_operator: Mapped[str] = mapped_column(String(16), default="")
    ip_value: Mapped[str] = mapped_column(String(64), default="")
    # 设备名称条件：contains 包含 / eq 等于 / not_contains 不包含 / regex 正则
    name_operator: Mapped[str] = mapped_column(String(16), default="")
    name_value: Mapped[str] = mapped_column(String(128), default="")
    # 厂商条件：eq 等于 / ne 不等于
    vendor_operator: Mapped[str] = mapped_column(String(8), default="")
    vendor_value: Mapped[str] = mapped_column(String(64), default="")
    # 设备型号条件：contains 包含 / eq 等于 / not_contains 不包含 / regex 正则
    model_operator: Mapped[str] = mapped_column(String(16), default="")
    model_value: Mapped[str] = mapped_column(String(128), default="")
    # 命中后写入设备管理的设备区域 / 设备类型
    region: Mapped[str] = mapped_column(String(32), default="")
    device_type: Mapped[str] = mapped_column(String(32), default="")

    scheduled_task: Mapped[ScheduledTask] = relationship(back_populates="discover_policies")


class ScheduledTaskTarget(Base):
    __tablename__ = "scheduled_task_targets"
    __table_args__ = (
        UniqueConstraint("scheduled_task_id", "device_id", name="uq_scheduled_task_device"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    scheduled_task_id: Mapped[int] = mapped_column(
        ForeignKey("scheduled_tasks.id", ondelete="CASCADE"), index=True
    )
    device_id: Mapped[int | None] = mapped_column(
        ForeignKey("devices.id", ondelete="SET NULL"), nullable=True
    )
    device_name: Mapped[str] = mapped_column(String(128), default="")

    scheduled_task: Mapped[ScheduledTask] = relationship(back_populates="targets")


class ScheduledTaskRun(Base, TimestampMixin):
    __tablename__ = "scheduled_task_runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    scheduled_task_id: Mapped[int | None] = mapped_column(
        ForeignKey("scheduled_tasks.id", ondelete="CASCADE"), nullable=True, index=True
    )
    scheduled_task_name: Mapped[str] = mapped_column(String(128), default="")
    kind: Mapped[str] = mapped_column(String(32), default="backup")
    trigger: Mapped[str] = mapped_column(String(16), default="cron")  # cron | manual
    # queued | running | success | partial | failed
    status: Mapped[str] = mapped_column(String(16), default="queued", index=True)
    total: Mapped[int] = mapped_column(Integer, default=0)
    succeeded: Mapped[int] = mapped_column(Integer, default=0)
    failed: Mapped[int] = mapped_column(Integer, default=0)
    message: Mapped[str] = mapped_column(Text, default="")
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

    scheduled_task: Mapped[ScheduledTask | None] = relationship(back_populates="runs")


class ConfigCheckRule(Base, TimestampMixin):
    """配置检查规则：统一支持「整份配置步骤」与「配置块分支」两部分。

    - 配置块：先按起始/结尾条件匹配所有配置块，再在每个块内按分支判断；
    - 整份配置：仅对未被任何配置块覆盖的配置文本执行规则级步骤；
    - 命中配置块的按分支逻辑检查，未命中任何配置块时配置块部分忽略，由整份配置步骤决定；
    - 两部分都通过时整条规则通过。
    """

    __tablename__ = "config_check_rules"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    created_by: Mapped[str] = mapped_column(String(64), default="")
    # 统一规则类型（兼容旧库 text / block，启动时自动迁移为 unified）
    check_type: Mapped[str] = mapped_column(String(16), default="unified")
    # 配置块起始/结尾条件，均按行匹配；结尾留空表示到下一个起始块或配置末尾
    block_start_content: Mapped[str] = mapped_column(Text, default="")
    block_start_mode: Mapped[str] = mapped_column(String(12), default="regex")
    block_end_content: Mapped[str] = mapped_column(Text, default="")
    block_end_mode: Mapped[str] = mapped_column(String(12), default="regex")

    # 整份配置检查的步骤（branch_id 为空）；配置块分支的检查项复用单条内部步骤挂在 ConfigCheckBranch 下
    steps: Mapped[list["ConfigCheckStep"]] = relationship(
        back_populates="rule",
        cascade="all, delete-orphan",
        order_by="ConfigCheckStep.step_no",
    )
    # 配置块检查的分支判断：块内命中任意一个分支即视为块通过
    branches: Mapped[list["ConfigCheckBranch"]] = relationship(
        back_populates="rule",
        cascade="all, delete-orphan",
        order_by="ConfigCheckBranch.sort_order",
    )


class ConfigCheckBranch(Base, TimestampMixin):
    """配置块检查分支：先判断块内是否存在判断条件，命中后再检查该分支的检查项。

    一个配置块内可以有多个分支（如 access 接口检查 MAC 限制、trunk 接口检查
    DHCP Snooping），命中任意一个分支即视为该配置块通过；未命中任何分支视为未通过。
    分支检查项直接按组合表达式判断，步骤关系仅用于持久化（固定一条，兼容旧多步骤数据）。
    """

    __tablename__ = "config_check_branches"

    id: Mapped[int] = mapped_column(primary_key=True)
    rule_id: Mapped[int] = mapped_column(
        ForeignKey("config_check_rules.id", ondelete="CASCADE"), index=True
    )
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    # 分支判断条件：仅用于判断块内是否存在某段配置，不作为缺失项展示
    # condition_mode 支持 contains / regex / not_contains / not_regex / empty（块内为空）
    condition_content: Mapped[str] = mapped_column(Text, default="")
    condition_mode: Mapped[str] = mapped_column(String(12), default="regex")

    rule: Mapped[ConfigCheckRule] = relationship(back_populates="branches")
    steps: Mapped[list["ConfigCheckStep"]] = relationship(
        back_populates="branch",
        cascade="all, delete-orphan",
        order_by="ConfigCheckStep.step_no",
    )


class ConfigCheckStep(Base, TimestampMixin):
    """检查步骤：步骤内检查项按 relation 组合（and=全部存在 / or=任一存在）。

    执行时按 step_no 顺序串联，前一步通过后才会继续检查下一步。
    """

    __tablename__ = "config_check_steps"
    __table_args__ = (
        UniqueConstraint("rule_id", "step_no", name="uq_config_check_step_rule_no"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    rule_id: Mapped[int] = mapped_column(
        ForeignKey("config_check_rules.id", ondelete="CASCADE"), index=True
    )
    # 配置块分支关联；分支检查项复用单条内部步骤承载 expression/items，整份配置步骤为空
    branch_id: Mapped[int | None] = mapped_column(
        ForeignKey("config_check_branches.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    step_no: Mapped[int] = mapped_column(Integer, default=1)
    # 兼容旧数据：无 expression 时按 relation 将步骤内全部检查项组合（and=且 / or=或）
    relation: Mapped[str] = mapped_column(String(8), default="and")  # and | or
    # 自定义组合表达式，使用 1 开始的检查项序号，如 1 and (2 or 3)
    expression: Mapped[str] = mapped_column(Text, default="")

    rule: Mapped[ConfigCheckRule] = relationship(back_populates="steps")
    branch: Mapped["ConfigCheckBranch | None"] = relationship(back_populates="steps")
    items: Mapped[list["ConfigCheckItem"]] = relationship(
        back_populates="step",
        cascade="all, delete-orphan",
        order_by="ConfigCheckItem.sort_order",
    )


class ConfigCheckItem(Base, TimestampMixin):
    """检查项：一段配置文本，按 contains（包含）/ regex（正则）判断是否存在。"""

    __tablename__ = "config_check_items"

    id: Mapped[int] = mapped_column(primary_key=True)
    step_id: Mapped[int] = mapped_column(
        ForeignKey("config_check_steps.id", ondelete="CASCADE"), index=True
    )
    content: Mapped[str] = mapped_column(Text, default="")
    mode: Mapped[str] = mapped_column(String(12), default="regex")  # contains | regex
    sort_order: Mapped[int] = mapped_column(Integer, default=0)

    step: Mapped[ConfigCheckStep] = relationship(back_populates="items")


class ConfigCheckRun(Base, TimestampMixin):
    """配置检查执行记录：一条规则 × 一批设备。"""

    __tablename__ = "config_check_runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    rule_id: Mapped[int | None] = mapped_column(
        ForeignKey("config_check_rules.id", ondelete="SET NULL"), nullable=True, index=True
    )
    rule_name: Mapped[str] = mapped_column(String(128), default="")
    # 本次检查的目标设备 ID 列表，供详情展示与编辑重新执行时回显
    device_ids: Mapped[list] = mapped_column(JSON, default=list)
    # live=实时抓取运行配置 / backup=使用最近一次备份
    source: Mapped[str] = mapped_column(String(16), default="live")
    # 本次检查并发数（1~32），默认 20
    max_concurrency: Mapped[int] = mapped_column(Integer, default=20)
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    total: Mapped[int] = mapped_column(Integer, default=0)
    passed: Mapped[int] = mapped_column(Integer, default=0)
    failed: Mapped[int] = mapped_column(Integer, default=0)
    message: Mapped[str] = mapped_column(Text, default="")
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

    results: Mapped[list["ConfigCheckResult"]] = relationship(
        back_populates="run",
        cascade="all, delete-orphan",
        order_by="ConfigCheckResult.id",
    )


class ConfigCheckResult(Base, TimestampMixin):
    """单台设备的配置检查结果：detail 保存每步命中/缺失明细。"""

    __tablename__ = "config_check_results"
    __table_args__ = (Index("ix_config_check_results_run", "run_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(
        ForeignKey("config_check_runs.id", ondelete="CASCADE"), index=True
    )
    device_id: Mapped[int | None] = mapped_column(
        ForeignKey("devices.id", ondelete="SET NULL"), nullable=True
    )
    device_name: Mapped[str] = mapped_column(String(128), default="")
    # 设备 IP 快照：创建 / 编辑检查记录时保存，设备删除或修改地址后仍可追溯
    device_ip: Mapped[str] = mapped_column(String(128), default="")
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    message: Mapped[str] = mapped_column(Text, default="")
    detail: Mapped[dict] = mapped_column(JSON, default=dict)
    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # 单台设备读取配置期间刷新心跳，配合运行记录心跳用于僵尸任务回收
    heartbeat_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    run: Mapped[ConfigCheckRun] = relationship(back_populates="results")
