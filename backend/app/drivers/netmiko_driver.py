import re

from app.core.crypto import decrypt_value
from app.drivers.base import (
    BaseDriver,
    ConfigCommandError,
    DriverError,
    detect_command_error,
)
from app.drivers.registry import get_netmiko_type, get_vendor_meta
from app.drivers.ssh_compat import enable_legacy_ssh_algorithms

# 修改主机名的命令：执行后提示符会变化，需要重新识别 base_prompt
_HOSTNAME_COMMAND_PATTERN = re.compile(
    r"^\s*(?:(?:no|undo)\s+)?(?:hostname|sysname|switchname)(?:\s|$)",
    re.IGNORECASE,
)
# 保存配置时设备可能出现的确认提示（确认后还需要再等提示符）
_CONFIRM_PROMPT_PATTERN = (
    r"\[y/n\]|\(y/n\)|\[yes/no\]|\(yes/no\)|destination filename"
)
# 主机名变更后提示符已变化，不依赖厂商类型统一匹配常见提示符结尾
_GENERIC_PROMPT_SUFFIX = r"[>#$\]]"
# 可能触发交互确认（如保存配置 y/n）的命令，命中确认提示即返回给上层继续应答
_INTERACTIVE_COMMAND_PATTERN = re.compile(
    r"^\s*(?:save|sa|write|wr|copy|delete|del|remove|format|reset|reboot|reload)(?:\s|$)",
    re.IGNORECASE,
)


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

    def _prompt_suffix(self) -> str:
        """按实际厂商返回提示符结尾字符（兼容 Telnet 的 _telnet 设备类型后缀）。"""
        dtype = (getattr(self.conn, "device_type", "") or "").replace("_telnet", "")
        if dtype in (
            "cisco_ios",
            "cisco_xe",
            "cisco_nxos",
            "ruijie_os",
            "zte_zxros",
            "juniper_junos",
        ):
            return r"[>#]"
        if dtype in ("huawei", "hp_comware"):
            return r"[>\]]"
        # 兜底：Linux 等平台常见的 > # $ ] 提示符
        return _GENERIC_PROMPT_SUFFIX

    def _prompt_pattern(self) -> str:
        """匹配当前提示符的正则：base_prompt + 提示符结尾，兼容多级配置视图后缀。

        不加行首锚点：华为/华三的 base_prompt 已去掉 < [ 前缀，且视图提示符可能带 [*、[~ 等标记。
        """
        base = re.escape((getattr(self.conn, "base_prompt", "") or "").strip())
        suffix = self._prompt_suffix()
        if not base:
            return rf"(?im:^[^\r\n]*{suffix}[ \t]*$)"
        return rf"(?im:{base}.*{suffix}[ \t]*$)"

    def _generic_prompt_pattern(self) -> str:
        """不依赖 base_prompt 的宽松提示符匹配，用于修改主机名后提示符已变化的场景。

        不区分厂商类型，统一匹配行尾为 >、#、]、$ 的提示符，避免切换主机名后
        因提示符结尾与厂商规则不一致而匹配不到。
        """
        return rf"(?im:^[^\r\n]*{_GENERIC_PROMPT_SUFFIX}[ \t]*$)"

    @staticmethod
    def _extract_prompt_base(output: str) -> str:
        """从命令输出末尾提示符提取主机名前缀，作为新的 base_prompt。"""
        for line in reversed(output.replace("\r", "\n").splitlines()):
            # 去掉 ANSI 转义序列与行尾空白后再判断提示符
            clean = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", line).strip()
            if not clean:
                continue
            match = re.match(
                rf"^(.*?)(?:{_GENERIC_PROMPT_SUFFIX})[ \t]*$", clean
            )
            if not match:
                continue
            base = match.group(1).strip()
            # 华为/华三提示符形如 [Huawei]、[~Huawei]、[*Huawei] 或 <Huawei>
            base = re.sub(r"^[\[<{]+", "", base)
            base = re.sub(r"^[~*]+", "", base)
            # Cisco/NX-OS/锐捷/中兴等配置视图提示符形如 R2(config)#，去掉视图后缀
            base = re.sub(r"\([^()]*\)$", "", base).strip()
            if base:
                return base
        return ""

    def _refresh_base_prompt(self, output: str = "") -> None:
        """提示符变化后按实际提示符刷新 base_prompt，后续命令继续按新提示符匹配。

        不在配置模式调用 Netmiko set_base_prompt()：Cisco 等设备会把 R2(config)#
        记成 R2(config)，后续进入子视图或退出配置模式后无法匹配提示符。
        """
        base = self._extract_prompt_base(output)
        if base:
            self.conn.base_prompt = base
            return
        try:
            # 兜底：输出中未解析到提示符时，主动读取一次当前提示符
            prompt = self.conn.find_prompt(pattern=self._generic_prompt_pattern())
            base = self._extract_prompt_base(prompt + "\\n")
            if base:
                self.conn.base_prompt = base
        except Exception:
            # 刷新失败时保留旧值，后续命令由提示符匹配超时兜底报错
            pass

    def _send(
        self,
        command: str,
        timeout: int,
        *,
        expect_string: str | None = None,
        cmd_verify: bool = False,
        strip_prompt: bool = False,
        strip_command: bool = False,
    ) -> str:
        """统一命令下发：以提示符正则判断命令结束，匹配不到时转为可读超时错误。"""
        if not self.conn:
            raise DriverError("设备尚未连接")
        from netmiko.exceptions import ReadTimeout

        is_hostname_change = bool(_HOSTNAME_COMMAND_PATTERN.match(command))
        if expect_string:
            pattern = expect_string
        elif is_hostname_change:
            # 主机名变更后提示符随之变化，用不依赖 base_prompt 的宽松提示符收尾
            pattern = self._generic_prompt_pattern()
        elif _INTERACTIVE_COMMAND_PATTERN.match(command):
            # 保存等命令可能停在 y/n 等确认提示；命中确认提示即返回，由上层继续下发应答
            pattern = rf"(?i:{_CONFIRM_PROMPT_PATTERN})|{self._prompt_pattern()}"
        else:
            pattern = self._prompt_pattern()
        # 主机名命令需要保留原始提示符行用于刷新 base_prompt，刷新后再按调用方要求剥离
        need_raw_output = is_hostname_change and (strip_prompt or strip_command)
        send_strip_prompt = False if need_raw_output else strip_prompt
        send_strip_command = False if need_raw_output else strip_command
        try:
            output = self.conn.send_command(
                command,
                expect_string=pattern,
                read_timeout=timeout,
                cmd_verify=cmd_verify,
                strip_prompt=send_strip_prompt,
                strip_command=send_strip_command,
            ) or ""
        except ReadTimeout as exc:
            raise DriverError(
                f"命令执行超时（{timeout} 秒，未识别到设备提示符）：{command}"
            ) from exc
        if is_hostname_change:
            self._refresh_base_prompt(output)
            if need_raw_output:
                sanitize = getattr(self.conn, "_sanitize_output", None)
                if sanitize:
                    output = sanitize(
                        output,
                        strip_command=strip_command,
                        command_string=command,
                        strip_prompt=strip_prompt,
                    )
        return output

    def send_command(self, command: str, timeout: int | None = None) -> str:
        # 查看类命令保持剥离提示符与命令回显，输出供业务解析
        return self._send(
            command,
            timeout or self.settings.command_timeout,
            cmd_verify=True,
            strip_prompt=True,
            strip_command=True,
        )

    def get_config(self) -> str:
        meta = get_vendor_meta(self.device.vendor)
        return self.send_command(meta["show_config"], timeout=self.settings.command_timeout)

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
                chunk = self._send(command, self.settings.command_timeout)
                output += chunk
                detail = detect_command_error(chunk)
                if detail:
                    errors.append((index, command, detail, chunk))
                    if stop_on_error:
                        break
            # 命令报错且失败即停时不再执行提交，避免把半截配置提交生效
            if not (stop_on_error and errors):
                for commit_cmd in meta["commit_commands"]:
                    chunk = self._send(commit_cmd, self.settings.command_timeout)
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
        timeout = self.settings.command_timeout
        # 保存命令可能先弹出 y/n 或目标文件名确认，命中任一提示即先返回
        output = self._send(
            command,
            timeout,
            expect_string=rf"(?i:{_CONFIRM_PROMPT_PATTERN})|{self._prompt_pattern()}",
            cmd_verify=True,
            strip_prompt=False,
            strip_command=False,
        )
        lowered = output.lower()
        # 命中 y/n 等确认提示时不自动补发 y，仅返回当前输出
        if "destination filename" in lowered:
            # NX-OS copy 命令提示目标文件名，直接回车使用默认文件名
            output += self._send("", timeout, strip_prompt=False, strip_command=False)
        return output

    def save_config_official(self) -> str:
        """定时保存：使用 Netmiko 官方 save_config()，由 Netmiko 按厂商处理确认交互。"""
        if not self.conn:
            raise DriverError("设备尚未连接")
        meta = get_vendor_meta(self.device.vendor)
        if not meta["save_command"]:
            return ""
        from netmiko.exceptions import ReadTimeout

        try:
            return self.conn.save_config() or ""
        except ReadTimeout as exc:
            raise DriverError("保存配置超时，未识别到设备提示符") from exc
