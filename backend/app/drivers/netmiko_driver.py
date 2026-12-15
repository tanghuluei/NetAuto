from app.core.crypto import decrypt_value
from app.drivers.base import BaseDriver, DriverError
from app.drivers.registry import get_vendor_meta
from app.drivers.ssh_compat import enable_legacy_ssh_algorithms


class NetmikoDriver(BaseDriver):
    """基于 Netmiko 的通用 SSH/Telnet 驱动。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.conn = None

    def _connection_params(self) -> dict:
        meta = get_vendor_meta(self.device.vendor)
        netmiko_type = meta["netmiko"]
        if not netmiko_type:
            raise DriverError(f"厂商 {self.device.vendor} 未配置 Netmiko 驱动")
        if not self.device.username or not self.device.password_enc:
            raise DriverError("设备未配置登录账号或密码，无法建立连接")
        if self.device.protocol == "telnet":
            netmiko_type = netmiko_type + "_telnet"
        return {
            "device_type": netmiko_type,
            "host": self.device.host,
            "port": self.device.port,
            "username": self.device.username,
            "password": decrypt_value(self.device.password_enc),
            "secret": decrypt_value(self.device.enable_password_enc),
            "timeout": self.settings.device_connect_timeout,
            "conn_timeout": self.settings.device_connect_timeout,
            "fast_cli": False,
            "global_delay_factor": 0.2,
        }

    def connect(self) -> None:
        try:
            from netmiko import ConnectHandler
        except ImportError as exc:  # pragma: no cover
            raise DriverError("未安装 netmiko，请先执行 pip install netmiko") from exc

        params = self._connection_params()
        # 老设备只支持 SHA-1 KEX / ssh-rsa，paramiko 新版本默认关闭，按配置补回
        if self.settings.ssh_legacy_algorithms:
            enable_legacy_ssh_algorithms()
        try:
            self.conn = ConnectHandler(**params)
            secret = params.get("secret")
            if secret:
                try:
                    self.conn.enable()
                except Exception:
                    pass
        except DriverError:
            raise
        except Exception as exc:
            raise DriverError(f"连接 {self.device.host} 失败: {exc}") from exc

    def disconnect(self) -> None:
        if self.conn is not None:
            try:
                self.conn.disconnect()
            except Exception:
                pass
            self.conn = None

    def send_command(self, command: str, timeout: int | None = None) -> str:
        if not self.conn:
            raise DriverError("设备尚未连接")
        return self.conn.send_command(
            command, read_timeout=timeout or self.settings.command_timeout
        )

    def get_config(self) -> str:
        meta = get_vendor_meta(self.device.vendor)
        return self.send_command(meta["show_config"], timeout=self.settings.config_timeout)

    def send_config(self, config_text: str) -> str:
        if not self.conn:
            raise DriverError("设备尚未连接")
        commands = [
            line.rstrip()
            for line in config_text.splitlines()
            if line.strip() and not line.strip().startswith(("!", "#"))
        ]
        if not commands:
            return "没有可下发的配置行"
        meta = get_vendor_meta(self.device.vendor)
        if not meta["config_mode"]:
            return self.conn.send_config_set(
                commands, cmd_verify=False, read_timeout=self.settings.config_timeout
            )
        output = self.conn.config_mode()
        try:
            output += self.conn.send_config_set(
                commands,
                enter_config_mode=False,
                exit_config_mode=False,
                cmd_verify=False,
                read_timeout=self.settings.config_timeout,
            )
            for commit_cmd in meta["commit_commands"]:
                output += self.conn.send_command_timing(
                    commit_cmd, read_timeout=self.settings.config_timeout
                )
        finally:
            try:
                self.conn.exit_config_mode()
            except Exception:
                pass
        return output

    def save_config(self) -> str:
        meta = get_vendor_meta(self.device.vendor)
        command = meta["save_command"]
        if not command:
            return ""
        output = self.conn.send_command_timing(
            command, read_timeout=self.settings.command_timeout
        )
        lowered = output.lower()
        if any(token in lowered for token in ("[y/n]", "(y/n)", "are you sure", "continue?")):
            output += self.conn.send_command_timing("y", read_timeout=self.settings.command_timeout)
        return output
