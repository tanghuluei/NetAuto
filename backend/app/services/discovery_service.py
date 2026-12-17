"""设备自动发现：解析扫描目标并按厂商驱动读取设备名称、厂商、型号等信息。"""

from __future__ import annotations

import ipaddress
import logging
import re
import socket
from collections.abc import Iterator
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass

from app.core.crypto import decrypt_value, encrypt_value
from app.drivers.registry import VENDORS, get_vendor_meta
from app.drivers.ssh_compat import enable_legacy_ssh_algorithms
from app.models import Device, DiscoveredDevice, ScheduledTask
from app.models.base import utcnow
from app.services.settings_service import get_runtime_settings

logger = logging.getLogger(__name__)

# 自动发现并发数：默认 32，内置上限 64（超过上限按 64 执行）
DEFAULT_DISCOVER_CONCURRENCY = 32
MAX_DISCOVER_CONCURRENCY = 64


def clamp_discover_concurrency(value: int | None) -> int:
    """规范化自动发现并发数：非法值回退默认值，低于 1 按 1，超过 64 自动按 64 执行。"""
    try:
        number = int(value if value is not None else DEFAULT_DISCOVER_CONCURRENCY)
    except (TypeError, ValueError):
        number = DEFAULT_DISCOVER_CONCURRENCY
    return max(1, min(number, MAX_DISCOVER_CONCURRENCY))


# 目标解析配置：IPv4 范围简写 192.168.1.1-20 与主机名格式
_IP_RANGE_PATTERN = re.compile(
    r"\d{1,3}(?:\.\d{1,3}){3}-(?:\d{1,3}(?:\.\d{1,3}){3}|\d{1,3})"
)
_HOSTNAME_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


@dataclass
class ScanResult:
    host: str
    protocol: str
    port: int
    name: str
    vendor: str
    model: str
    raw_output: str


def _split_discover_tokens(text: str) -> list[str]:
    tokens = [item for item in re.split(r"[\s,，;；]+", (text or "").strip()) if item]
    if not tokens:
        raise ValueError("请输入至少一个扫描目标 IP、网段或范围")
    return tokens


def _iter_token_hosts(token: str) -> Iterator[str]:
    """惰性解析单个目标，CIDR 与 IP 范围不会一次性展开为完整列表。"""
    if "/" in token:
        try:
            network = ipaddress.ip_network(token, strict=False)
        except ValueError as exc:
            raise ValueError(f"无法识别的扫描目标：{token}") from exc
        if network.version != 4:
            raise ValueError("当前仅支持 IPv4 自动发现")
        # CIDR 扫描可用主机地址，/32 保留单个地址；hosts() 为惰性迭代器
        for item in network.hosts():
            yield str(item)
        return

    # 仅 IP 形式的目标按地址范围解析，带连字符的主机名走下方主机名分支
    if _IP_RANGE_PATTERN.fullmatch(token):
        start_text, end_text = token.split("-", 1)
        try:
            start = ipaddress.ip_address(start_text)
            if "." not in end_text and end_text.isdigit():
                # 支持 192.168.1.1-20 的简写范围
                prefix = start_text.rsplit(".", 1)[0]
                end_text = f"{prefix}.{end_text}"
            end = ipaddress.ip_address(end_text)
        except ValueError as exc:
            raise ValueError(f"无法识别的扫描目标：{token}") from exc
        if start.version != 4 or end.version != 4:
            raise ValueError("当前仅支持 IPv4 自动发现")
        if int(end) < int(start):
            raise ValueError(f"IP 范围不合法：{token}")
        for value in range(int(start), int(end) + 1):
            yield str(ipaddress.IPv4Address(value))
        return

    try:
        address = ipaddress.ip_address(token)
    except ValueError:
        if re.fullmatch(r"[\d.]+", token) or not _HOSTNAME_PATTERN.fullmatch(token):
            raise ValueError(f"无法识别的扫描目标：{token}")
        yield token
        return
    if address.version != 4:
        raise ValueError("当前仅支持 IPv4 自动发现")
    yield str(address)


def iter_discover_targets(text: str) -> Iterator[str]:
    """按输入顺序惰性展开并去重扫描目标：支持单 IP、CIDR、IP 范围和主机名。"""
    seen: set[str] = set()
    for token in _split_discover_tokens(text):
        for host in _iter_token_hosts(token):
            if host in seen:
                continue
            seen.add(host)
            yield host


def validate_discover_targets(text: str) -> None:
    """校验扫描目标配置语法，不展开整个网段，支持任意规模的扫描目标。"""
    for token in _split_discover_tokens(text):
        iterator = _iter_token_hosts(token)
        try:
            next(iterator)
        except StopIteration:
            pass
        finally:
            iterator.close()


def expand_discover_targets(text: str) -> list[str]:
    """返回完整展开后的目标列表；执行任务时应使用 iter_discover_targets 惰性迭代。"""
    return list(iter_discover_targets(text))


def _parse_ip_key(host: str | None) -> str | None:
    """仅提取合法 IP 地址作为比对键，主机名不参与比对。"""
    text = (host or "").strip()
    if not text:
        return None
    try:
        return str(ipaddress.ip_address(text))
    except ValueError:
        return None


def _existing_discovery_ips(db) -> set[str]:
    """收集已在设备管理和自动发现结果中的 IP，扫描前用于跳过。"""
    ips: set[str] = set()
    for (host,) in db.query(Device.host).all():
        key = _parse_ip_key(host)
        if key:
            ips.add(key)
    for (host,) in db.query(DiscoveredDevice.host).all():
        key = _parse_ip_key(host)
        if key:
            ips.add(key)
    return ips


def _port_open(host: str, port: int, timeout: float) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _netmiko_vendor_map() -> tuple[dict[str, str], list[tuple[str, str]]]:
    """返回 netmiko 类型到项目厂商代码映射，以及候选厂商顺序。"""
    mapping: dict[str, str] = {}
    candidates: list[tuple[str, str]] = []
    for code, meta in VENDORS.items():
        if code == "mock" or not meta.get("netmiko"):
            continue
        netmiko_type = str(meta["netmiko"])
        mapping[netmiko_type] = code
        mapping[netmiko_type + "_telnet"] = code
        candidates.append((code, netmiko_type))
    # SSHDetect 可能返回同一系列的细分类型，统一按最接近的已支持厂商处理
    aliases = {
        "huawei_vrpv8": "huawei_vrp",
        "huawei_smartax": "huawei_vrp",
        "h3c_comware": "h3c_comware",
        "cisco_xe": "cisco_ios",
        "cisco_xr": "cisco_ios",
        "cisco_xr_2": "cisco_ios",
        "cisco_asa": "cisco_ios",
        "cisco_ftd": "cisco_ios",
    }
    for alias, code in aliases.items():
        mapping[alias] = code
        mapping[alias + "_telnet"] = code
    return mapping, candidates


def _map_detected_vendor(device_type: str | None) -> str | None:
    if not device_type:
        return None
    mapping, _ = _netmiko_vendor_map()
    normalized = device_type.lower()
    for suffix in ("_telnet", "_ssh"):
        if normalized.endswith(suffix):
            normalized = normalized[: -len(suffix)]
    return mapping.get(normalized) or mapping.get(device_type.lower())


def _first_match(patterns: list[str], text: str) -> str:
    for pattern in patterns:
        match = re.search(pattern, text, re.IGNORECASE | re.MULTILINE)
        if match:
            value = (match.group(1) or "").strip()
            if value:
                return value
    return ""


def _extract_prompt_name(prompt: str) -> str:
    value = (prompt or "").strip().splitlines()[-1].strip() if prompt else ""
    value = re.sub(r"[#>\]\)]+$", "", value).strip()
    value = value.lstrip("[<(").strip()
    # 配置模式提示符可能带有 (config) 等后缀，只保留主机名部分
    value = re.sub(r"\([^)]*\)$", "", value).strip()
    return value[:128]


def parse_device_info(vendor: str, output: str, prompt: str = "") -> dict[str, str]:
    """从 show version 输出解析名称与型号，无法解析的字段保持空串。"""
    text = output or ""
    name = _first_match(
        [
            r"^\s*sysname\s+(\S+)",
            r"^\s*hostname\s+(\S+)",
            r"^\s*set\s+system\s+host-name\s+(\S+)",
            r"^\s*switchname\s+(\S+)",
            r"Device\s+name\s*[:：]\s*(\S+)",
        ],
        text,
    )
    if not name:
        name = _extract_prompt_name(prompt)

    model_patterns: list[str] = []
    if vendor == "huawei_vrp":
        model_patterns.extend(
            [
                r"HUAWEI\s+((?:S|AR|NE|CE|USG|AC|AP|ME|CX|ATN)[A-Za-z0-9\-/]+)\s",
                r"VRP.*?\(([A-Za-z0-9\-/]+)\s+V\d",
            ]
        )
    elif vendor == "h3c_comware":
        model_patterns.extend(
            [
                r"H3C\s+((?:S|MSR|SR|CR|ER|WA|WX|LS|SecPath|CE)[A-Za-z0-9\-/]+)",
                r"Comware.*?\s+([A-Z]\d[A-Za-z0-9\-/]+)\s",
            ]
        )
    elif vendor in ("ruijie_os",):
        model_patterns.extend(
            [
                r"Ruijie\s+(RG-[A-Za-z0-9\-/]+|[A-Za-z]*\d[A-Za-z0-9\-/]+)",
                r"Model\s+([A-Za-z0-9\-/]+)",
            ]
        )
    elif vendor in ("zte_zxros",):
        model_patterns.extend(
            [
                r"ZXR10\s+([A-Za-z0-9\-/]+)",
                r"ZTE\s+([A-Za-z0-9\-/]+)",
                r"Model\s*[:：]\s*([A-Za-z0-9\-/]+)",
            ]
        )
    elif vendor in ("cisco_ios", "cisco_nxos"):
        model_patterns.extend(
            [
                r"cisco\s+([A-Za-z0-9][A-Za-z0-9\-/]+)\s+\([^)]*\)\s+processor",
                r"cisco\s+Nexus\d*\s+([A-Za-z0-9\-/]+)\s+[Cc]hassis",
                r"Cisco\s+IOS(?:\s+XT)?\s+Software\s*,\s*([A-Za-z0-9\-/]+)\s+Software",
                r"Model\s+[Nn]umber\s*[:：]\s*([A-Za-z0-9\-/]+)",
                r"PID\s*[:：]\s*([A-Za-z0-9\-/]+)",
            ]
        )
    elif vendor == "juniper_junos":
        model_patterns.extend(
            [
                r"Model\s*[:：]\s*([A-Za-z0-9\-/]+)",
                r"Chassis\s+([A-Za-z0-9\-/]+)",
                r"Juniper\s+Networks[^,]*,\s*(?:Inc\.?\s*)?([A-Za-z0-9][A-Za-z0-9\-/]+)",
            ]
        )
    model_patterns.extend(
        [
            r"Model\s+[Nn]umber\s*[:：]\s*([A-Za-z0-9\-/]+)",
            r"Product\s+[Mm]odel\s*[:：]\s*([A-Za-z0-9\-/]+)",
            r"Device\s+[Mm]odel\s*[:：]\s*([A-Za-z0-9\-/]+)",
        ]
    )
    model = _first_match(model_patterns, text)

    return {
        "name": name[:128],
        "vendor": vendor,
        "model": model[:128],
    }


def _connect_candidate(
    vendor: str,
    host: str,
    protocol: str,
    port: int,
    username: str,
    password: str,
    enable_password: str,
    settings,
):
    from netmiko import ConnectHandler

    meta = get_vendor_meta(vendor)
    netmiko_type = meta["netmiko"]
    if protocol == "telnet":
        netmiko_type += "_telnet"
    connect_timeout = max(3, min(int(settings.device_connect_timeout or 10), 10))
    params = {
        "device_type": netmiko_type,
        "host": host,
        "port": port,
        "username": username,
        "password": password,
        "timeout": connect_timeout,
        "conn_timeout": connect_timeout,
        "fast_cli": False,
        "global_delay_factor": 0.2,
    }
    if enable_password:
        params["secret"] = enable_password
    connection = ConnectHandler(**params)
    try:
        if enable_password:
            try:
                connection.enable()
            except Exception:
                pass
        prompt = ""
        try:
            prompt = connection.find_prompt() or ""
        except Exception:
            pass
        output = connection.send_command(
            meta["show_version"],
            read_timeout=min(int(settings.command_timeout or 60), 30),
        )
        return output or "", prompt
    finally:
        try:
            connection.disconnect()
        except Exception:
            pass


# SNMP sysObjectID 企业编号到项目厂商代码映射
_SNMP_ENTERPRISE_VENDORS: dict[str, str] = {
    "2011": "huawei_vrp",
    "25506": "h3c_comware",
    "9": "cisco_ios",
    "4881": "ruijie_os",
    "3902": "zte_zxros",
    "2636": "juniper_junos",
}


def _vendor_from_snmp(sys_descr: str, sys_object_id: str) -> str:
    """根据 SNMP sysDescr / sysObjectID 识别厂商，无法识别时返回空串。"""
    text = f"{sys_descr or ''} {sys_object_id or ''}".lower()
    if "nx-os" in text or "nexus" in text:
        return "cisco_nxos"
    keyword_rules = [
        (("huawei",), "huawei_vrp"),
        (("h3c", "comware"), "h3c_comware"),
        (("ruijie", "rgos"), "ruijie_os"),
        (("zte", "zxr10", "zxros"), "zte_zxros"),
        (("juniper", "junos"), "juniper_junos"),
        (("cisco",), "cisco_ios"),
    ]
    for keywords, vendor in keyword_rules:
        if any(keyword in text for keyword in keywords):
            return vendor
    match = re.search(r"(?:^|\.)1\.3\.6\.1\.4\.1\.(\d+)", (sys_object_id or "").strip())
    if match:
        return _SNMP_ENTERPRISE_VENDORS.get(match.group(1), "")
    return ""


def _scan_device_snmp(
    host: str,
    port: int,
    community: str,
    settings,
) -> ScanResult:
    """通过 SNMP v2c 读取 MIB-II 与 ENTITY-MIB 基本信息。"""
    from app.services.snmp_client import (
        DEFAULT_SNMP_OIDS,
        OID_ENT_PHYSICAL_DESCR,
        OID_ENT_PHYSICAL_MODEL,
        OID_SYS_DESCR,
        OID_SYS_NAME,
        OID_SYS_OBJECT_ID,
        SnmpError,
        snmp_get_available,
    )

    if not community:
        raise RuntimeError("自动发现任务未配置 SNMP 团体名")
    timeout = max(1.5, min(float(settings.device_connect_timeout or 10), 5.0))
    try:
        values = snmp_get_available(
            host,
            community,
            DEFAULT_SNMP_OIDS,
            port=port,
            timeout=timeout,
        )
    except SnmpError as exc:
        # snmp_client 的错误信息已包含 host:port，避免重复拼接
        raise RuntimeError(str(exc)) from exc
    sys_descr = values.get(OID_SYS_DESCR, "")
    sys_name = values.get(OID_SYS_NAME, "")
    sys_object_id = values.get(OID_SYS_OBJECT_ID, "")
    # 设备名称统一取通用 SNMPv2-MIB::sysName.0（1.3.6.1.2.1.1.5.0），缺失时回退管理地址
    device_name = (sys_name or "").strip() or host
    entity_descr = values.get(OID_ENT_PHYSICAL_DESCR, "")
    if not any((sys_descr, sys_name, sys_object_id)):
        raise RuntimeError(f"{host}:{port} 未返回可用的 SNMP 设备信息")
    # sysDescr 与实体描述一起参与厂商识别
    vendor = _vendor_from_snmp(f"{sys_descr} {entity_descr}", sys_object_id)
    parse_text = "\n".join(filter(None, [sys_descr, entity_descr]))
    info = parse_device_info(vendor, parse_text, sys_name)
    model = values.get(OID_ENT_PHYSICAL_MODEL, "") or info["model"]
    raw_output = "\n".join(
        f"{key}={value}" for key, value in values.items() if value
    )
    return ScanResult(
        host=host,
        protocol="snmp",
        port=port,
        name=device_name[:128],
        vendor=vendor,
        model=model[:128],
        raw_output=raw_output,
    )


def scan_device(
    host: str,
    protocol: str,
    port: int,
    username: str = "",
    password: str = "",
    enable_password: str = "",
    community: str = "",
) -> ScanResult:
    """通过 SSH / Telnet 登录或 SNMP 读取目标设备，自动识别厂商并读取设备信息。"""
    settings = get_runtime_settings()
    if protocol == "snmp":
        return _scan_device_snmp(host, port, community, settings)
    if not _port_open(host, port, timeout=1.5):
        raise RuntimeError(f"{host}:{port} 端口不可达")
    enable_legacy_ssh_algorithms()
    mapping, candidates = _netmiko_vendor_map()
    ordered_candidates: list[str] = []

    if protocol == "ssh":
        # SSH 优先使用 Netmiko SSHDetect 自动识别类型，失败时按已支持厂商依次尝试
        guesser = None
        try:
            from netmiko import SSHDetect

            connect_timeout = max(3, min(int(settings.device_connect_timeout or 10), 10))
            guesser = SSHDetect(
                device_type="autodetect",
                host=host,
                port=port,
                username=username,
                password=password,
                timeout=connect_timeout,
                conn_timeout=connect_timeout,
                fast_cli=True,
            )
            detected = guesser.autodetect()
            detected_vendor = _map_detected_vendor(detected)
            if detected_vendor:
                ordered_candidates.append(detected_vendor)
        except Exception as exc:
            logger.debug("SSHDetect %s 失败，改为逐厂商尝试: %s", host, exc)
        finally:
            # SSHDetect 没有公开 disconnect，直接关闭其底层连接，避免句柄泄漏
            if guesser is not None:
                try:
                    guesser.connection.disconnect()
                except Exception:
                    pass

    for vendor, netmiko_type in candidates:
        if protocol == "telnet" and not netmiko_type:
            continue
        if vendor not in ordered_candidates:
            ordered_candidates.append(vendor)

    errors: list[str] = []
    for vendor in ordered_candidates:
        try:
            output, prompt = _connect_candidate(
                vendor,
                host,
                protocol,
                port,
                username,
                password,
                enable_password,
                settings,
            )
            info = parse_device_info(vendor, output, prompt)
            return ScanResult(
                host=host,
                protocol=protocol,
                port=port,
                name=info["name"] or host,
                vendor=vendor,
                model=info["model"],
                raw_output=output,
            )
        except Exception as exc:
            errors.append(f"{vendor}: {exc}")
            continue
    detail = errors[0] if errors else "没有可用驱动"
    raise RuntimeError(f"{host} 自动发现失败：{detail}")


def run_discover_task(db, scheduled_task: ScheduledTask) -> dict:
    """执行一次设备自动发现任务，更新自动发现结果表并返回汇总信息。"""
    targets_text = scheduled_task.discover_targets or ""
    validate_discover_targets(targets_text)
    protocol = (scheduled_task.discover_protocol or "ssh").lower()
    default_port = {"snmp": 161, "telnet": 23}.get(protocol, 22)
    port = int(scheduled_task.discover_port or default_port)
    username = "" if protocol == "snmp" else (scheduled_task.discover_username or "")
    password = (
        ""
        if protocol == "snmp"
        else decrypt_value(scheduled_task.discover_password_enc)
    )
    enable_password = (
        ""
        if protocol == "snmp"
        else decrypt_value(scheduled_task.discover_enable_password_enc)
    )
    community = ""
    if protocol == "snmp":
        community = decrypt_value(
            getattr(scheduled_task, "discover_community_enc", "") or ""
        )
        if not community:
            raise RuntimeError("自动发现任务未配置 SNMP 团体名")
    elif not username or not password:
        raise RuntimeError("自动发现任务未配置登录账号或密码")
    # SSH / Telnet 凭据密文整批复用，避免每台设备重复加密
    password_enc = "" if protocol == "snmp" else encrypt_value(password)
    enable_password_enc = (
        "" if protocol == "snmp" else encrypt_value(enable_password)
    )

    def scan(host: str):
        try:
            if protocol == "snmp":
                result = scan_device(host, protocol, port, community=community)
            else:
                result = scan_device(
                    host, protocol, port, username, password, enable_password
                )
            return host, result, None
        except Exception as exc:
            return host, None, str(exc)

    # 按任务配置的并发数同时探测目标；每个目标内部再按候选厂商串行尝试
    max_workers = clamp_discover_concurrency(
        getattr(scheduled_task, "discover_concurrency", None)
    )
    total = 0
    succeeded = 0
    failed = 0
    skipped = 0
    error_samples: list[str] = []
    # 已在设备管理或自动发现列表中的 IP 不再重复探测；主机名不参与比对
    existing_ips = _existing_discovery_ips(db)

    def iter_pending_hosts() -> Iterator[str]:
        nonlocal skipped
        for host in iter_discover_targets(targets_text):
            ip_key = _parse_ip_key(host)
            if ip_key is not None and ip_key in existing_ips:
                skipped += 1
                continue
            yield host

    host_iter = iter_pending_hosts()
    executor = ThreadPoolExecutor(max_workers=max_workers)
    pending = set()
    exhausted = False

    def submit_next() -> bool:
        nonlocal total, exhausted
        if exhausted:
            return False
        try:
            host = next(host_iter)
        except StopIteration:
            exhausted = True
            return False
        total += 1
        pending.add(executor.submit(scan, host))
        return True

    try:
        # 保持最多 2 倍并发数的运行 / 等待任务，大网段按窗口持续提交，避免一次性创建大量任务
        while len(pending) < max_workers * 2 and submit_next():
            pass
        while pending:
            done, pending = wait(pending, return_when=FIRST_COMPLETED)
            for future in done:
                host, result, error = future.result()
                if result is None:
                    failed += 1
                    if len(error_samples) < 5:
                        error_samples.append(error or f"{host} 自动发现失败")
                    continue
                succeeded += 1
                existing = (
                    db.query(DiscoveredDevice)
                    .filter(DiscoveredDevice.host == result.host)
                    .first()
                )
                if existing is None:
                    existing = DiscoveredDevice(host=result.host)
                    db.add(existing)
                existing.task_id = scheduled_task.id
                existing.task_name = scheduled_task.name
                existing.protocol = result.protocol
                existing.port = result.port
                existing.name = result.name
                existing.vendor = result.vendor
                existing.model = result.model
                # SNMP 发现不保存登录凭据，SSH / Telnet 保存凭据方便加入设备管理时复用
                existing.username = "" if protocol == "snmp" else username
                existing.password_enc = password_enc
                existing.enable_password_enc = enable_password_enc
                existing.discovered_at = utcnow()
            while len(pending) < max_workers * 2 and submit_next():
                pass
    finally:
        executor.shutdown(wait=True, cancel_futures=True)
    db.commit()

    status = "success" if failed == 0 else ("partial" if succeeded else "failed")
    message = f"发现 {succeeded} 台，失败 {failed} 台"
    if skipped:
        message += f"，跳过已存在 {skipped} 台"
    if error_samples:
        message += "；" + "；".join(error_samples)
    return {
        "status": status,
        "total": total,
        "succeeded": succeeded,
        "failed": failed,
        "skipped": skipped,
        "message": message,
    }
