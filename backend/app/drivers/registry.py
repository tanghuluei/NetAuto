import re
from typing import Any

from app.core.config import Settings, get_settings
from app.drivers.base import BaseDriver, DriverError
from app.models import Device

# 厂商注册表：新增厂商只需在此追加，并实现对应的 Netmiko 连接方式即可。
VENDORS: dict[str, dict[str, Any]] = {
    "huawei_vrp": {
        "label": "华为 VRP",
        "netmiko": "huawei",
        "default_port": 22,
        "protocols": ["ssh", "telnet"],
        "show_version": "display version",
        "show_config": "display current-configuration",
        "save_command": "save",
        "config_mode": True,
        "commit_commands": [],
    },
    "h3c_comware": {
        "label": "华三 Comware",
        "netmiko": "hp_comware",
        "default_port": 22,
        "protocols": ["ssh", "telnet"],
        "show_version": "display version",
        "show_config": "display current-configuration",
        "save_command": "save force",
        "config_mode": True,
        "commit_commands": [],
    },
    "cisco_ios": {
        "label": "思科 IOS",
        "netmiko": "cisco_ios",
        "default_port": 22,
        "protocols": ["ssh", "telnet"],
        "show_version": "show version",
        "show_config": "show running-config",
        "save_command": "write memory",
        "config_mode": True,
        "commit_commands": [],
    },
    "cisco_nxos": {
        "label": "思科 NX-OS",
        "netmiko": "cisco_nxos",
        "default_port": 22,
        "protocols": ["ssh", "telnet"],
        "show_version": "show version",
        "show_config": "show running-config",
        "save_command": "copy running-config startup-config",
        "config_mode": True,
        "commit_commands": [],
    },
    "ruijie_os": {
        "label": "锐捷 RGOS",
        "netmiko": "ruijie_os",
        "default_port": 22,
        "protocols": ["ssh", "telnet"],
        "show_version": "show version",
        "show_config": "show running-config",
        "save_command": "write",
        "config_mode": True,
        "commit_commands": [],
    },
    "zte_zxros": {
        "label": "中兴 ZXROS",
        "netmiko": "zte_zxros",
        "default_port": 22,
        "protocols": ["ssh", "telnet"],
        "show_version": "show version",
        "show_config": "show running-config",
        "save_command": "write",
        "config_mode": True,
        "commit_commands": [],
    },
    "juniper_junos": {
        "label": "Juniper Junos",
        "netmiko": "juniper_junos",
        "default_port": 22,
        "protocols": ["ssh", "telnet"],
        "show_version": "show version",
        "show_config": "show configuration | display set",
        "save_command": "",
        "config_mode": True,
        "commit_commands": ["commit"],
    },
    "mock": {
        "label": "模拟设备（测试）",
        "netmiko": None,
        "default_port": 22,
        "protocols": ["ssh"],
        "show_version": "show version",
        "show_config": "show running-config",
        "save_command": "",
        "config_mode": True,
        "commit_commands": [],
    },
}


# 业务工单网络设备仅保存“品牌型号”文本，按常见品牌关键字 / 型号前缀识别实际厂商
_BRAND_VENDOR_ALIASES: dict[str, str] = {
    "huawei": "huawei_vrp",
    "huawei_vrp": "huawei_vrp",
    "huawei_vrpv8": "huawei_vrp",
    "huawei_smartax": "huawei_vrp",
    "hp_comware": "h3c_comware",
    "h3c_comware": "h3c_comware",
    "cisco_ios": "cisco_ios",
    "cisco_xe": "cisco_ios",
    "cisco_nxos": "cisco_nxos",
    "ruijie_os": "ruijie_os",
    "zte_zxros": "zte_zxros",
    "juniper_junos": "juniper_junos",
}

_BRAND_VENDOR_KEYWORDS: list[tuple[str, tuple[str, ...]]] = [
    ("huawei_vrp", ("huawei", "华为", "cloudengine", "yunshan")),
    ("h3c_comware", ("h3c", "华三", "新华三", "comware", "hp_comware")),
    ("ruijie_os", ("ruijie", "锐捷", "rgos", "rg-")),
    ("zte_zxros", ("zte", "中兴", "zxros", "zxr10", "zxr")),
    ("juniper_junos", ("juniper", "瞻博", "junos")),
    ("cisco_nxos", ("cisco nx", "nx-os", "nxos", "nexus")),
    ("cisco_ios", ("cisco", "思科", "catalyst")),
]


def get_vendor_meta(vendor: str) -> dict[str, Any]:
    meta = VENDORS.get(vendor)
    if not meta:
        raise DriverError(f"不支持的厂商类型: {vendor}")
    return meta


def get_netmiko_type(vendor: str, protocol: str = "ssh") -> str:
    """按项目厂商代码与协议返回 Netmiko device_type（Telnet 自动追加 _telnet）。"""
    meta = get_vendor_meta(vendor)
    netmiko_type = meta.get("netmiko")
    if not netmiko_type:
        raise DriverError(f"厂商 {vendor} 未配置 Netmiko 驱动")
    if (protocol or "ssh").lower() == "telnet":
        return f"{netmiko_type}_telnet"
    return netmiko_type


def resolve_brand_vendor(brand_model: str) -> str | None:
    """从业务工单设备的品牌型号文本识别项目厂商代码，无法识别时返回 None。"""
    text = (brand_model or "").strip().lower()
    if not text:
        return None
    compact = re.sub(r"\s+", "", text)
    for suffix in ("_telnet", "_ssh"):
        if compact.endswith(suffix):
            compact = compact[: -len(suffix)]
    direct = _BRAND_VENDOR_ALIASES.get(text) or _BRAND_VENDOR_ALIASES.get(compact)
    if direct:
        return direct
    for code, keywords in _BRAND_VENDOR_KEYWORDS:
        if any(keyword in text or keyword in compact for keyword in keywords):
            return code
    # 无品牌前缀时按常见且不易混淆的型号前缀兜底；
    # 华为 / 华三都使用 S 开头型号（如 S5735 / S5130），不在此猜测，要求填写完整品牌型号
    if re.match(r"^n[3579]k", compact):
        return "cisco_nxos"
    if compact.startswith(("ws-c", "c9", "isr", "asr")):
        return "cisco_ios"
    if re.match(r"^(?:ex|mx|qfx|srx|ptx|acx|nfx|vmx)\d", compact):
        return "juniper_junos"
    if compact.startswith(("msr", "secpath")):
        return "h3c_comware"
    # 华为 S 系列常见型号段（S2700/S3700/S5700/S6700/S7700/S9700/S12700 等）
    if re.match(r"^(?:ar|ne|usg)\d|^s(?:27|37|57|67|77|87|97|127)", compact):
        return "huawei_vrp"
    if compact.startswith("zxr"):
        return "zte_zxros"
    return None


def get_brand_netmiko_type(brand_model: str, protocol: str = "ssh") -> str:
    """业务工单网络设备按实际品牌型号解析并返回 Netmiko device_type。"""
    vendor = resolve_brand_vendor(brand_model)
    if not vendor:
        raise DriverError(
            f"无法根据品牌型号“{brand_model or '-'}”识别设备厂商，"
            "请填写完整品牌型号（如：华为 S5735、H3C S5130、锐捷 RG-S5760、"
            "思科 IOS、中兴 ZXR10、Juniper EX4300）"
        )
    return get_netmiko_type(vendor, protocol)


def mock_enabled() -> bool:
    return bool(get_settings().enable_mock_driver)


def vendor_list() -> list[dict[str, Any]]:
    return [
        {
            "code": code,
            "label": meta["label"],
            "default_port": meta["default_port"],
            "protocols": meta["protocols"],
            "show_config": meta["show_config"],
            "save_command": meta["save_command"] or "-",
        }
        for code, meta in VENDORS.items()
        if code != "mock" or mock_enabled()
    ]


def create_driver(
    device: Device,
    settings: Settings | None = None,
) -> BaseDriver:
    settings = settings or get_settings()
    if device.vendor == "mock":
        from app.drivers.mock import MockDriver

        return MockDriver(device, settings)
    from app.drivers.netmiko_driver import NetmikoDriver

    return NetmikoDriver(device, settings)
