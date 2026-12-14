from abc import ABC, abstractmethod

from app.core.config import Settings, get_settings
from app.models import Device


class DriverError(Exception):
    """设备交互异常。"""


class BaseDriver(ABC):
    def __init__(
        self,
        device: Device,
        settings: Settings | None = None,
    ) -> None:
        self.device = device
        self.settings = settings or get_settings()

    @abstractmethod
    def connect(self) -> None: ...

    @abstractmethod
    def disconnect(self) -> None: ...

    @abstractmethod
    def send_command(self, command: str, timeout: int | None = None) -> str: ...

    @abstractmethod
    def send_config(self, config_text: str) -> str: ...

    @abstractmethod
    def save_config(self) -> str: ...

    @abstractmethod
    def get_config(self) -> str: ...

    def restore_config(self, config_text: str) -> str:
        """尽力恢复配置。不同厂商语义不同，生产环境建议走厂商专用 replace。"""
        return self.send_config(config_text)
