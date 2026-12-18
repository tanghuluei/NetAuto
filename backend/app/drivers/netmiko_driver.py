from app.core.crypto import decrypt_value
from app.drivers.base import (
    BaseDriver,
    ConfigCommandError,
    DriverError,
    detect_command_error,
)
from app.drivers.registry import get_netmiko_type, get_vendor_meta
from app.drivers.ssh_compat import enable_legacy_ssh_algorithms


class NetmikoDriver(BaseDriver):
    """基于 Netmiko 的通用 SSH/Telnet 驱动。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.conn = None

    def _connection_params(self) -> dict:
        netmiko_type = get_netmiko_type(
            self.device.vendor, self.device.protocol or "ssh"
        )
        if not self.device.username or not self.device.password_enc:
            raise DriverError("设备未配置登录账号或密码，无法建立连接")
        protocol = (self.device.protocol or "ssh").lower()
        connect_timeout = (
            self.settings.telnet_connect_timeout
            if protocol == "telnet"
            else self.settings.ssh_connect_timeout
        )
        return {
            "device_type": netmiko_type,
            "host": self.device.host,
            "port": self.device.port,
            "username": self.device.username,
            "password": decrypt_value(self.device.password_enc),
            "secret": decrypt_value(self.device.enable_password_enc),
            "timeout": connect_timeout,
            "conn_timeout": connect_timeout,
            "fast_cli": False,
            "global_delay_factor": 0.2,
        }

    def connect(self) -> None:
        try:
            from netmiko import ConnectHandler
        except ImportError as exc:  # pragma: no cover
            raise DriverError("未安装 netmiko，请先执行 pip install netmiko") from exc

        params = self._connection_params()
        # 老设备只支持 SHA-1 KEX / ssh-rsa，paramiko 新版本默认关闭，连接前自动补回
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

    def send_config(self, config_text: str, stop_on_error: bool = True) -> str:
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
        config_mode = bool(meta["config_mode"])
        output = ""
        errors: list[tuple[int, str, str, str]] = []
        total = len(commands)
        if config_mode:
            output += self.conn.config_mode()
        try:
            # 逐条下发并检查输出：失败即停只影响本设备剩余命令，不跳过其他设备
            for index, command in enumerate(commands, start=1):
                if config_mode:
                    chunk = self.conn.send_config_set(
                        [command],
                        enter_config_mode=False,
                        exit_config_mode=False,
                        cmd_verify=False,
                        read_timeout=self.settings.config_timeout,
                    ) or ""
                else:
                    # 不支持显式 config_mode 的厂商逐条发送，保持配置上下文
                    chunk = self.conn.send_command_timing(
                        command, read_timeout=self.settings.config_timeout
                    ) or ""
                output += chunk
                detail = detect_command_error(chunk)
                if detail:
                    errors.append((index, command, detail, chunk))
                    if stop_on_error:
                        break
            # 命令报错且失败即停时不再执行提交，避免把半截配置提交生效
            if not (stop_on_error and errors):
                for commit_cmd in meta["commit_commands"]:
                    chunk = self.conn.send_command_timing(
                        commit_cmd, read_timeout=self.settings.config_timeout
                    ) or ""
                    output += chunk
                    detail = detect_command_error(chunk)
                    if detail:
                        raise DriverError(
                            f"提交命令执行报错（{detail}）：{commit_cmd}\n{chunk.strip()}"
                        )
        finally:
            if config_mode:
                try:
                    self.conn.exit_config_mode()
                except Exception:
                    pass
        if errors:
            first = errors[0]
            raise ConfigCommandError(
                index=first[0],
                total=total,
                command=first[1],
                detail=first[2],
                output=first[3],
                stopped=stop_on_error,
                error_count=len(errors),
            )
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
