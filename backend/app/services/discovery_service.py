"""设备自动发现：解析扫描目标并按厂商驱动读取设备名称、厂商、型号等信息。"""

from __future__ import annotations

import ipaddress
import logging
import re
import socket
import time
from collections.abc import Iterator
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass

from app.core.crypto import decrypt_value, encrypt_value
from app.drivers.registry import VENDORS, get_vendor_meta, mock_enabled
from app.drivers.ssh_compat import enable_legacy_ssh_algorithms
from app.models import Device, ScheduledTask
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
    """收集设备管理中的 IP，扫描前用于跳过已存在的设备。"""
    ips: set[str] = set()
    for (host,) in db.query(Device.host).all():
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


def _strip_test_suffix(name: str) -> str:
    """自动发现设备名去掉末尾的 .test 域名后缀（不区分大小写）。"""
    text = (name or "").strip()
    if text.lower().endswith(".test"):
        return text[: -len(".test")].strip()
    return text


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
    # 自动发现新设备名称只去掉末尾 .test 后缀，避免带出测试域名
    name = _strip_test_suffix(name)

    model_patterns: list[str] = []
    if vendor == "huawei_vrp":
        model_patterns.extend(
            [
                # 华为云引擎 YunShan OS：末行 "HUAWEI CloudEngine S8700-6" 给出完整型号
                r"HUAWEI\s+CloudEngine\s+([A-Za-z0-9][A-Za-z0-9\-/]*)",
                # sysDescr 首行直接给完整型号，如 "S5735-L48T4X-A2 \r\nHuawei Versatile..."
                r"^[ \t]*((?:S|AR|NE|CE|USG|AC|AP|ME|CX|ATN)[A-Za-z0-9\-/]+)[ \t]*\r?$",
                r"HUAWEI\s+((?:S|AR|NE|CE|USG|AC|AP|ME|CX|ATN)[A-Za-z0-9\-/]+)\s",
                r"VRP.*?\(([A-Za-z0-9\-/]+)\s+V\d",
                # 兼容 YunShan OS 的 "Version 1.24.1.1 (S8700 V600R024C10SPC500)" 系列兜底
                r"Version\s+\S+\s+\(([A-Za-z0-9\-/]+)\s+V\d",
            ]
        )
    elif vendor == "h3c_comware":
        model_patterns.extend(
            [
                # sysDescr 首行直接给完整型号时优先提取
                r"^[ \t]*((?:S|MSR|SR|CR|ER|WA|WX|LS|SecPath|CE)[A-Za-z0-9\-/]+)[ \t]*\r?$",
                r"H3C\s+((?:S|MSR|SR|CR|ER|WA|WX|LS|SecPath|CE)[A-Za-z0-9\-/]+)",
                # 兼容 "H3C MSR 36-20" / "H3C SecPath F1000-AK..." 中间带空格的部分型号
                r"H3C\s+((?:MSR|SecPath)\s+[A-Za-z0-9\-/]+)",
                r"Comware.*?\s+([A-Z]\d[A-Za-z0-9\-/]+)\s",
            ]
        )
    elif vendor in ("ruijie_os",):
        model_patterns.extend(
            [
                # Ruijie 型号通常以 RG- 开头，可能出现在 "Ruijie Networks ..." 之后或实体描述中
                r"\b(RG-[A-Za-z0-9\-/]+)",
                r"Ruijie\s+(RG-[A-Za-z0-9\-/]+|[A-Za-z]*\d[A-Za-z0-9\-/]+)",
                r"Model\s+([A-Za-z0-9\-/]+)",
            ]
        )
    elif vendor in ("zte_zxros",):
        model_patterns.extend(
            [
                r"ZXR10\s+([A-Za-z0-9\-/]+)",
                r"ZTE\s+(?:ZXR10\s+)?([A-Za-z0-9][A-Za-z0-9\-/]+)",
                r"Model\s*[:：]\s*([A-Za-z0-9\-/]+)",
            ]
        )
    elif vendor in ("cisco_ios", "cisco_nxos"):
        model_patterns.extend(
            [
                r"cisco\s+([A-Za-z0-9][A-Za-z0-9\-/]+)\s+\([^)]*\)\s+processor",
                # NX-OS 机框行如 "cisco Nexus9000 C9504 (4 Slot) Chassis"
                r"cisco\s+Nexus\d*\s+([A-Za-z0-9][A-Za-z0-9\-/]*\d[A-Za-z0-9\-/]*)(?:\s+\([^)]*\))?\s+[Cc]hassis",
                r"cisco\s+Nexus\d*\s+([A-Za-z0-9][A-Za-z0-9\-/]*\d[A-Za-z0-9\-/]*)",
                # ENTITY-MIB 机框描述常含完整型号，如 "Cisco Systems, Inc. WS-C4500X-16 2 slot switch"
                r"Cisco\s+Systems,?\s+Inc\.?\s+(?=[A-Za-z0-9\-/]*\d)([A-Za-z0-9][A-Za-z0-9\-/]+)",
                r"Cisco\s+IOS(?:\s+XT|\s+XE|\s+XR)?\s+Software\s*,\s*([A-Za-z0-9\-/]+)\s+Software",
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
                # 兼容实体描述无逗号/Inc 的格式，如 "Juniper Networks EX4300-48T chassis"
                r"Juniper\s+Networks(?:,?\s*Inc\.?)?\s+((?:EX|MX|QFX|PTX|SRX|ACX|NFX|VMX)[A-Za-z0-9\-/]+)",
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


# ENTITY-MIB entPhysicalClass=3 表示 chassis（机框/整机）
_ENT_CLASS_CHASSIS = "3"
# ENTITY-MIB 中可能承载整机型号的非机框实体类型：backplane / container / stack
_ENT_CLASS_MODEL_FALLBACKS = ("3", "4", "5", "11")
# 明显不是整机型号来源的实体类型：powerSupply / fan / sensor / port
_ENT_CLASS_NON_CHASSIS = ("6", "7", "8", "10")
# 设备型号占位符（忽略大小写），避免把 N/A、unknown 等写入设备管理
_INVALID_MODEL_VALUES = {
    "",
    "-",
    "--",
    "0",
    "n/a",
    "na",
    "n.a.",
    "none",
    "null",
    "unknown",
    "not available",
    "not applicable",
    "not-supported",
    "undefined",
}
_INVALID_MODEL_PATTERN = re.compile(
    r"^(?:n/?a|none|null|unknown|not available|not applicable|not-supported|undefined|-+)$",
    re.IGNORECASE,
)


def _clean_model(value: str) -> str:
    """清洗实体型号：去掉首尾空白/引号并过滤 N/A、unknown 等占位值。"""
    text = re.sub(r"\s+", " ", (value or "").replace("\x00", "")).strip()
    text = text.strip("\"'").strip()
    if text.lower() in _INVALID_MODEL_VALUES:
        return ""
    # 部分设备返回 "N/A / N/A" 等组合占位符，逐段判断
    parts = [part.strip() for part in re.split(r"[\s/,;|]+", text) if part.strip()]
    if parts and all(_INVALID_MODEL_PATTERN.fullmatch(part) for part in parts):
        return ""
    return text


def _entity_index_key(row: dict) -> tuple:
    """实体索引数值优先排序，非数字索引按字符串兜底。"""
    index = str(row.get("index", ""))
    try:
        return (0, int(index), "")
    except ValueError:
        return (1, 0, index)


def _entity_sort_key(row: dict) -> tuple:
    """顶层实体（containedIn=0/空）优先，其余按实体索引升序。"""
    contained = str(row.get("contained_in", "")).strip()
    return (0 if contained in ("", "0") else 1, _entity_index_key(row))


def _build_entity_rows(entity_values: dict[str, dict[str, str]]) -> list[dict]:
    """把 ENTITY-MIB 各列遍历结果按实体索引合并成行。"""
    from app.services.snmp_client import (
        OID_ENT_PHYSICAL_CLASS_COLUMN,
        OID_ENT_PHYSICAL_CONTAINED_IN_COLUMN,
        OID_ENT_PHYSICAL_DESCR_COLUMN,
        OID_ENT_PHYSICAL_MODEL_COLUMN,
        OID_ENT_PHYSICAL_NAME_COLUMN,
    )

    column_fields = {
        OID_ENT_PHYSICAL_CLASS_COLUMN: "class",
        OID_ENT_PHYSICAL_MODEL_COLUMN: "model",
        OID_ENT_PHYSICAL_DESCR_COLUMN: "descr",
        OID_ENT_PHYSICAL_NAME_COLUMN: "name",
        OID_ENT_PHYSICAL_CONTAINED_IN_COLUMN: "contained_in",
    }
    rows: dict[str, dict] = {}
    for column_oid, field in column_fields.items():
        values = entity_values.get(column_oid) or {}
        prefix = column_oid + "."
        for oid, value in values.items():
            if not oid.startswith(prefix):
                continue
            index = oid[len(prefix) :]
            row = rows.setdefault(index, {"index": index})
            row[field] = (value or "").strip()
    return list(rows.values())


def _select_primary_entity(rows: list[dict]) -> dict | None:
    """选择用于识别型号的主实体：优先 chassis，其次顶层非子卡/端口实体。"""
    if not rows:
        return None
    chassis_rows = [
        row for row in rows if str(row.get("class", "")).strip() == _ENT_CLASS_CHASSIS
    ]
    if chassis_rows:
        return sorted(chassis_rows, key=_entity_sort_key)[0]
    root_rows = [
        row
        for row in rows
        if str(row.get("contained_in", "")).strip() in ("", "0")
    ]
    candidates = root_rows or rows
    filtered = [
        row
        for row in candidates
        if str(row.get("class", "")).strip() not in _ENT_CLASS_NON_CHASSIS
    ]
    if filtered:
        return sorted(filtered, key=_entity_sort_key)[0]
    return None


def _first_entity_descr(rows: list[dict]) -> str:
    """取主实体或索引最小实体的描述，兼容旧版只读 entPhysicalDescr.1 的行为。"""
    for row in sorted(rows, key=_entity_sort_key):
        descr = (row.get("descr") or "").strip()
        if descr:
            return descr
    return ""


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
        ENTITY_PHYSICAL_COLUMNS,
        OID_ENT_PHYSICAL_DESCR,
        OID_ENT_PHYSICAL_MODEL,
        OID_SYS_DESCR,
        OID_SYS_NAME,
        OID_SYS_OBJECT_ID,
        SCALAR_SNMP_OIDS,
        SnmpError,
        snmp_get_available,
        snmp_walk,
    )

    if not community:
        raise RuntimeError("自动发现任务未配置 SNMP 团体名")
    timeout = max(1.5, min(float(settings.device_connect_timeout or 10), 5.0))
    try:
        values = snmp_get_available(
            host,
            community,
            SCALAR_SNMP_OIDS,
            port=port,
            timeout=timeout,
        )
    except SnmpError as exc:
        # snmp_client 的错误信息已包含 host:port，避免重复拼接
        raise RuntimeError(str(exc)) from exc
    sys_descr = values.get(OID_SYS_DESCR, "")
    sys_name = values.get(OID_SYS_NAME, "")
    sys_object_id = values.get(OID_SYS_OBJECT_ID, "")
    # 设备名称统一取通用 SNMPv2-MIB::sysName.0（1.3.6.1.2.1.1.5.0），缺失时回退管理地址；
    # 新发现设备名称去掉末尾 .test 后缀（不影响设备管理中已有记录）
    device_name = _strip_test_suffix(sys_name) or host
    if not any((sys_descr, sys_name, sys_object_id)):
        raise RuntimeError(f"{host}:{port} 未返回可用的 SNMP 设备信息")

    # 遍历 ENTITY-MIB 实体表：仅读取索引 1 容易拿到子卡/电源/风扇型号，
    # 这里读取整表并按 entPhysicalClass 选择 chassis 实体。ENTITY-MIB 为可选信息，
    # 遍历失败不阻断基础发现，统一限定总耗时避免慢设备拖长扫描。
    entity_values: dict[str, dict[str, str]] = {}
    walk_deadline = time.monotonic() + max(2.0, min(timeout * 2.0, 6.0))
    for column_oid in ENTITY_PHYSICAL_COLUMNS:
        if time.monotonic() >= walk_deadline:
            break
        try:
            entity_values[column_oid] = snmp_walk(
                host,
                community,
                column_oid,
                port=port,
                timeout=timeout,
                deadline=walk_deadline,
            )
        except SnmpError as exc:
            logger.debug("SNMP 遍历 %s ENTITY-MIB 列 %s 失败: %s", host, column_oid, exc)
            if "超时" in str(exc):
                break
    rows = _build_entity_rows(entity_values)
    primary = _select_primary_entity(rows)

    # 不支持 GETNEXT/GETBULK 的设备退回旧逻辑，直接 GET 实体索引 1
    legacy_values: dict[str, str] = {}
    if not rows:
        try:
            legacy_values = snmp_get_available(
                host,
                community,
                (OID_ENT_PHYSICAL_DESCR, OID_ENT_PHYSICAL_MODEL),
                port=port,
                timeout=timeout,
            )
        except SnmpError as exc:
            logger.debug("SNMP 读取 %s 旧版实体信息失败: %s", host, exc)

    entity_descr = (primary or {}).get("descr", "").strip()
    if not entity_descr:
        entity_descr = _first_entity_descr(rows) or legacy_values.get(
            OID_ENT_PHYSICAL_DESCR, ""
        )
    # sysDescr 与主实体描述一起参与厂商识别，避免子卡描述干扰厂商判断
    vendor = _vendor_from_snmp(f"{sys_descr} {entity_descr}", sys_object_id)
    parse_text = "\n".join(filter(None, [sys_descr, entity_descr]))
    info = parse_device_info(vendor, parse_text, sys_name)

    # 型号优先级：chassis 实体的 entPhysicalModelName > sysDescr 解析
    # > 其他整机类实体型号 > 旧版索引 1 的 entPhysicalModelName
    model = _clean_model((primary or {}).get("model", ""))
    if not model:
        model = _clean_model(info["model"])
    if not model:
        for row in sorted(rows, key=_entity_sort_key):
            if str(row.get("class", "")).strip() in _ENT_CLASS_MODEL_FALLBACKS:
                candidate = _clean_model(row.get("model", ""))
                if candidate:
                    model = candidate
                    break
    if not model and not legacy_values:
        # 遍历结果缺少可用型号时补读索引 1，兼容 GETNEXT 结果不完整的设备
        try:
            legacy_values = snmp_get_available(
                host,
                community,
                (OID_ENT_PHYSICAL_DESCR, OID_ENT_PHYSICAL_MODEL),
                port=port,
                timeout=timeout,
            )
        except SnmpError as exc:
            logger.debug("SNMP 读取 %s 旧版实体信息失败: %s", host, exc)
    if not model:
        model = _clean_model(legacy_values.get(OID_ENT_PHYSICAL_MODEL, ""))

    raw_values = dict(values)
    for column_values in entity_values.values():
        raw_values.update(column_values)
    raw_values.update(legacy_values)
    raw_output = "\n".join(
        f"{key}={value}" for key, value in raw_values.items() if value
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


def scan_device_with_fallback(
    host: str,
    snmp_port: int,
    ssh_port: int,
    telnet_port: int,
    community: str,
    username: str,
    password: str,
    enable_password: str = "",
) -> ScanResult:
    """SNMP + CLI 混合发现：优先 SNMP，SNMP 失败（报错、超时或未识别厂商）后使用 SSH，SSH 失败后使用 Telnet。

    任一级成功即返回该级 ScanResult（protocol / port 为实际成功通道），
    三级全部失败时抛错并在消息中汇总三级失败原因，全部写入任务运行记录。
    """
    settings = get_runtime_settings()
    errors: list[str] = []
    # 第一级：SNMP v2c 读取基础信息；返回结果必须能识别厂商才算成功，否则交给 CLI 继续尝试
    try:
        result = _scan_device_snmp(host, snmp_port, community, settings)
        if (result.vendor or "").strip():
            return result
        errors.append("SNMP 失败：未能识别设备厂商")
    except Exception as exc:
        errors.append(f"SNMP 失败：{exc}")
    # 第二级：SSH 登录（内部沿用 SSHDetect 自动识别厂商 + 候选厂商依次尝试）
    try:
        return scan_device(
            host, "ssh", ssh_port, username, password, enable_password
        )
    except Exception as exc:
        errors.append(f"SSH 失败：{exc}")
    # 第三级：Telnet 登录（内部沿用候选厂商依次尝试）
    try:
        return scan_device(
            host, "telnet", telnet_port, username, password, enable_password
        )
    except Exception as exc:
        errors.append(f"Telnet 失败：{exc}")
    raise RuntimeError(f"{host} 自动发现失败：" + "；".join(errors))


# 设备名称最大长度与 Device.name 字段一致
DEVICE_NAME_MAX_LENGTH = 128


def _unique_device_name(name: str, existing_names: set[str]) -> str:
    """重名设备自动追加 -重名 后缀（-重名、-重名2、-重名3…），并保证不超过名称长度上限。"""
    if name not in existing_names:
        return name
    suffix = "重名"
    index = 1
    while True:
        if index > 1:
            suffix = f"重名{index}"
        candidate = f"{name}-{suffix}"
        if len(candidate) > DEVICE_NAME_MAX_LENGTH:
            candidate = f"{name[: DEVICE_NAME_MAX_LENGTH - len(suffix) - 1]}-{suffix}"
        if candidate not in existing_names:
            return candidate
        index += 1


def _resolve_discover_device_config(scheduled_task: ScheduledTask) -> dict:
    """解析自动发现设备加入设备管理的配置，并校验区域 / 类型仍属于可选范围。"""
    settings = get_runtime_settings()
    region = (getattr(scheduled_task, "discover_region", "") or "").strip()
    device_type = (getattr(scheduled_task, "discover_device_type", "") or "").strip()
    if not region or region not in settings.device_region_list:
        raise RuntimeError(
            f"自动发现任务未配置有效的设备区域：{region or '空'}，请编辑任务重新选择"
        )
    if not device_type or device_type not in settings.device_type_list:
        raise RuntimeError(
            f"自动发现任务未配置有效的设备类型：{device_type or '空'}，请编辑任务重新选择"
        )
    return {"region": region, "device_type": device_type}


def run_discover_task(db, scheduled_task: ScheduledTask) -> dict:
    """执行一次设备自动发现任务，扫描成功后直接把设备写入设备管理并返回汇总信息。"""
    targets_text = scheduled_task.discover_targets or ""
    validate_discover_targets(targets_text)
    protocol = (scheduled_task.discover_protocol or "ssh").lower()
    default_port = {"snmp": 161, "telnet": 23}.get(protocol, 22)
    port = int(scheduled_task.discover_port or default_port)
    # 混合协议与 SNMP 单协议都需要读取团体名
    is_mixed = protocol == "snmp+cli"
    is_snmp_like = protocol == "snmp" or is_mixed
    # snmp+cli 的 SSH / Telnet 端口：用于对应阶段扫描，也是命中后写入设备管理的登录端口（旧任务缺省时按默认 22 / 23）
    ssh_port = int(getattr(scheduled_task, "discover_ssh_port", None) or 22)
    telnet_port = int(getattr(scheduled_task, "discover_telnet_port", None) or 23)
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
    if is_snmp_like:
        community = decrypt_value(
            getattr(scheduled_task, "discover_community_enc", "") or ""
        )
        if not community:
            raise RuntimeError("自动发现任务未配置 SNMP 团体名")
    if (not is_snmp_like or is_mixed) and (not username or not password):
        # SSH / Telnet 单协议与 snmp+cli 的 CLI 回退阶段都需要登录账号与密码
        raise RuntimeError("自动发现任务未配置登录账号或密码")
    classification = _resolve_discover_device_config(scheduled_task)
    # 设备管理登录协议 / 端口：仅纯 SNMP 单协议使用任务单独选择的登录协议 / 端口（snmp+cli 不再读取这两个字段）
    device_protocol = "ssh"
    device_port = 22
    if protocol == "snmp":
        device_protocol = (
            getattr(scheduled_task, "discover_login_protocol", "") or "ssh"
        ).lower()
        if device_protocol not in ("ssh", "telnet"):
            device_protocol = "ssh"
        device_port = int(
            getattr(scheduled_task, "discover_login_port", 0)
            or (22 if device_protocol == "ssh" else 23)
        )
    if protocol == "snmp":
        # SNMP 扫描不携带登录凭据，设备管理登录配置取任务单独填写的字段
        device_username = (
            getattr(scheduled_task, "discover_login_username", "") or ""
        ).strip()
        device_password = decrypt_value(
            getattr(scheduled_task, "discover_login_password_enc", "") or ""
        )
        device_enable_password = decrypt_value(
            getattr(scheduled_task, "discover_login_enable_password_enc", "") or ""
        )
        if not device_username or not device_password:
            raise RuntimeError("自动发现任务未配置设备管理登录账号或密码")
        description_suffix = "（SNMP 发现）"
    elif is_mixed:
        # SNMP + CLI：三级共用同一套 CLI 登录凭据；SNMP 命中按 ssh + discover_ssh_port 加入（无需再单独选登录协议 / 端口）
        device_protocol = "ssh"
        device_port = ssh_port
        device_username = username
        device_password = password
        device_enable_password = enable_password
        description_suffix = "（SNMP + CLI 发现）"
    else:
        # SSH / Telnet 扫描凭据可直接登录设备管理，沿用扫描协议、端口与凭据
        device_protocol = protocol
        device_port = port
        device_username = username
        device_password = password
        device_enable_password = enable_password
        description_suffix = ""
    # 设备管理凭据密文整批复用，避免每台设备重复加密
    password_enc = encrypt_value(device_password)
    enable_password_enc = encrypt_value(device_enable_password)
    description = (
        f"自动发现任务：{scheduled_task.name}" if scheduled_task.name else "自动发现"
    ) + description_suffix

    def resolve_device_login(result: ScanResult) -> tuple[str, int]:
        """按实际成功的扫描通道决定写入设备管理的登录协议与端口。

        - snmp+cli 且 SNMP 或 SSH 命中：ssh + 配置的 SSH 端口（旧任务残留的 discover_login_protocol / discover_login_port 不再读取）；
        - snmp+cli 且 Telnet 命中：telnet + 配置的 Telnet 端口；
        - 其他单协议任务：保持原有固定写入的协议 / 端口。
        """
        if not is_mixed:
            return device_protocol, device_port
        if (result.protocol or "").lower() == "telnet":
            return "telnet", telnet_port
        return "ssh", ssh_port

    def scan(host: str):
        try:
            if protocol == "snmp":
                result = scan_device(host, protocol, port, community=community)
            elif is_mixed:
                # SNMP + CLI：优先 SNMP，失败（含未识别厂商）后依次回退 SSH、Telnet
                result = scan_device_with_fallback(
                    host,
                    port,
                    ssh_port,
                    telnet_port,
                    community,
                    username,
                    password,
                    enable_password,
                )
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
    # 所有失败原因（扫描失败 + 加入失败）都写入运行记录，不再截断
    errors: list[str] = []
    # 已在设备管理中的 IP 不再重复探测；主机名不参与比对
    existing_ips = _existing_discovery_ips(db)
    # 设备名称唯一：运行内维护已有名称集合，重名自动追加 -重名 后缀
    existing_names = {row[0] for row in db.query(Device.name).all()}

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
                    errors.append(error or f"{host} 自动发现失败")
                    continue
                # 扫描成功后直接写入设备管理：校验厂商、区域类型，并处理名称冲突
                vendor = (result.vendor or "").strip()
                name = (result.name or "").strip() or result.host
                if not vendor:
                    failed += 1
                    errors.append(f"{result.host} 缺少设备厂商，未加入设备管理")
                    continue
                try:
                    get_vendor_meta(vendor)
                    if vendor == "mock" and not mock_enabled():
                        raise RuntimeError("Mock 驱动未启用，请选择真实厂商")
                except Exception as exc:
                    failed += 1
                    errors.append(f"{result.host} 无法加入设备管理：{exc}")
                    continue
                device_name = _unique_device_name(name, existing_names)
                # 混合协议按实际成功通道写入设备管理登录协议与端口，其余协议保持固定写入
                actual_protocol, actual_port = resolve_device_login(result)
                device = Device(
                    name=device_name,
                    host=result.host,
                    port=actual_port,
                    vendor=vendor,
                    region=classification["region"],
                    device_type=classification["device_type"],
                    protocol=actual_protocol,
                    source="discovery",
                    username=device_username,
                    password_enc=password_enc,
                    enable_password_enc=enable_password_enc,
                    model=result.model or "",
                    description=description,
                )
                try:
                    # 每台设备单独提交，单条写入失败时回滚该条，不影响已成功加入的设备
                    db.add(device)
                    db.commit()
                except Exception as exc:
                    db.rollback()
                    failed += 1
                    errors.append(f"{result.host} 设备保存失败：{exc}")
                    continue
                succeeded += 1
                existing_names.add(device_name)
            while len(pending) < max_workers * 2 and submit_next():
                pass
    finally:
        executor.shutdown(wait=True, cancel_futures=True)
    db.commit()

    status = "success" if failed == 0 else ("partial" if succeeded else "failed")
    message = f"发现并加入 {succeeded} 台，失败 {failed} 台"
    if skipped:
        message += f"，跳过已存在 {skipped} 台"
    if errors:
        message += "；" + "；".join(errors)
    return {
        "status": status,
        "total": total,
        "succeeded": succeeded,
        "failed": failed,
        "skipped": skipped,
        "message": message,
    }
