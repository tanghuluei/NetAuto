"""业务工单下发执行器：命令渲染、SSH / Telnet 真实下发、DHCP PowerShell 保留下发。

从 network-mgmt-platform 移植，并按 NetAuto 架构调整：
- 网络设备/DHCP 登录密码使用 NetAuto 的 Fernet 加密字段（*_enc）
- 网络设备统一使用 Netmiko，按 protocol 选择 SSH / Telnet，并按品牌型号对应的实际厂商类型连接
- 配置特权密码时，登录后先进入 enable 特权模式再下发命令
- 超时复用 NetAuto 系统配置：device.ssh_connect_timeout / device.telnet_connect_timeout / device.command_timeout
- DHCP PowerShell 超时使用新增配置 network.dhcp_ps_timeout
- 下发日志写入 NetAuto 日志目录下的 network/deploy.log
- 单目标执行统一获取物理端点锁（endpoint_lock），与批量下发/采集/备份等自动化任务按 IP+端口互斥
- 每次目标执行同时把过程追加到任务日志（task/network_deploy/...），便于历史清理与详情查看
"""

from __future__ import annotations

import datetime
import re
import shutil
import subprocess
from typing import Any

from sqlalchemy.orm import Session

from app.core.crypto import decrypt_value
from app.core.log_setup import append_log
from app.drivers.registry import get_brand_netmiko_type
from app.drivers.ssh_compat import enable_legacy_ssh_algorithms
from app.services.locks import endpoint_lock
from app.services.network import config as network_config
from app.services.network import template_dsl
from app.services.network.deploy_log import write_deploy_log
from app.services.network.mac_utils import format_mac
from app.services.network.status_labels import task_status_label
from app.services.settings_service import get_runtime_settings

# 命令模板支持的 DSL 变量（双花括号语法，用于模板编辑提示）
TEMPLATE_VARIABLES = {
    "mac_whitelist": "{{MAC}} {{IP}} {{申请人}} {{事由}} {{WIFI}}",
    "ip_binding": "{{SERVER}} {{SCOPE_ID}} {{IP}} {{MAC}} {{申请人}} {{事由}}",
    "international": "{{MAC}} {{申请人}} {{事由}} {{WIFI}}",
}

MODULE_NAMES = {
    "mac_whitelist": "MAC白名单",
    "ip_binding": "IP-MAC绑定",
    "international": "国际网权限",
}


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


def _device_commands_for(
    item, module: str, device, templates, extra_vars: dict | None = None
) -> list[dict]:
    """对单台设备按命令模板 DSL 渲染所有型号匹配的模板命令（模板 model 为空表示通用）。"""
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
        # 变量已通过 DSL 单行安全字符 / 结构化格式校验，字面替换不会引入额外 CLI 行
        rendered = _clean_rendered(
            template_dsl.render_cli_template(tpl.template_content, module, variables)
        )
        commands.append({"template_name": tpl.name, "command": rendered})
    return commands


def _render_network_commands(item, module: str, target_devices, db: Session, command_type: str) -> list[dict]:
    templates = match_templates(db, module, command_type)
    if not templates:
        return []
    extra_vars = {"WIFI": getattr(item, "wifi_name", "") or ""}
    result: list[dict] = []
    for device in target_devices:
        device_commands = _device_commands_for(item, module, device, templates, extra_vars)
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
    """按单个命令模板安全渲染 DHCP 命令（模板 model 与服务器 model 的匹配由调用方完成）。

    DSL 占位符编译为 PowerShell 变量引用 ${__netauto_XXX}，变量值编码为 Base64 JSON
    通过参数传入脚本，不再拼接到 -Command 脚本文本中；command 字段仅用于预览 / 日志展示。
    """
    server_ip = dhcp_server.ip_address if dhcp_server else "0.0.0.0"
    scope_id = getattr(item, "scope_id", None) or "0.0.0.0"
    # 服务器地址始终进入 -ComputerName / PSSession，无论模板是否引用都先严格校验为 IP
    server_safe = template_dsl.validate_structured_value("SERVER", server_ip)
    variables = {
        "SERVER": server_ip,
        "SCOPE_ID": scope_id,
        "IP": item.ip_address,
        "MAC": _mac_for_template(item, template),
        "申请人": _applicant_name(item),
        "事由": item.reason or "",
    }
    preview_body = _clean_rendered(
        template_dsl.render_powershell_preview(template.template_content or "", variables)
    )
    compiled_body, used_vars = template_dsl.compile_powershell_template(
        template.template_content or ""
    )
    compiled_body = _clean_rendered(compiled_body)
    payload_b64 = template_dsl.encode_powershell_payload(variables, used_vars)
    assignments = template_dsl.powershell_assignments(used_vars)

    password = _dhcp_password(dhcp_server) if dhcp_server else ""
    has_cred = bool(getattr(dhcp_server, "login_user", "") and password)
    if has_cred:
        safe_user = _ps_escape(dhcp_server.login_user)
        safe_password = _ps_escape(password)
        remote_block = (
            "param([string]$__netauto_payload)\n"
            "$__netauto_data = [Text.Encoding]::UTF8.GetString("
            "[Convert]::FromBase64String($__netauto_payload)) | ConvertFrom-Json;\n"
            + assignments
            + "\n"
            + compiled_body
        )
        real_command = (
            "$pwd = ConvertTo-SecureString '"
            + safe_password
            + "' -AsPlainText -Force; "
            "$cred = New-Object System.Management.Automation.PSCredential('"
            + safe_user
            + "', $pwd); "
            "$s = New-PSSession -ComputerName "
            + server_safe
            + " -Credential $cred; "
            "Invoke-Command -Session $s -ScriptBlock { "
            + remote_block
            + " } -ArgumentList '"
            + payload_b64
            + "'; "
            "Remove-PSSession $s"
        )
        display_command = (
            "$pwd = ConvertTo-SecureString '******' -AsPlainText -Force; "
            "$cred = New-Object System.Management.Automation.PSCredential('"
            + dhcp_server.login_user
            + "', $pwd); "
            "$s = New-PSSession -ComputerName "
            + server_safe
            + " -Credential $cred; "
            "Invoke-Command -Session $s -ScriptBlock { "
            + preview_body
            + " }; Remove-PSSession $s"
        )
        return [
            {
                "template_name": template.name,
                "command": display_command,
                "exec_command": real_command,
            }
        ]

    real_command = (
        "$__netauto_data = [Text.Encoding]::UTF8.GetString("
        "[Convert]::FromBase64String('"
        + payload_b64
        + "')) | ConvertFrom-Json;\n"
        + assignments
        + "\n"
        + compiled_body
    )
    return [
        {
            "template_name": template.name,
            "command": preview_body,
            "exec_command": real_command,
        }
    ]


_DEVICE_ERROR_PATTERN = re.compile(
    r"(invalid|%\s*error|syntax error|unrecognized|incomplete command|incorrect|access denied|authentication failed)",
    re.I,
)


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


def _device_port(device, protocol: str) -> int:
    default_port = 23 if protocol == "telnet" else 22
    return int(getattr(device, "ssh_port", 0) or default_port)


def _connect_netmiko(device, protocol: str, connect_timeout: int):
    """按业务工单设备的品牌型号对应的实际厂商类型建立 Netmiko 连接。"""
    from netmiko import ConnectHandler

    enable_legacy_ssh_algorithms()
    device_type = get_brand_netmiko_type(
        getattr(device, "brand_model", ""), protocol
    )
    params = {
        "device_type": device_type,
        "host": getattr(device, "management_ip", ""),
        "port": _device_port(device, protocol),
        "username": getattr(device, "login_user", "") or "",
        "password": _decrypt_password(device),
        "timeout": connect_timeout,
        "conn_timeout": connect_timeout,
        "fast_cli": False,
        "global_delay_factor": 0.2,
    }
    secret = _decrypt_enable_password(device)
    if secret:
        params["secret"] = secret
    connection = ConnectHandler(**params)
    enable_output = ""
    if secret:
        try:
            enable_output = connection.enable() or ""
        except Exception:
            # 部分设备登录即处于特权模式或无需 enable，失败不阻断后续命令
            enable_output = ""
    return connection, enable_output


def _execute_netmiko_command(
    device,
    command: str,
    protocol: str,
    operator: str = "",
    module: str = "",
    connect_timeout: int = 16,
    command_timeout: int = 30,
) -> dict:
    """通过 Netmiko 在设备上逐行执行命令，按实际协议记录日志与失败详情。"""
    is_telnet = protocol == "telnet"
    scheme = "Telnet" if is_telnet else "SSH"
    port = _device_port(device, protocol)
    # 业务日志设备列仅记录管理 IP + 端口
    device_label = f"{getattr(device, 'management_ip', '-') or '-'}:{port}"
    timestamp = datetime.datetime.now(datetime.timezone.utc).isoformat()
    connection = None

    try:
        connection, enable_output = _connect_netmiko(device, protocol, connect_timeout)
        outputs: list[str] = []
        if enable_output.strip():
            outputs.append(f"$ enable\n{enable_output.strip()}")
        status = "success"
        fail_detail = ""
        lines = [line.strip() for line in command.splitlines() if line.strip()]
        for idx, line in enumerate(lines, start=1):
            resp = connection.send_command_timing(
                line,
                read_timeout=command_timeout,
                strip_prompt=True,
                strip_command=True,
            ) or ""
            if not isinstance(resp, str):
                resp = str(resp)
            resp_clean = resp.strip()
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
        hint = ""
        if exc_type == "IncompatiblePeer":
            # 老固件设备只支持 SHA-1 系列算法，算法未生效时给出明确指引
            hint = "；设备只支持旧版 SSH 算法，平台已内置旧算法兼容，请检查设备 SSH 服务配置"
        message = (
            f"{scheme}连接失败({exc_type}): {exc}。"
            f"排查建议: 确认设备管理IP({getattr(device, 'management_ip', '?')})与{scheme}端口"
            f"({port})可达、账号密码/特权密码正确、设备已开启{scheme}服务{hint}。"
        )
    finally:
        if connection is not None:
            try:
                connection.disconnect()
            except Exception:
                pass

    write_deploy_log(
        module or protocol,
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


def execute_ssh_command(
    device,
    command: str,
    operator: str = "",
    module: str = "",
    connect_timeout: int = 16,
    command_timeout: int = 30,
) -> dict:
    """通过 Netmiko 按实际厂商类型以 SSH 在设备上逐行执行命令。"""
    return _execute_netmiko_command(
        device,
        command,
        "ssh",
        operator=operator,
        module=module,
        connect_timeout=connect_timeout,
        command_timeout=command_timeout,
    )


def get_deploy_timeouts(db: Session) -> dict[str, int]:
    runtime = get_runtime_settings(db)
    return {
        "ssh_connect_timeout": int(runtime.ssh_connect_timeout),
        "telnet_connect_timeout": int(runtime.telnet_connect_timeout),
        "command_timeout": int(runtime.command_timeout),
        "ps_timeout": network_config.dhcp_ps_timeout(db),
    }


# ------------------------------------------------------------------ Telnet ----


def execute_telnet_command(
    device,
    command: str,
    operator: str = "",
    module: str = "",
    connect_timeout: int = 2,
    command_timeout: int = 30,
) -> dict:
    """通过 Netmiko 按实际厂商类型以 Telnet 在设备上逐行执行命令。"""
    return _execute_netmiko_command(
        device,
        command,
        "telnet",
        operator=operator,
        module=module,
        connect_timeout=connect_timeout,
        command_timeout=command_timeout,
    )


def execute_device_commands(
    device,
    command: str,
    operator: str = "",
    module: str = "",
    connect_timeout: int = 16,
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


def _target_log(log_path: str, text: str) -> None:
    """目标执行过程追加到任务日志（未配置日志路径时跳过）。"""
    if not log_path or not text:
        return
    try:
        append_log(log_path, text if text.endswith("\n") else text + "\n")
    except Exception:
        # 任务日志写入失败不影响设备执行与结果回写
        pass


def _summarize_details(details: list[dict], action: str) -> tuple[str, str]:
    """根据逐模板命令明细汇总单目标状态与具体失败原因。"""
    if not details:
        return "failed", f"未执行任何{action}命令"
    failed = [item for item in details if item.get("status") != "success"]
    if not failed:
        return "success", f"{action}成功（共 {len(details)} 条命令）"
    parts = []
    for item in failed[:3]:
        name = item.get("template_name") or "-"
        message = (item.get("message") or "执行失败").strip()
        parts.append(f"模板[{name}]: {message[:300]}")
    if len(failed) > 3:
        parts.append(f"等共 {len(failed)} 条命令失败")
    return "failed", f"{action}失败：" + "；".join(parts)


def execute_network_target(
    item,
    module: str,
    device,
    db: Session,
    operator: str = "",
    command_type: str = "deploy",
    log_path: str = "",
) -> dict[str, Any]:
    """执行单个业务网络设备目标的下发/撤销，返回目标汇总结果。

    - 整个设备网络操作期间持有物理端点锁（管理 IP + 实际端口），与自动化设备互斥；
    - 逐模板命令执行结果保存在 details，供工单 deploy_log 与任务目标明细展示；
    - 失败原因尽量具体（模板不匹配、锁占用、连接失败、设备回显异常等）。
    """
    action = "下发" if command_type == "deploy" else "撤销"
    protocol = (getattr(device, "protocol", "") or "ssh").lower()
    port = _device_port(device, protocol)
    device_label = f"{getattr(device, 'management_ip', '-') or '-'}:{port}"
    timestamp = datetime.datetime.now(datetime.timezone.utc).isoformat()
    base_result = {
        "device_id": getattr(device, "id", None),
        "device_name": getattr(device, "name", "") or device_label,
        "status": "failed",
        "message": "",
        "command": "",
        "details": [],
        "timestamp": timestamp,
    }

    templates = match_templates(db, module, command_type)
    if not templates:
        msg = (
            f"未匹配到{action}类命令模板: 请在命令模板中配置 申请类型="
            f"{MODULE_NAMES.get(module, module)} 且 命令类型={action} 的模板"
        )
        write_deploy_log(module, operator, device_label, "failed", "", msg)
        _target_log(log_path, f"执行失败：{msg}")
        base_result["message"] = msg
        return base_result

    extra_vars = {"WIFI": getattr(item, "wifi_name", "") or ""}
    try:
        device_commands = _device_commands_for(
            item, module, device, templates, extra_vars
        )
    except template_dsl.TemplateDslError as exc:
        msg = f"命令模板渲染失败（安全校验未通过）：{exc}"
        write_deploy_log(module, operator, device_label, "failed", "", msg)
        _target_log(log_path, f"执行失败：{msg}")
        base_result["message"] = msg[:4000]
        return base_result
    if not device_commands:
        model_set = sorted({t.model for t in templates if (t.model or "").strip()})
        brand = (getattr(device, "brand_model", "") or "").strip() or "-"
        msg = (
            f"命令模板设备型号({', '.join(model_set) or '-'})与设备型号({brand})不一致，"
            f"未匹配到可执行的{action}命令。请核对命令模板的'设备型号'与设备清单的'品牌型号'"
        )
        write_deploy_log(module, operator, device_label, "failed", "", msg)
        _target_log(log_path, f"执行失败：{msg}")
        base_result["message"] = msg
        return base_result

    timeouts = get_deploy_timeouts(db)
    connect_timeout = (
        timeouts["telnet_connect_timeout"]
        if protocol == "telnet"
        else timeouts["ssh_connect_timeout"]
    )
    command_timeout = timeouts["command_timeout"]
    details: list[dict[str, Any]] = []
    lock_error = ""
    try:
        # 统一物理端点锁：同一 管理IP+端口 的业务设备与自动化设备串行操作
        with endpoint_lock(getattr(device, "management_ip", ""), port):
            _target_log(
                log_path,
                f"开始{action} {getattr(device, 'name', '')} "
                f"({device_label})，共 {len(device_commands)} 个模板",
            )
            for cmd_info in device_commands:
                result = execute_device_commands(
                    device,
                    cmd_info["command"],
                    operator=operator,
                    module=module,
                    connect_timeout=connect_timeout,
                    command_timeout=command_timeout,
                )
                detail = {
                    "template_name": cmd_info["template_name"],
                    "command": cmd_info["command"],
                    "status": result.get("status", "failed"),
                    "message": result.get("message", ""),
                    "timestamp": result.get("timestamp", timestamp),
                }
                details.append(detail)
                _target_log(
                    log_path,
                    # 任务日志中的命令执行状态统一以中文记录
                    f"[{detail['template_name']}] {task_status_label(detail['status'])}\n"
                    f"> {detail['command']}\n{detail['message']}",
                )
    except Exception as exc:
        lock_error = f"{action}失败（{type(exc).__name__}）：{exc}"
        write_deploy_log(module, operator, device_label, "failed", "", lock_error)
        _target_log(log_path, lock_error)

    base_result["details"] = details
    base_result["command"] = "\n\n".join(
        f"[{d['template_name']}]\n{d['command']}" for d in details
    )
    if lock_error:
        base_result["status"] = "failed"
        base_result["message"] = lock_error[:4000]
    else:
        status, message = _summarize_details(details, action)
        base_result["status"] = status
        base_result["message"] = message[:4000]
    # 任务日志中的目标状态统一以中文记录
    _target_log(
        log_path,
        f"执行结束，状态: {task_status_label(base_result['status'])}，结果: {base_result['message']}",
    )
    return base_result


def execute_dhcp_target(
    item,
    server,
    db: Session,
    operator: str = "",
    command_type: str = "deploy",
    log_path: str = "",
) -> dict[str, Any]:
    """执行单个 DHCP 服务器目标的下发/撤销，返回目标汇总结果。

    通过 PowerShell 执行保留/撤销命令，整个服务器操作期间持有
    endpoint_lock(服务器IP) 物理端点锁，避免与其他任务并发操作同一服务器。
    """
    action = "下发" if command_type == "deploy" else "撤销"
    ps_path = shutil.which("powershell") or shutil.which("pwsh")
    timestamp = datetime.datetime.now(datetime.timezone.utc).isoformat()
    server_label = f"{server.name}({server.ip_address}) 园区:{server.campus}"
    server_log_label = server.ip_address or "-"
    base_result = {
        "device_id": getattr(server, "id", None),
        "device_name": server_label,
        "status": "failed",
        "message": "",
        "command": "",
        "details": [],
        "timestamp": timestamp,
    }

    templates = match_templates(db, "ip_binding", command_type)
    if not templates:
        msg = (
            f"未匹配到{action}类命令模板(申请类型=IP-MAC绑定, 命令类型={action}), "
            f"请在命令模板中配置对应模板"
        )
        write_deploy_log("ip_binding", operator, server_log_label, "failed", "", msg)
        _target_log(log_path, f"执行失败：{msg}")
        base_result["message"] = msg
        return base_result

    if not ps_path:
        msg = (
            "当前环境未找到 PowerShell, 无法执行 DHCP 保留命令。"
            "请在 Windows 服务器或已安装 PowerShell 的主机上运行本功能。"
        )
        write_deploy_log("ip_binding", operator, server_log_label, "failed", "", msg)
        _target_log(log_path, f"执行失败：{msg}")
        base_result["message"] = msg
        return base_result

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
        write_deploy_log("ip_binding", operator, server_log_label, "failed", "", msg)
        _target_log(log_path, f"执行失败：{msg}")
        base_result["message"] = msg
        return base_result

    timeouts = get_deploy_timeouts(db)
    ps_timeout = timeouts["ps_timeout"]
    cmds: list[dict] = []
    try:
        for tpl in matched:
            cmds.extend(render_dhcp_commands(item, server, tpl))
    except template_dsl.TemplateDslError as exc:
        msg = f"命令模板渲染失败（安全校验未通过）：{exc}"
        write_deploy_log("ip_binding", operator, server_log_label, "failed", "", msg)
        _target_log(log_path, f"执行失败：{msg}")
        base_result["message"] = msg[:4000]
        return base_result

    details: list[dict[str, Any]] = []
    lock_error = ""
    try:
        with endpoint_lock(getattr(server, "ip_address", ""), None):
            _target_log(
                log_path,
                f"开始{action} {server_label}，共 {len(cmds)} 条命令",
            )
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
                        f"排查建议: 检查DHCP服务器({server_label})网络连通性与登录凭据, "
                        f"或调大'DHCP执行超时'配置。"
                    )
                except Exception as exc:
                    status = "failed"
                    message = f"失败详情: PowerShell执行异常({type(exc).__name__}): {exc}"

                write_deploy_log(
                    "ip_binding",
                    operator,
                    server_log_label,
                    status,
                    cmd_info["command"],
                    message,
                )
                detail = {
                    "template_name": cmd_info["template_name"],
                    "command": cmd_info["command"],
                    "status": status,
                    "message": message,
                    "timestamp": timestamp,
                }
                details.append(detail)
                _target_log(
                    log_path,
                    # 任务日志中的命令执行状态统一以中文记录
                    f"[{detail['template_name']}] {task_status_label(detail['status'])}\n"
                    f"> {detail['command']}\n{detail['message']}",
                )
    except Exception as exc:
        lock_error = f"{action}失败（{type(exc).__name__}）：{exc}"
        write_deploy_log("ip_binding", operator, server_log_label, "failed", "", lock_error)
        _target_log(log_path, lock_error)

    base_result["details"] = details
    base_result["command"] = "\n\n".join(
        f"[{d['template_name']}]\n{d['command']}" for d in details
    )
    if lock_error:
        base_result["status"] = "failed"
        base_result["message"] = lock_error[:4000]
    else:
        status, message = _summarize_details(details, action)
        base_result["status"] = status
        base_result["message"] = message[:4000]
    # 任务日志中的目标状态统一以中文记录
    _target_log(
        log_path,
        f"执行结束，状态: {task_status_label(base_result['status'])}，结果: {base_result['message']}",
    )
    return base_result


def _flatten_target_result(target_result: dict[str, Any]) -> list[dict]:
    """把单目标汇总结果展开为历史逐命令结果结构（兼容旧调用方）。"""
    details = target_result.get("details") or []
    if not details:
        return [
            {
                "device_id": target_result.get("device_id"),
                "device_name": target_result.get("device_name") or "-",
                "status": target_result.get("status") or "failed",
                "message": target_result.get("message") or "",
                "template_name": "-",
                "timestamp": target_result.get("timestamp"),
            }
        ]
    return [
        {
            "device_id": target_result.get("device_id"),
            "device_name": target_result.get("device_name") or "-",
            "status": detail.get("status") or "failed",
            "message": detail.get("message") or "",
            "template_name": detail.get("template_name") or "-",
            "command": detail.get("command") or "",
            "timestamp": detail.get("timestamp") or target_result.get("timestamp"),
        }
        for detail in details
    ]


def execute_deployment(
    item,
    target_devices,
    module: str,
    db: Session,
    operator: str = "",
    command_type: str = "deploy",
) -> list[dict]:
    """兼容入口：逐设备执行网络设备下发/撤销并展开为逐命令结果列表。"""
    results: list[dict] = []
    if module not in ("mac_whitelist", "international"):
        return results
    if not target_devices:
        action = "下发" if command_type == "deploy" else "撤销"
        msg = f"未匹配到可{action}的设备, 请检查设备的楼栋/位置与业务类型配置"
        write_deploy_log(module, operator, "-", "failed", "", msg)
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
    for device in target_devices:
        target_result = execute_network_target(
            item, module, device, db, operator=operator, command_type=command_type
        )
        results.extend(_flatten_target_result(target_result))
    return results


def execute_dhcp_deployment(
    item,
    dhcp_servers: list,
    db: Session,
    operator: str = "",
    command_type: str = "deploy",
) -> list[dict]:
    """兼容入口：逐 DHCP 服务器执行下发/撤销并展开为逐命令结果列表。"""
    results: list[dict] = []
    if not dhcp_servers:
        action = "下发" if command_type == "deploy" else "撤销"
        msg = "未匹配到DHCP服务器(按 所属园区+业务类型 匹配), 请检查设备清单中DHCP服务器的园区与业务类型配置。"
        write_deploy_log("ip_binding", operator, "-", "failed", "", msg)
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
    for server in dhcp_servers:
        target_result = execute_dhcp_target(
            item, server, db, operator=operator, command_type=command_type
        )
        results.extend(_flatten_target_result(target_result))
    return results
