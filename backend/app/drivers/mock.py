import time

from app.drivers.base import BaseDriver

_STORE: dict[str, str] = {}


class MockDriver(BaseDriver):
    """内存模拟设备，仅用于本地测试和冒烟测试。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.connected = False

    def _default_config(self) -> str:
        host = self.device.host
        return (
            f"! Mock device {self.device.name} ({host})\n"
            "hostname " + self.device.name + "\n"
            "!\n"
            "interface GigabitEthernet0/1\n"
            " description uplink\n"
            "!\n"
            "snmp-server community public RO\n"
            "!\n"
            "end\n"
        )

    def connect(self) -> None:
        self.connected = True
        time.sleep(0.05)

    def disconnect(self) -> None:
        self.connected = False

    def send_command(self, command: str, timeout: int | None = None) -> str:
        if not self.connected:
            raise RuntimeError("mock device not connected")
        cmd = command.lower()
        if "version" in cmd:
            return (
                f"MockOS Software, Version 1.0.0\n"
                f"Device: {self.device.name}\n"
                f"Uptime: 10 days, 3 hours\n"
                f"Model: {self.device.model or 'MOCK-48T'}\n"
            )
        if "interface" in cmd and "brief" in cmd:
            return "Interface     Status  Protocol\nGi0/1         up      up\nGi0/2         down    down\n"
        if "current-configuration" in cmd or "running-config" in cmd or "full-configuration" in cmd:
            return self.get_config()
        # 模拟配置类命令写入设备配置（批量下发与手工执行统一走 send_command）
        current = self.get_config()
        if not current.endswith("\n"):
            current += "\n"
        _STORE[self.device.host] = current + command + "\n"
        time.sleep(0.01)
        return f"% mock output for: {command}\n"

    def get_config(self) -> str:
        return _STORE.get(self.device.host) or self._default_config()

    def send_config(self, config_text: str, stop_on_error: bool = True) -> str:
        if not self.connected:
            raise RuntimeError("mock device not connected")
        current = self.get_config()
        if not current.endswith("\n"):
            current += "\n"
        _STORE[self.device.host] = current + config_text + "\n!\nend\n"
        time.sleep(0.1)
        return "配置已下发到模拟设备"

    def save_config(self) -> str:
        return "模拟设备配置已保存"
