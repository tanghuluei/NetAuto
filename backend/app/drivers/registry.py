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
    "fortinet": {
        "label": "Fortinet FortiOS",
        "netmiko": "fortinet",
        "default_port": 22,
        "protocols": ["ssh", "telnet"],
        "show_version": "get system status",
        "show_config": "show full-configuration",
        "save_command": "",
        "config_mode": False,
        "commit_commands": [],
    },
    "paloalto_panos": {
        "label": "Palo Alto PAN-OS",
        "netmiko": "paloalto_panos",
        "default_port": 22,
        "protocols": ["ssh"],
        "show_version": "show system info",
        "show_config": "show config running",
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


def get_vendor_meta(vendor: str) -> dict[str, Any]:
    meta = VENDORS.get(vendor)
    if not meta:
        raise DriverError(f"不支持的厂商类型: {vendor}")
    return meta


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
