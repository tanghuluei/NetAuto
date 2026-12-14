from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

RoleLiteral = Literal["admin", "operator", "approver", "viewer"]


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
    new_password: str = Field(min_length=6, max_length=128)


class ProfileUpdate(BaseModel):
    full_name: str | None = Field(default=None, max_length=128)
    email: str | None = Field(default=None, max_length=128)


class UserCreate(BaseModel):
    username: str = Field(min_length=2, max_length=64)
    password: str = Field(min_length=6, max_length=128)
    full_name: str = ""
    email: str = ""
    role: RoleLiteral = "operator"
    is_active: bool = True


class UserUpdate(BaseModel):
    full_name: str | None = None
    email: str | None = None
    role: RoleLiteral | None = None
    is_active: bool | None = None
    password: str | None = Field(default=None, min_length=6, max_length=128)


class DeviceIn(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    host: str = Field(min_length=1, max_length=128)
    port: int = Field(default=22, ge=1, le=65535)
    vendor: str = Field(min_length=1, max_length=32)
    protocol: Literal["ssh", "telnet"] = "ssh"
    username: str = Field(default="", max_length=128)
    password: str = ""
    enable_password: str = ""
    model: str = ""
    serial: str = ""
    description: str = ""


class DeviceUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    host: str | None = Field(default=None, min_length=1, max_length=128)
    port: int | None = Field(default=None, ge=1, le=65535)
    vendor: str | None = None
    protocol: Literal["ssh", "telnet"] | None = None
    username: str | None = None
    password: str | None = None
    enable_password: str | None = None
    model: str | None = None
    serial: str | None = None
    description: str | None = None


class ExecIn(BaseModel):
    commands: list[str] = Field(default_factory=list)
    save: bool = False
    allow_dangerous: bool = False


class TemplateIn(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    vendor: str = ""
    body: str = ""
    variables_schema: dict = Field(default_factory=dict)
    changelog: str = "创建模板"

    @field_validator("variables_schema", mode="before")
    @classmethod
    def _normalize_schema(cls, value):
        return _coerce_schema(value)


class TemplateUpdate(BaseModel):
    name: str | None = None
    vendor: str | None = None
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
    template_id: int | None = None
    version_id: int | None = None
    variables: dict = Field(default_factory=dict)
    raw_config: str = ""


class CommandCheckIn(BaseModel):
    commands: list[str] = Field(default_factory=list)


class BatchDeployIn(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    template_id: int | None = None
    version_id: int | None = None
    variables: dict = Field(default_factory=dict)
    device_ids: list[int] = Field(default_factory=list)
    raw_config: str = ""
    max_concurrency: int = Field(default=20, ge=1, le=200)
    stop_on_error: bool = True
    allow_dangerous: bool = False


class CollectorVariantIn(BaseModel):
    vendor: str = Field(min_length=1, max_length=32)
    command: str = ""
    textfsm_template: str = ""


class CollectorIn(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    description: str = ""
    variants: list[CollectorVariantIn] = Field(default_factory=list)


class CollectorUpdate(BaseModel):
    name: str | None = None
    description: str | None = None
    variants: list[CollectorVariantIn] | None = None


class CollectorRunIn(BaseModel):
    device_ids: list[int] = Field(default_factory=list)


class CollectorBatchRunIn(BaseModel):
    collector_ids: list[int] = Field(default_factory=list)
    device_ids: list[int] = Field(default_factory=list)


class CollectionTaskIn(BaseModel):
    name: str = Field(default="", max_length=128)
    collector_ids: list[int] = Field(default_factory=list)
    device_ids: list[int] = Field(default_factory=list)
    max_concurrency: int = Field(default=20, ge=1, le=200)


class TransferIn(BaseModel):
    name: str = Field(default="", max_length=128)
    protocol: Literal["ftp", "scp", "sftp", "tftp"] = "sftp"
    direction: Literal["upload", "download"] = "upload"
    device_ids: list[int] = Field(default_factory=list)
    remote_path: str = Field(default="", max_length=512)
    port: int | None = Field(default=None, ge=1, le=65535)
    concurrency: int = Field(default=5, ge=1, le=32)


class SystemSettingsUpdate(BaseModel):
    values: dict[str, Any] = Field(default_factory=dict)


class ScheduleIn(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    kind: Literal["backup", "collector", "inspect", "save"] = "backup"
    collector_ids: list[int] = Field(default_factory=list)
    device_ids: list[int] = Field(default_factory=list)
    cron: str = "0 2 * * *"
    enabled: bool = True


class ConfigCheckItemIn(BaseModel):
    """一条检查项：配置片段 + 匹配方式。"""

    content: str = Field(min_length=1)
    mode: Literal["contains", "regex"] = "contains"


class ConfigCheckStepIn(BaseModel):
    """一个检查步骤：步骤内检查项按 and（且）/ or（或）组合。"""

    relation: Literal["and", "or"] = "and"
    remark: str = Field(default="", max_length=255)
    items: list[ConfigCheckItemIn] = Field(default_factory=list)


class ConfigCheckRuleIn(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    description: str = ""
    steps: list[ConfigCheckStepIn] = Field(default_factory=list)


class ConfigCheckRuleUpdate(BaseModel):
    name: str | None = None
    description: str | None = None
    steps: list[ConfigCheckStepIn] | None = None


class ConfigCheckRunIn(BaseModel):
    rule_id: int
    device_ids: list[int] = Field(default_factory=list)
    source: Literal["live", "backup"] = "live"
