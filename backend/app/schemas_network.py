"""业务工单接口的请求/响应模型。"""

from typing import Any, Literal

from pydantic import BaseModel, Field

ProtocolLiteral = Literal["ssh", "telnet"]


class NetworkDevicePayload(BaseModel):
    name: str
    management_ip: str
    protocol: ProtocolLiteral = "ssh"
    ssh_port: int = 22
    login_user: str = ""
    login_password: str = ""
    enable_password: str = ""
    device_type: str
    brand_model: str
    location_tags: list[str] = Field(default_factory=list)
    # 可选 WiFi 名称，供工单申请的 WiFi 名称下拉菜单使用
    wifi_name: str = Field(default="", max_length=128)
    description: str = ""


class NetworkDeviceUpdate(NetworkDevicePayload):
    name: str | None = None
    management_ip: str | None = None
    protocol: ProtocolLiteral | None = None
    ssh_port: int | None = None
    login_user: str | None = None
    device_type: str | None = None
    brand_model: str | None = None
    location_tags: list[str] | None = None
    wifi_name: str | None = Field(default=None, max_length=128)
    description: str | None = None


class DhcpServerPayload(BaseModel):
    name: str
    ip: str
    login_user: str = ""
    login_password: str = ""
    model: str
    biz_type: str
    campus: str
    subnets: list[str] = Field(default_factory=list)
    description: str = ""


class DhcpServerUpdate(BaseModel):
    name: str | None = None
    ip: str | None = None
    login_user: str | None = None
    login_password: str | None = None
    model: str | None = None
    biz_type: str | None = None
    campus: str | None = None
    subnets: list[str] | None = None
    description: str | None = None


class CommandTemplatePayload(BaseModel):
    name: str
    # 命令类型：deploy=下发 / undo=撤销
    device_type: str
    # 申请类型：mac_whitelist / ip_binding / international
    business_type: str
    template_content: str
    model: str = ""
    mac_format: str = ""
    description: str = ""


class CommandTemplateUpdate(BaseModel):
    name: str | None = None
    device_type: str | None = None
    business_type: str | None = None
    template_content: str | None = None
    model: str | None = None
    mac_format: str | None = None
    description: str | None = None


class MacWhitelistPayload(BaseModel):
    mac_address: str
    user_name: str
    biz_type: str
    locations: list[str] = Field(default_factory=list)
    wifi_name: str
    reason: str = ""


class MacWhitelistUpdate(BaseModel):
    mac_address: str | None = None
    user_name: str | None = None
    biz_type: str | None = None
    locations: list[str] | None = None
    wifi_name: str | None = None
    reason: str | None = None


class IpBindingPayload(BaseModel):
    ip_address: str
    mac_address: str
    user_name: str
    biz_type: str
    campus: str
    reason: str = ""


class IpBindingUpdate(BaseModel):
    ip_address: str | None = None
    mac_address: str | None = None
    user_name: str | None = None
    biz_type: str | None = None
    campus: str | None = None
    reason: str | None = None


class ScopeResolvePayload(BaseModel):
    ip_address: str
    campus: str
    biz_type: str | None = None


class InternationalPayload(BaseModel):
    mac_address: str
    biz_type: str
    locations: list[str] = Field(default_factory=list)
    wifi_name: str
    reason: str = ""


class InternationalUpdate(BaseModel):
    mac_address: str | None = None
    biz_type: str | None = None
    locations: list[str] | None = None
    wifi_name: str | None = None
    reason: str | None = None


class ApprovalAction(BaseModel):
    approved: bool
    comment: str | None = None


class BatchDeletePayload(BaseModel):
    ids: list[int]


class ImportResult(BaseModel):
    success_count: int
    error_count: int
    errors: list[dict[str, Any]] = Field(default_factory=list)
