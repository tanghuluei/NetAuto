from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

RoleLiteral = Literal["admin", "approver", "viewer"]


def _coerce_schema(value: Any) -> dict:
    if value is None or value == "":
        return {}
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        import json

        try:
            parsed = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValueError(f"变量 Schema 不是合法 JSON: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ValueError("变量 Schema 必须是 JSON 对象")
        return parsed
    raise ValueError("变量 Schema 格式不正确")


class ChangePasswordIn(BaseModel):
    old_password: str
    new_password: str = Field(min_length=8, max_length=128)


class ProfileUpdate(BaseModel):
    full_name: str | None = Field(default=None, max_length=128)


class UserCreate(BaseModel):
    username: str = Field(min_length=2, max_length=64)
    password: str = Field(min_length=8, max_length=128)
    full_name: str = ""
    role: RoleLiteral = "viewer"
    is_active: bool = True
    # 首次登录是否强制修改密码（由新增/编辑用户弹窗开关控制，默认开启）
    must_change_password: bool = True


class UserUpdate(BaseModel):
    full_name: str | None = None
    role: RoleLiteral | None = None
    is_active: bool | None = None
    # 不传表示沿用原值；管理员同时改密且未显式传入时仍按原行为标记待改密
    must_change_password: bool | None = None
    password: str | None = Field(default=None, min_length=8, max_length=128)


class LdapConfigUpdate(BaseModel):
    enabled: bool = False
    server_url: str = Field(default="", max_length=255)
    base_dn: str = Field(default="", max_length=512)
    bind_dn: str = Field(default="", max_length=512)
    # 留空表示保持原绑定密码，避免编辑其他配置时误清空
    bind_password: str | None = Field(default=None, max_length=256)
    clear_bind_password: bool = False
    user_filter: str = Field(default="", max_length=1024)
    username_attribute: str = Field(default="sAMAccountName", max_length=128)
    display_name_attribute: str = Field(default="displayName", max_length=128)
    default_role: RoleLiteral = "viewer"
    connect_timeout: int = Field(default=1, ge=1, le=60)
    # 同步范围：可多选 OU / 容器、AD 组与指定用户，全部留空表示同步 Base DN 下全部用户
    sync_ous: list[str] = Field(default_factory=list, max_length=200)
    sync_groups: list[str] = Field(default_factory=list, max_length=200)
    sync_users: list[str] = Field(default_factory=list, max_length=1000)
    # 同步范围单独指定的角色：键为规范化 DN，值为 admin / approver / viewer
    scope_roles: dict[str, str] = Field(default_factory=dict)


class LdapBatchIdsIn(BaseModel):
    """AD 同步用户批量操作的主键列表（仅平台本地记录，不影响 AD 域）。"""

    ids: list[int] = Field(default_factory=list)


class LdapBatchUpdateIn(BaseModel):
    """批量修改同步用户的平台属性：角色 / 启用状态，留空表示不修改。"""

    ids: list[int] = Field(default_factory=list)
    role: RoleLiteral | None = None
    is_active: bool | None = None


class DeviceIn(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    host: str = Field(min_length=1, max_length=128)
    port: int = Field(default=22, ge=1, le=65535)
    vendor: str = Field(min_length=1, max_length=32)
    region: str = Field(min_length=1, max_length=31)
    device_type: str = Field(min_length=1, max_length=31)
    protocol: Literal["ssh", "telnet"] = "ssh"
    username: str = Field(default="", max_length=128)
    password: str = ""
    enable_password: str = ""
    model: str = ""
    description: str = ""


class DeviceUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    host: str | None = Field(default=None, min_length=1, max_length=128)
    port: int | None = Field(default=None, ge=1, le=65535)
    vendor: str | None = None
    region: str | None = Field(default=None, min_length=1, max_length=31)
    device_type: str | None = Field(default=None, min_length=1, max_length=31)
    protocol: Literal["ssh", "telnet"] | None = None
    username: str | None = None
    password: str | None = None
    enable_password: str | None = None
    model: str | None = None
    description: str | None = None


class ExecIn(BaseModel):
    commands: list[str] = Field(default_factory=list)
    allow_dangerous: bool = False


class TemplateIn(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    body: str = ""
    variables_schema: dict = Field(default_factory=dict)
    changelog: str = "创建模板"

    @field_validator("variables_schema", mode="before")
    @classmethod
    def _normalize_schema(cls, value):
        return _coerce_schema(value)


class TemplateUpdate(BaseModel):
    name: str | None = None
    body: str | None = None


class TemplateVersionIn(BaseModel):
    body: str = ""
    variables_schema: dict = Field(default_factory=dict)
    changelog: str = ""

    @field_validator("variables_schema", mode="before")
    @classmethod
    def _normalize_schema(cls, value):
        return _coerce_schema(value)


class RenderIn(BaseModel):
    version_id: int | None = None
    variables: dict = Field(default_factory=dict)


class ConfigCheckIn(BaseModel):
    raw_config: str = ""


class CommandCheckIn(BaseModel):
    commands: list[str] = Field(default_factory=list)


class BatchDeployIn(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    device_ids: list[int] = Field(default_factory=list)
    raw_config: str = ""
    max_concurrency: int = Field(default=20, ge=1, le=32)
    stop_on_error: bool = True
    backup_before_deploy: bool = True
    allow_dangerous: bool = False


class CollectorVariantIn(BaseModel):
    vendor: str = Field(min_length=1, max_length=32)
    command: str = ""
    textfsm_template: str = ""
    # TextFSM 表头字段中文映射：键为 TextFSM 模板中的字段名，值为用户自定义的中文名称
    textfsm_header_cn: dict = Field(default_factory=dict)


class CollectorIn(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    variants: list[CollectorVariantIn] = Field(default_factory=list)


class CollectorUpdate(BaseModel):
    name: str | None = None
    variants: list[CollectorVariantIn] | None = None


class TextFSMValidateIn(BaseModel):
    textfsm_template: str = ""


class HeaderMappingIn(BaseModel):
    # 表头字段中文映射：键为 TextFSM 表头字段，值为中文名称
    textfsm_header_cn: dict = Field(default_factory=dict)


class CollectorRunIn(BaseModel):
    device_ids: list[int] = Field(default_factory=list)


class CollectorBatchRunIn(BaseModel):
    collector_ids: list[int] = Field(default_factory=list)
    device_ids: list[int] = Field(default_factory=list)


class CollectionTaskIn(BaseModel):
    name: str = Field(default="", max_length=128)
    collector_ids: list[int] = Field(default_factory=list)
    device_ids: list[int] = Field(default_factory=list)
    max_concurrency: int = Field(default=20, ge=1, le=32)


class TransferIn(BaseModel):
    name: str = Field(default="", max_length=128)
    protocol: Literal["ftp", "scp", "sftp", "tftp"] = "sftp"
    direction: Literal["upload", "download"] = "upload"
    device_ids: list[int] = Field(default_factory=list)
    remote_path: str = Field(default="", max_length=512)
    port: int | None = Field(default=None, ge=1, le=65535)
    concurrency: int = Field(default=5, ge=1, le=32)
    # 可选登录凭据；留空时使用设备管理中保存的账号密码
    username: str = Field(default="", max_length=128)
    password: str = Field(default="", max_length=128)


class SystemSettingsUpdate(BaseModel):
    values: dict[str, Any] = Field(default_factory=dict)


class LayoutDefaultsIn(BaseModel):
    """前端表格列宽与分页大小的全局默认布局。"""

    page_sizes: dict[str, int] = Field(default_factory=dict)
    table_widths: dict[str, dict[str, int]] = Field(default_factory=dict)


class DiscoverPolicyIn(BaseModel):
    """自动发现分类策略：按条件匹配扫描到的设备，命中后指定设备区域与类型。"""

    name: str = Field(min_length=1, max_length=128)
    enabled: bool = True
    # 显式勾选「匹配全部（兜底）」时不允许再配置条件
    match_all: bool = False
    # any=满足任一已配置条件；all=全部已配置条件同时满足
    match_mode: Literal["any", "all"] = "any"
    ip_operator: Literal["", "eq", "ne", "in_network", "not_in_network"] = ""
    ip_value: str = Field(default="", max_length=64)
    name_operator: Literal["", "contains", "eq", "not_contains", "regex"] = ""
    name_value: str = Field(default="", max_length=128)
    vendor_operator: Literal["", "eq", "ne"] = ""
    vendor_value: str = Field(default="", max_length=64)
    model_operator: Literal["", "contains", "eq", "not_contains", "regex"] = ""
    model_value: str = Field(default="", max_length=128)
    region: str = Field(default="", max_length=31)
    device_type: str = Field(default="", max_length=31)


class DiscoverPolicyPreviewIn(BaseModel):
    """自动发现策略匹配测试请求：目标 IP、设备名称、厂商、型号可为空。"""

    policies: list[DiscoverPolicyIn] = Field(default_factory=list, max_length=100)
    host: str = Field(default="", max_length=128)
    device_name: str = Field(default="", max_length=128)
    vendor: str = Field(default="", max_length=64)
    model: str = Field(default="", max_length=128)


class ScheduledTaskIn(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    kind: Literal[
        "backup",
        "collector",
        "inspect",
        "save",
        "transfer_cleanup",
        "discover",
        "ldap_sync",
        "history_cleanup",
    ] = "backup"
    collector_ids: list[int] = Field(default_factory=list)
    device_ids: list[int] = Field(default_factory=list)
    cron: str = "0 2 * * *"
    enabled: bool = True
    # 保留天数：transfer_cleanup（传输文件清理，默认 3 天、最大 365 天）与
    # history_cleanup（历史任务记录清理，默认 90 天、最大 3650 天）使用；
    # 历史任务记录清理未显式提交时由接口层按默认 90 天填充
    retention_days: int = Field(default=3, ge=1, le=3650)
    # 设备自动发现配置（仅 discover 使用）；编辑时密码留空表示保持原值
    discover_targets: str = Field(default="", max_length=20000)
    # snmp+cli：SNMP + CLI 混合协议，按 SNMP → SSH → Telnet 逐级回退
    discover_protocol: Literal["ssh", "telnet", "snmp", "snmp+cli"] = "ssh"
    # 扫描端口：SSH / Telnet / SNMP 单协议使用；snmp+cli 下表示 SNMP 端口（默认 161）
    discover_port: int = Field(default=22, ge=1, le=65535)
    # snmp+cli 回退到 SSH / Telnet 时使用的端口
    discover_ssh_port: int = Field(default=22, ge=1, le=65535)
    discover_telnet_port: int = Field(default=23, ge=1, le=65535)
    discover_username: str = Field(default="", max_length=128)
    discover_password: str = Field(default="", max_length=128)
    discover_enable_password: str = Field(default="", max_length=128)
    # SNMP 团体名（仅 snmp 协议使用），编辑时留空保持原值
    discover_community: str = Field(default="", max_length=128)
    # 任务并发数（1~32）：自动备份 / 自动巡检 / 自动保存 / 设备自动发现使用；
    # transfer_cleanup / history_cleanup / ldap_sync 不使用（保存默认值），默认 20
    max_concurrency: int = Field(default=20, ge=1, le=32)
    # 兼容旧客户端提交的自动发现并发字段；仅当未提交 max_concurrency 时生效
    discover_concurrency: int | None = None

    @model_validator(mode="after")
    def _fill_legacy_scheduled_concurrency(self):
        if (
            self.discover_concurrency is not None
            and "max_concurrency" not in self.model_fields_set
        ):
            self.max_concurrency = max(1, min(int(self.discover_concurrency), 32))
        return self

    # 自动发现分类策略：至少一条启用策略；按顺序匹配，首个命中生效
    discover_policies: list[DiscoverPolicyIn] = Field(default_factory=list, max_length=100)
    # 加入设备管理的登录配置：SSH / Telnet 沿用扫描字段；仅纯 SNMP 单独填写登录协议 / 端口；
    # snmp+cli 不使用该登录协议 / 端口，按实际命中通道与 discover_ssh_port / discover_telnet_port 保存（SNMP / SSH 命中均为 ssh + SSH 端口）
    discover_login_protocol: Literal["ssh", "telnet"] = "ssh"
    discover_login_port: int = Field(default=22, ge=1, le=65535)
    discover_login_username: str = Field(default="", max_length=128)
    discover_login_password: str = Field(default="", max_length=128)
    discover_login_enable_password: str = Field(default="", max_length=128)


class DeviceBatchIdsIn(BaseModel):
    ids: list[int] = Field(default_factory=list)


class DeviceBatchUpdateIn(BaseModel):
    """设备批量修改：设备区域 / 设备类型 / 账号 / 密码 / 特权密码，留空表示不修改。"""

    ids: list[int] = Field(default_factory=list)
    region: str = ""
    device_type: str = ""
    username: str = ""
    password: str = ""
    enable_password: str = ""


class ConfigCheckItemIn(BaseModel):
    """一条检查项：配置片段 + 匹配方式。"""

    content: str = Field(min_length=1)
    mode: Literal["contains", "regex"] = "regex"


class ConfigCheckStepIn(BaseModel):
    """一个检查步骤：步骤内检查项通过自定义表达式按 and / or 组合。"""

    # relation 仅兼容旧客户端；存在 expression 时以 expression 为准
    relation: Literal["and", "or"] = "and"
    expression: str = Field(default="", max_length=2000)
    items: list[ConfigCheckItemIn] = Field(default_factory=list)


class ConfigCheckBranchIn(BaseModel):
    """配置块分支判断：先判断块内是否存在某个配置，命中后再按表达式检查该分支的检查项。"""

    # condition_mode=empty（块内为空）时无需填写判断条件内容
    condition_content: str = ""
    # contains / regex / not_contains / not_regex / empty
    condition_mode: Literal[
        "contains", "regex", "not_contains", "not_regex", "empty"
    ] = "regex"
    # 分支检查项组合表达式，留空时默认全部按「且」组合
    expression: str = Field(default="", max_length=2000)
    # 分支可不配置检查项，此时判断条件命中即视为该分支通过
    items: list[ConfigCheckItemIn] = Field(default_factory=list)
    # 兼容上一版分支结构：分支下提交了多个步骤时由服务端合并为单个组合表达式
    steps: list[ConfigCheckStepIn] | None = None


class ConfigCheckRuleIn(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    # 统一规则类型；兼容旧客户端传入 text / block
    check_type: Literal["unified", "text", "block"] = "unified"
    block_start_content: str = ""
    block_start_mode: Literal["contains", "regex"] = "regex"
    block_end_content: str = ""
    block_end_mode: Literal["contains", "regex"] = "regex"
    # 整份配置检查的步骤（仅检查未被配置块覆盖的配置文本）
    steps: list[ConfigCheckStepIn] = Field(default_factory=list)
    # 配置块检查的分支判断（每个分支含判断条件 + 检查项组合表达式）
    branches: list[ConfigCheckBranchIn] = Field(default_factory=list)


class ConfigCheckRuleUpdate(BaseModel):
    name: str | None = None
    check_type: Literal["unified", "text", "block"] | None = None
    block_start_content: str | None = None
    block_start_mode: Literal["contains", "regex"] | None = None
    block_end_content: str | None = None
    block_end_mode: Literal["contains", "regex"] | None = None
    steps: list[ConfigCheckStepIn] | None = None
    branches: list[ConfigCheckBranchIn] | None = None


class ConfigCheckRunIn(BaseModel):
    rule_id: int
    device_ids: list[int] = Field(default_factory=list)
    source: Literal["live", "backup"] = "live"
    # 本次检查并发数（1~32），默认 20
    max_concurrency: int = Field(default=20, ge=1, le=32)


# ---------- 服务器管理（内置 RADIUS 与外部 RADIUS 对接） ----------
class RadiusBuiltinConfigIn(BaseModel):
    enabled: bool = True
    bind_host: str = Field(default="0.0.0.0", max_length=64)
    auth_port: int = Field(default=1812, ge=1, le=65535)
    acct_port: int = Field(default=1813, ge=1, le=65535)
    # 首次配置必填全局默认共享密钥；编辑留空保持原密钥
    default_secret: str | None = Field(default=None, max_length=256)
    default_vendor: Literal["cisco", "huawei", "h3c", "ruijie", "generic"] = "generic"
    allow_local: bool = True
    allow_ldap: bool = False
    auth_order: Literal["local_first", "ldap_first"] = "local_first"


class RadiusFailoverConfigIn(BaseModel):
    """RADIUS 主备路由与外部心跳探测设置。"""

    # builtin=当前主用内置 RADIUS / external=当前主用外部 RADIUS，另一侧自动作为备用
    primary_source: Literal["builtin", "external"] = "builtin"
    probe_interval_seconds: int = Field(default=30, ge=5, le=3600)
    probe_timeout_seconds: int = Field(default=2, ge=1, le=10)
    proxy_timeout_seconds: int = Field(default=3, ge=1, le=30)
    # 多台外部 RADIUS 转发共享的整体时间预算（秒），必须大于等于单次转发超时
    proxy_total_timeout_seconds: int = Field(default=6, ge=1, le=60)
    # 转发外部 RADIUS 时绑定的本机出口源 IP，留空自动选择
    proxy_source_ip: str = Field(default="", max_length=64)


class RadiusExternalServerIn(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    host: str = Field(min_length=1, max_length=255)
    auth_port: int = Field(default=1812, ge=1, le=65535)
    acct_port: int = Field(default=1813, ge=1, le=65535)
    # 新建时必填与外部 RADIUS 约定的共享密钥；编辑留空保持原密钥
    shared_secret: str | None = Field(default=None, max_length=256)
    priority: int = Field(default=100, ge=1, le=9999)
    enabled: bool = True
    description: str = Field(default="", max_length=1000)


class RadiusNasClientIn(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    # 单台 IP 或 CIDR 网段，例如 10.0.0.1 / 10.0.0.0/24
    ip_cidr: str = Field(min_length=1, max_length=128)
    vendor: Literal["cisco", "huawei", "h3c", "ruijie", "generic"] = "generic"
    # 新建时必填独立共享密钥；编辑留空保持原密钥
    shared_secret: str | None = Field(default=None, max_length=256)
    enabled: bool = True
    description: str = Field(default="", max_length=1000)


class RadiusAuthTestIn(BaseModel):
    username: str = Field(min_length=1, max_length=128)
    password: str = Field(min_length=1, max_length=256)
    nas_client_id: int | None = None
    nas_ip: str = Field(default="", max_length=64)
    nas_identifier: str = Field(default="netauto", max_length=128)
    calling_station_id: str = Field(default="", max_length=128)
    called_station_id: str = Field(default="", max_length=128)
    # 模拟测试时可选指定 AD 组名或 DN，多个用英文逗号分隔；留空则自动读取 AD memberOf
    groups: str = Field(default="", max_length=1000)
    # simulate=仅复用内置认证逻辑 / udp=通过真实 UDP 向本机 RADIUS 监听端口发起 Access-Request
    test_mode: Literal["simulate", "udp"] = "simulate"


class RadiusPolicyIn(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    priority: int = Field(default=100, ge=1, le=9999)
    match_type: Literal["all", "user", "group", "role"] = "all"
    match_value: str = Field(default="", max_length=255)
    action: Literal["allow", "deny"] = "allow"
    privilege: int = Field(default=1, ge=0, le=15)
    vlan_id: int = Field(default=0, ge=0, le=4094)
    filter_id: str = Field(default="", max_length=255)
    session_timeout: int = Field(default=0, ge=0, le=86400)
    idle_timeout: int = Field(default=0, ge=0, le=86400)
    # 自定义厂商属性：[{vendor, attr, type, value}]，vendor=0 表示标准属性
    custom_attrs: list[dict[str, Any]] = Field(default_factory=list)
    enabled: bool = True
    remark: str = Field(default="", max_length=1000)


# ---------- 外部通知 ----------
class NotificationChannelIn(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    channel_type: Literal["email", "webhook", "wecom", "dingtalk", "feishu"] = "webhook"
    enabled: bool = True
    config: dict[str, Any] = Field(default_factory=dict)
    description: str = Field(default="", max_length=1000)


class NotificationSendIn(BaseModel):
    title: str = Field(min_length=1, max_length=255)
    content: str = Field(min_length=1, max_length=20000)


# ---------- 报表中心 ----------
class ReportIn(BaseModel):
    name: str = Field(default="", max_length=255)
    report_type: Literal["config", "compliance", "audit", "inspection"] = "config"
    params: dict[str, Any] = Field(default_factory=dict)
