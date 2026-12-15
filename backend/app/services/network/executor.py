"""业务工单下发执行器：命令渲染、SSH / Telnet 真实下发、DHCP PowerShell 保留下发。

从 network-mgmt-platform 移植，并按 NetAuto 架构调整：
- 网络设备/DHCP 登录密码使用 NetAuto 的 Fernet 加密字段（*_enc）
- 网络设备按 protocol 选择 SSH（paramiko）或 Telnet（原生 socket）执行
- 配置特权密码时，登录后先进入 enable 特权模式再下发命令
- 超时复用 NetAuto 系统配置：device.connect_timeout / device.command_timeout
- DHCP PowerShell 超时使用新增配置 network.dhcp_ps_timeout
- 下发日志写入 NetAuto 日志目录下的 network/deploy.log
"""

from __future__ import annotations

import datetime
import re
import shutil
import socket
import subprocess
import time
from typing import Any

from sqlalchemy.orm import Session

from app.core.crypto import decrypt_value
from app.drivers.ssh_compat import ensure_legacy_ssh_algorithms
from app.services.network import config as network_config
from app.services.network.deploy_log import write_deploy_log
from app.services.network.mac_utils import format_mac
from app.services.settings_service import get_runtime_settings

# 命令模板支持的变量（用于模板编辑提示）
TEMPLATE_VARIABLES = {
    "mac_whitelist": "{MAC} {IP} {申请人} {事由} {WIFI}",
    "ip_binding": "{SCOPE_ID} {IP} {MAC} {申请人} {事由}",
    "international": "{MAC} {申请人} {事由} {WIFI}",
}

MODULE_NAMES = {
    "mac_whitelist": "MAC白名单",
    "ip_binding": "IP-MAC绑定",
    "international": "国际网权限",
}


def render_template(template_content: str, variables: dict[str, Any]) -> str:
    result = template_content or ""
    for key, value in variables.items():
        result = result.replace("{" + key + "}", str(value if value is not None else ""))
    return result


def _clean_rendered(rendered: str) -> str:
    # 清理旧模板残留占位符与多余分隔符
    return rendered.replace("{有效期}", "").replace("--", "-").replace("~~", "~")


def match_templates(db: Session, module: str, command_type: str) -> list:
    """按 申请类型(模块) + 命令类型(deploy=下发/undo=撤销) 匹配命令模板。"""
    from app.models import CommandTemplate

    return (
        db.query(CommandTemplate)
        .filter(
            CommandTemplate.business_type == module,
            CommandTemplate.device_type == command_type,
        )
        .order_by(CommandTemplate.id)
        .all()
    )


def _mac_for_template(item, tpl) -> str:
    fmt = (getattr(tpl, "mac_format", "") or "").strip()
    return format_mac(item.mac_address, fmt) if fmt else item.mac_address


def _applicant_name(item) -> str:
    return (
        getattr(item, "applicant_name", "")
        or getattr(item, "user_name", "")
        or ""
    )


def _device_commands_for(item, device, templates, extra_vars: dict | None = None) -> list[dict]:
    """对单台设备渲染所有型号匹配的模板命令（模板 model 为空表示通用）。"""
    brand = (getattr(device, "brand_model", "") or "").strip()
    matched = [
        tpl
        for tpl in templates
        if not (getattr(tpl, "model", "") or "").strip() or tpl.model == brand
    ]
    commands: list[dict] = []
    for tpl in matched:
        variables = {
            "MAC": _mac_for_template(item, tpl),
            "IP": device.management_ip,
            "申请人": _applicant_name(item),
            "事由": getattr(item, "reason", "") or "",
        }
        variables.update(extra_vars or {})
        rendered = _clean_rendered(render_template(tpl.template_content, variables))
        commands.append({"template_name": tpl.name, "command": rendered})
    return commands


def _render_network_commands(item, module: str, target_devices, db: Session, command_type: str) -> list[dict]:
    templates = match_templates(db, module, command_type)
    if not templates:
        return []
    extra_vars = {"WIFI": getattr(item, "wifi_name", "") or ""}
    result: list[dict] = []
    for device in target_devices:
        device_commands = _device_commands_for(item, device, templates, extra_vars)
        if device_commands:
            result.append(
                {
                    "device_id": device.id,
                    "device_name": device.name,
                    "management_ip": device.management_ip,
                    "commands": device_commands,
                }
            )
    return result


def render_commands_for_mac(item, target_devices, db: Session, command_type: str = "deploy") -> list[dict]:
    return _render_network_commands(item, "mac_whitelist", target_devices, db, command_type)


def render_commands_for_intl(item, target_devices, db: Session, command_type: str = "deploy") -> list[dict]:
    return _render_network_commands(item, "international", target_devices, db, command_type)


def _dhcp_password(server) -> str:
    enc = getattr(server, "login_password_enc", "") or ""
    if not enc:
        return ""
    try:
        return decrypt_value(enc)
    except Exception:
        return ""


def _ps_escape(value: str) -> str:
    # 单引号字符串内需要双写单引号，避免密码中的引号破坏命令
    return (value or "").replace("'", "''")


def render_dhcp_commands(item, dhcp_server, template) -> list[dict]:
    """按单个命令模板渲染 DHCP 命令（模板 model 与服务器 model 的匹配由调用方完成）。"""
    server_ip = dhcp_server.ip_address if dhcp_server else "0.0.0.0"
    scope_id = getattr(item, "scope_id", None) or "0.0.0.0"
    variables = {
        "SERVER": server_ip,
        "SCOPE_ID": scope_id,
        "IP": item.ip_address,
        "MAC": _mac_for_template(item, template),
        "申请人": _applicant_name(item),
        "事由": item.reason or "",
    }
    rendered = _clean_rendered(render_template(template.template_content, variables))

    password = _dhcp_password(dhcp_server) if dhcp_server else ""
    has_cred = bool(getattr(dhcp_server, "login_user", "") and password)
    if has_cred:
        cred_template = (
            "$pwd = ConvertTo-SecureString '{password}' -AsPlainText -Force; "
            "$cred = New-Object System.Management.Automation.PSCredential('{user}', $pwd); "
            "$s = New-PSSession -ComputerName {server} -Credential $cred; "
            "Invoke-Command -Session $s -ScriptBlock {{ {cmd} }}; "
            "Remove-PSSession $s"
        )
        real_command = cred_template.format(
            password=_ps_escape(password),
            user=_ps_escape(dhcp_server.login_user),
            server=server_ip,
            cmd=rendered,
        )
        display_command = cred_template.format(
            password="******",
            user=dhcp_server.login_user,
            server=server_ip,
            cmd=rendered,
        )
        return [
            {
                "template_name": template.name,
                "command": display_command,
                "exec_command": real_command,
            }
        ]

    return [
        {
            "template_name": template.name,
            "command": rendered,
            "exec_command": rendered,
        }
    ]


def _shell_read_until_idle(channel, idle_seconds: float = 0.6, timeout: float = 20.0) -> str:
    """从交互式 shell 通道读取输出，直到无新数据（idle）或总超时。"""
    out = ""
    start = time.time()
    channel.settimeout(0.3)
    last_data = time.time()
    while time.time() - start < timeout:
        if channel.recv_ready():
            out += channel.recv(9999).decode("utf-8", errors="replace")
            last_data = time.time()
        elif time.time() - last_data >= idle_seconds:
            break
        else:
            time.sleep(0.05)
    return out


def _decrypt_password(device) -> str:
    enc = getattr(device, "login_password_enc", "") or ""
    if not enc:
        return ""
    return decrypt_value(enc)


def _decrypt_enable_password(device) -> str:
    enc = getattr(device, "enable_password_enc", "") or ""
    if not enc:
        return ""
    return decrypt_value(enc)


def _ssh_enter_enable(channel, device, timeout: int) -> str:
    """配置了特权密码时，登录后先进入 enable 模式；返回交互回显。"""
    if not getattr(device, "enable_password_enc", ""):
        return ""
    channel.send("enable\n")
    resp = _shell_read_until_idle(channel, timeout=timeout)
    if re.search(r"password\s*:", resp, re.I):
        channel.send(_decrypt_enable_password(device) + "\n")
        resp += _shell_read_until_idle(channel, timeout=timeout)
    return resp


def execute_ssh_command(
    device,
    command: str,
    operator: str = "",
    module: str = "",
    connect_timeout: int = 10,
    command_timeout: int = 30,
) -> dict:
    """通过 paramiko 交互式 shell 在设备上逐行执行命令。"""
    device_label = (
        f"{getattr(device, 'name', '?')}"
        f"({getattr(device, 'management_ip', '?')}:{getattr(device, 'ssh_port', 22)})"
    )
    timestamp = datetime.datetime.now(datetime.timezone.utc).isoformat()

    try:
        import paramiko

        # 业务工单直接使用 paramiko，老固件设备需要先补回 SHA-1 KEX / ssh-rsa
        ensure_legacy_ssh_algorithms()
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        client.connect(
            hostname=device.management_ip,
            port=device.ssh_port,
            username=device.login_user,
            password=_decrypt_password(device),
            timeout=connect_timeout,
            allow_agent=False,
            look_for_keys=False,
        )
        channel = client.invoke_shell(width=511, height=200)
        time.sleep(0.4)
        if channel.recv_ready():
            channel.recv(9999)  # 吞掉登录 banner / 提示符

        outputs: list[str] = []
        enable_output = _ssh_enter_enable(channel, device, command_timeout)
        if enable_output.strip():
            outputs.append(f"$ enable\n{enable_output.strip()}")
        status = "success"
        fail_detail = ""
        lines = [line.strip() for line in command.splitlines() if line.strip()]
        for idx, line in enumerate(lines, start=1):
            channel.send(line + "\n")
            resp = _shell_read_until_idle(channel, timeout=command_timeout)
            resp_clean = resp.strip()
            outputs.append(f"$ {line}\n{resp_clean}")
            lower = resp_clean.lower()
            if "invalid" in lower or "% error" in lower or "syntax error" in lower:
                status = "failed"
                err_lines = [
                    l.strip()
                    for l in resp_clean.splitlines()
                    if ("invalid" in l.lower() or "% error" in l.lower() or "syntax error" in l.lower())
                ]
                fail_detail = (
                    f"失败详情: 第{idx}条命令 '{line}' 执行异常; "
                    f"设备回显: {' / '.join(err_lines[:3]) if err_lines else resp_clean[-200:] or '(无回显)'}"
                )

        try:
            channel.close()
        except Exception:
            pass
        client.close()

        message = "\n".join(outputs).strip()[:1500] if outputs else "执行成功"
        if not message:
            message = "执行成功(无回显)"
        if status == "failed" and fail_detail:
            message = f"{message}\n{fail_detail}"
    except Exception as exc:
        status = "failed"
        exc_type = type(exc).__name__
        hint = ""
        if exc_type == "IncompatiblePeer":
            # 老固件设备只支持 SHA-1 系列算法，算法未生效时给出明确指引
            hint = "；设备只支持旧版 SSH 算法，请确认系统设置『设备连接 → 兼容旧设备 SSH 算法』已开启"
        message = (
            f"SSH连接失败({exc_type}): {exc}。"
            f"排查建议: 确认设备管理IP({getattr(device, 'management_ip', '?')})与SSH端口"
            f"({getattr(device, 'ssh_port', 22)})可达、账号密码正确、设备已开启SSH服务{hint}。"
        )

    write_deploy_log(
        module or "ssh",
        getattr(device, "id", "-"),
        operator,
        device_label,
        status,
        command,
        message,
    )
    return {
        "device_id": getattr(device, "id", None),
        "device_name": getattr(device, "name", "?"),
        "status": status,
        "message": message,
        "timestamp": timestamp,
    }


def get_deploy_timeouts(db: Session) -> dict[str, int]:
    runtime = get_runtime_settings(db)
    return {
        "connect_timeout": int(runtime.device_connect_timeout),
        "command_timeout": int(runtime.command_timeout),
        "ps_timeout": network_config.dhcp_ps_timeout(db),
    }


def _no_command_result(module: str, item, target_devices, db: Session, command_type: str, operator: str) -> list[dict]:
    action = "下发" if command_type == "deploy" else "撤销"
    module_name = MODULE_NAMES.get(module, module)
    templates = match_templates(db, module, command_type)
    if not templates:
        msg = (
            f"未匹配到{action}类命令模板: 请在命令模板中配置 申请类型={module_name} "
            f"且 命令类型={action} 的模板"
        )
    elif not target_devices:
        msg = f"未匹配到可下发的设备, 请检查设备的楼栋/位置与业务类型配置"
    else:
        model_set = {t.model for t in templates if (t.model or "").strip()}
        brand_set = {getattr(d, "brand_model", "") for d in target_devices}
        msg = (
            f"命令模板设备型号({', '.join(sorted(model_set)) or '-'})与匹配设备型号"
            f"({', '.join(sorted(b for b in brand_set if b)) or '-'})不一致, 未匹配到可执行命令。"
            f"请核对命令模板的'设备型号'与设备清单的'品牌型号'"
        )
    write_deploy_log(module, getattr(item, "id", "-"), operator, "-", "failed", "", msg)
    return [
        {
            "device_id": None,
            "device_name": "-",
            "status": "failed",
            "message": msg,
            "template_name": "-",
            "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        }
    ]



# ------------------------------------------------------------------ Telnet ----

TELNET_IAC = 255
TELNET_DONT = 254
TELNET_DO = 253
TELNET_WONT = 252
TELNET_WILL = 251
TELNET_SB = 250
TELNET_SE = 240

_TELNET_LOGIN_PROMPTS = (r"login\s*:", r"username\s*:", r"user\s*name\s*:", r"用户名\s*[:：]")
_TELNET_PASSWORD_PROMPTS = (r"password\s*:", r"passwd\s*:", r"密码\s*[:：]")
_TELNET_PROMPT = (r"(?m)[>#\$]\s*$",)
_DEVICE_ERROR_PATTERN = re.compile(
    r"(invalid|%\s*error|syntax error|unrecognized|incomplete command|incorrect|access denied|authentication failed)",
    re.I,
)


class _TelnetSession:
    """最小化的 Telnet 会话：处理 IAC 协商、按提示符读取、按行发送命令。"""

    def __init__(self, host: str, port: int, timeout: int) -> None:
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.settimeout(0.3)
        # 跨多次 recv 被截断的 IAC 控制序列
        self._pending = b""

    def _parse(self, chunk: bytes) -> str:
        data = self._pending + chunk
        self._pending = b""
        out = bytearray()
        index = 0
        while index < len(data):
            byte = data[index]
            if byte != TELNET_IAC:
                out.append(byte)
                index += 1
                continue
            if index + 1 >= len(data):
                self._pending = data[index:]
                break
            command = data[index + 1]
            if command == TELNET_IAC:
                out.append(TELNET_IAC)
                index += 2
            elif command in (TELNET_DO, TELNET_DONT, TELNET_WILL, TELNET_WONT):
                if index + 2 >= len(data):
                    self._pending = data[index:]
                    break
                option = data[index + 2]
                # 婉拒所有选项，保持纯文本通道；对端 WILL 时回 DONT
                if command == TELNET_DO:
                    self.sock.sendall(bytes([TELNET_IAC, TELNET_WONT, option]))
                elif command == TELNET_WILL:
                    self.sock.sendall(bytes([TELNET_IAC, TELNET_DONT, option]))
                index += 3
            elif command == TELNET_SB:
                end = data.find(bytes([TELNET_IAC, TELNET_SE]), index + 2)
                if end == -1:
                    self._pending = data[index:]
                    break
                index = end + 2
            else:
                index += 2
        return out.decode("utf-8", errors="replace")

    def read(self, timeout: float, idle: float = 0.8) -> str:
        """读取到超时或连续 idle 秒无新数据为止。"""
        deadline = time.time() + timeout
        last_data = time.time()
        text = ""
        while time.time() < deadline:
            try:
                chunk = self.sock.recv(4096)
            except socket.timeout:
                if text and time.time() - last_data >= idle:
                    break
                # 短暂让出 CPU，避免等待提示符时空转
                time.sleep(0.02)
                continue
            if not chunk:
                break
            text += self._parse(chunk)
            last_data = time.time()
        return text

    def read_until(self, patterns: tuple[str, ...], timeout: float) -> str:
        deadline = time.time() + timeout
        text = ""
        while time.time() < deadline:
            text += self.read(min(0.4, max(0.05, deadline - time.time())), idle=0.25)
            if any(re.search(pattern, text, re.I | re.M) for pattern in patterns):
                break
        return text

    def send(self, line: str) -> None:
        self.sock.sendall((line + "\r\n").encode("utf-8", errors="replace"))

    def close(self) -> None:
        try:
            self.sock.close()
        except Exception:
            pass


def _telnet_login(session: _TelnetSession, device, timeout: int) -> str:
    """处理 Telnet 登录提示；账号/密码未配置但设备要求时给出明确错误。"""
    user = getattr(device, "login_user", "") or ""
    password = _decrypt_password(device)
    text = session.read_until(
        _TELNET_LOGIN_PROMPTS + _TELNET_PASSWORD_PROMPTS + _TELNET_PROMPT,
        timeout,
    )
    if any(re.search(pattern, text, re.I) for pattern in _TELNET_LOGIN_PROMPTS):
        if not user:
            raise RuntimeError("设备要求登录账号，但设备清单未配置登录账号")
        session.send(user)
        text = session.read_until(_TELNET_PASSWORD_PROMPTS + _TELNET_PROMPT, timeout)
    if any(re.search(pattern, text, re.I) for pattern in _TELNET_PASSWORD_PROMPTS):
        if not password:
            raise RuntimeError("设备要求登录密码，但设备清单未配置登录密码")
        session.send(password)
        text = session.read_until(_TELNET_PROMPT, timeout)
    if _DEVICE_ERROR_PATTERN.search(text) and not any(
        re.search(pattern, text, re.M) for pattern in _TELNET_PROMPT
    ):
        raise RuntimeError(f"Telnet 登录失败: {' '.join(text.split())[-200:]}")
    if not any(re.search(pattern, text, re.M) for pattern in _TELNET_PROMPT):
        # 部分设备登录成功后不会立刻输出提示符，再等一小段时间
        text += session.read(2, idle=0.5)
    if not any(re.search(pattern, text, re.M) for pattern in _TELNET_PROMPT):
        raise RuntimeError("Telnet 登录后未获取到命令提示符")
    return text


def _telnet_enter_enable(session: _TelnetSession, device, timeout: int) -> str:
    """配置了特权密码时，登录后先进入 enable 模式；返回交互回显。"""
    if not getattr(device, "enable_password_enc", ""):
        return ""
    session.send("enable")
    resp = session.read_until(_TELNET_PASSWORD_PROMPTS + _TELNET_PROMPT, timeout)
    if any(re.search(pattern, resp, re.I) for pattern in _TELNET_PASSWORD_PROMPTS):
        session.send(_decrypt_enable_password(device))
        resp += session.read_until(_TELNET_PROMPT, timeout)
    return resp


def execute_telnet_command(
    device,
    command: str,
    operator: str = "",
    module: str = "",
    connect_timeout: int = 10,
    command_timeout: int = 30,
) -> dict:
    """通过原生 Telnet 会话在设备上逐行执行命令。"""
    device_label = (
        f"{getattr(device, 'name', '?')}"
        f"({getattr(device, 'management_ip', '?')}:{getattr(device, 'ssh_port', 23)})"
    )
    timestamp = datetime.datetime.now(datetime.timezone.utc).isoformat()
    session: _TelnetSession | None = None

    try:
        session = _TelnetSession(
            device.management_ip,
            int(getattr(device, "ssh_port", 23) or 23),
            connect_timeout,
        )
        _telnet_login(session, device, connect_timeout)

        outputs: list[str] = []
        enable_output = _telnet_enter_enable(session, device, command_timeout)
        if enable_output.strip():
            outputs.append(f"$ enable\n{enable_output.strip()}")
        status = "success"
        fail_detail = ""
        lines = [line.strip() for line in command.splitlines() if line.strip()]
        for idx, line in enumerate(lines, start=1):
            session.send(line)
            resp_clean = session.read(command_timeout, idle=0.8).strip()
            outputs.append(f"$ {line}\n{resp_clean}")
            if _DEVICE_ERROR_PATTERN.search(resp_clean):
                status = "failed"
                err_lines = [
                    item.strip()
                    for item in resp_clean.splitlines()
                    if _DEVICE_ERROR_PATTERN.search(item)
                ]
                fail_detail = (
                    f"失败详情: 第{idx}条命令 '{line}' 执行异常; "
                    f"设备回显: {' / '.join(err_lines[:3]) if err_lines else resp_clean[-200:] or '(无回显)'}"
                )

        message = "\n".join(outputs).strip()[:1500] if outputs else "执行成功"
        if not message:
            message = "执行成功(无回显)"
        if status == "failed" and fail_detail:
            message = f"{message}\n{fail_detail}"
    except Exception as exc:
        status = "failed"
        exc_type = type(exc).__name__
        message = (
            f"Telnet连接失败({exc_type}): {exc}。"
            f"排查建议: 确认设备管理IP({getattr(device, 'management_ip', '?')})与Telnet端口"
            f"({getattr(device, 'ssh_port', 23)})可达、账号密码/特权密码正确、设备已开启Telnet服务。"
        )
    finally:
        if session is not None:
            session.close()

    write_deploy_log(
        module or "telnet",
        getattr(device, "id", "-"),
        operator,
        device_label,
        status,
        command,
        message,
    )
    return {
        "device_id": getattr(device, "id", None),
        "device_name": getattr(device, "name", "?"),
        "status": status,
        "message": message,
        "timestamp": timestamp,
    }


def execute_device_commands(
    device,
    command: str,
    operator: str = "",
    module: str = "",
    connect_timeout: int = 10,
    command_timeout: int = 30,
) -> dict:
    """按设备配置的协议选择 SSH / Telnet 执行。"""
    protocol = (getattr(device, "protocol", "") or "ssh").lower()
    if protocol == "telnet":
        return execute_telnet_command(
            device,
            command,
            operator=operator,
            module=module,
            connect_timeout=connect_timeout,
            command_timeout=command_timeout,
        )
    return execute_ssh_command(
        device,
        command,
        operator=operator,
        module=module,
        connect_timeout=connect_timeout,
        command_timeout=command_timeout,
    )


def execute_deployment(
    item,
    target_devices,
    module: str,
    db: Session,
    operator: str = "",
    command_type: str = "deploy",
) -> list[dict]:
    """执行网络设备下发/撤销（module: mac_whitelist / international）。"""
    timeouts = get_deploy_timeouts(db)
    results: list[dict] = []
    if module == "mac_whitelist":
        commands_list = render_commands_for_mac(item, target_devices, db, command_type)
    elif module == "international":
        commands_list = render_commands_for_intl(item, target_devices, db, command_type)
    else:
        return results

    if not commands_list or all(not dc["commands"] for dc in commands_list):
        return _no_command_result(module, item, target_devices, db, command_type, operator)

    for device_cmds in commands_list:
        device = next((d for d in target_devices if d.id == device_cmds["device_id"]), None)
        if not device:
            continue
        for cmd_info in device_cmds["commands"]:
            result = execute_device_commands(
                device,
                cmd_info["command"],
                operator=operator,
                module=module,
                connect_timeout=timeouts["connect_timeout"],
                command_timeout=timeouts["command_timeout"],
            )
            result["template_name"] = cmd_info["template_name"]
            results.append(result)
    return results


def execute_dhcp_deployment(
    item,
    dhcp_servers: list,
    db: Session,
    operator: str = "",
    command_type: str = "deploy",
) -> list[dict]:
    """通过 PowerShell 在匹配的 DHCP 服务器上执行保留/撤销命令。"""
    ps_path = shutil.which("powershell") or shutil.which("pwsh")
    timeouts = get_deploy_timeouts(db)
    ps_timeout = timeouts["ps_timeout"]
    results: list[dict] = []
    timestamp = datetime.datetime.now(datetime.timezone.utc).isoformat()

    if not dhcp_servers:
        msg = "未匹配到DHCP服务器(按 所属园区+业务类型 匹配), 请检查设备清单中DHCP服务器的园区与业务类型配置。"
        write_deploy_log("ip_binding", item.id, operator, "-", "failed", "", msg)
        return [
            {
                "device_id": None,
                "device_name": "-",
                "status": "failed",
                "message": msg,
                "template_name": "-",
                "timestamp": timestamp,
            }
        ]

    templates = match_templates(db, "ip_binding", command_type)
    action = "下发" if command_type == "deploy" else "撤销"
    if not templates:
        msg = (
            f"未匹配到{action}类命令模板(申请类型=IP-MAC绑定, 命令类型={action}), "
            f"请在命令模板中配置对应模板"
        )
        write_deploy_log("ip_binding", item.id, operator, "-", "failed", "", msg)
        return [
            {
                "device_id": None,
                "device_name": "-",
                "status": "failed",
                "message": msg,
                "template_name": "-",
                "timestamp": timestamp,
            }
        ]

    if not ps_path:
        msg = (
            "当前环境未找到 PowerShell, 无法执行 DHCP 保留命令。"
            "请在 Windows 服务器或已安装 PowerShell 的主机上运行本功能。"
        )
        write_deploy_log("ip_binding", item.id, operator, "-", "failed", "", msg)
        return [
            {
                "device_id": None,
                "device_name": "-",
                "status": "failed",
                "message": msg,
                "template_name": "-",
                "timestamp": timestamp,
            }
        ]

    for server in dhcp_servers:
        server_label = f"{server.name}({server.ip_address}) 园区:{server.campus}"
        matched = [
            tpl
            for tpl in templates
            if not (tpl.model or "").strip() or tpl.model == (server.model or "")
        ]
        if not matched:
            model_set = sorted({t.model for t in templates if t.model})
            msg = (
                f"命令模板设备型号({', '.join(model_set) or '-'})与"
                f"DHCP服务器设备型号({server.model or '-'})不一致, 未匹配到可执行命令。"
                f"请核对命令模板的'设备型号'与DHCP服务器的'设备型号'"
            )
            write_deploy_log("ip_binding", item.id, operator, server_label, "failed", "", msg)
            results.append(
                {
                    "device_id": server.id,
                    "device_name": server_label,
                    "status": "failed",
                    "message": msg,
                    "template_name": "-",
                    "timestamp": timestamp,
                }
            )
            continue

        cmds: list[dict] = []
        for tpl in matched:
            cmds.extend(render_dhcp_commands(item, server, tpl))

        for cmd_info in cmds:
            try:
                exec_command = cmd_info.get("exec_command") or cmd_info["command"]
                proc = subprocess.run(
                    [ps_path, "-NoProfile", "-NonInteractive", "-Command", exec_command],
                    capture_output=True,
                    timeout=ps_timeout,
                    text=True,
                )
                if proc.returncode == 0:
                    status = "success"
                    message = (proc.stdout or "").strip()[:1000] or "执行成功"
                else:
                    status = "failed"
                    err_text = (proc.stderr or proc.stdout or "").strip()[:1000]
                    message = (
                        f"失败详情: PowerShell 退出码 {proc.returncode}。"
                        f"命令: {cmd_info['command'][:200]}。错误输出: {err_text or '(无)'}"
                    )
            except subprocess.TimeoutExpired:
                status = "failed"
                message = (
                    f"失败详情: PowerShell 执行超时(>{ps_timeout}s)。"
                    f"排查建议: 检查DHCP服务器({server_label})网络连通性与登录凭据, 或调大'DHCP执行超时'配置。"
                )
            except Exception as exc:
                status = "failed"
                message = f"失败详情: PowerShell执行异常({type(exc).__name__}): {exc}"

            write_deploy_log(
                "ip_binding",
                item.id,
                operator,
                server_label,
                status,
                cmd_info["command"],
                message,
            )
            results.append(
                {
                    "device_id": server.id,
                    "device_name": server_label,
                    "status": status,
                    "message": message,
                    "template_name": cmd_info["template_name"],
                    "timestamp": timestamp,
                }
            )

    return results
