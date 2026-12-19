import re
from abc import ABC, abstractmethod

from app.core.config import Settings, get_settings
from app.models import Device


class DriverError(Exception):
    """设备交互异常。"""


# 常见网络设备命令报错特征。仅匹配设备返回文本，不匹配配置内容本身。
_COMMAND_ERROR_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(r"(Permission denied|Authorization failed)", re.IGNORECASE),
        "权限不足",
    ),
    (
        re.compile(
            r"%\s*(Invalid input|Incomplete command|Ambiguous command|"
            r"Unknown command|Error)",
            re.IGNORECASE,
        ),
        "命令解析失败",
    ),
    (re.compile(r"^\s*Error\s*:", re.IGNORECASE), "设备返回错误"),
    (
        re.compile(
            r"(Unrecognized command|Wrong parameter|Invalid input|"
            r"Incomplete command|Ambiguous command|Unknown command|syntax error)",
            re.IGNORECASE,
        ),
        "命令解析失败",
    ),
]


def detect_command_error(output: str) -> str | None:
    """识别设备命令输出中的常见报错，返回可读原因；未命中返回 None。"""
    for line in (output or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        for pattern, reason in _COMMAND_ERROR_PATTERNS:
            if pattern.search(stripped):
                return f"{reason}：{stripped}"
    return None


class ConfigCommandError(DriverError):
    """配置命令返回报错时抛出，用于中断该设备后续命令并标记失败。"""

    def __init__(
        self,
        *,
        index: int,
        total: int,
        command: str,
        detail: str,
        output: str,
        stopped: bool,
        error_count: int = 1,
    ) -> None:
        action = "已停止后续命令" if stopped else "已按设置继续执行后续命令"
        summary = f"；共 {error_count} 条命令报错" if error_count > 1 else ""
        super().__init__(
            f"第 {index}/{total} 条命令报错（{detail}）{summary}，{action}：{command}\n"
            f"{(output or '').strip()}"
        )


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
    def send_config(self, config_text: str, stop_on_error: bool = True) -> str: ...

    @abstractmethod
    def save_config(self) -> str: ...

    def save_config_official(self) -> str:
        """使用 Netmiko 官方保存方法（自动处理厂商确认交互）；非 Netmiko 驱动退回普通保存。"""
        return self.save_config()

    @abstractmethod
    def get_config(self) -> str: ...

    def restore_config(self, config_text: str) -> str:
        """尽力恢复配置。不同厂商语义不同，生产环境建议走厂商专用 replace。"""
        return self.send_config(config_text)
