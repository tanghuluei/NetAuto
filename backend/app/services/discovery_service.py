"""设备自动发现：解析扫描目标并按厂商驱动读取设备名称、厂商、型号等信息。"""

from __future__ import annotations

import ipaddress
import logging
import os
import re
import socket
import struct
import subprocess
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ALL_COMPLETED, FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
from functools import lru_cache

from app.core.crypto import decrypt_value, encrypt_value
from app.drivers.registry import get_vendor_meta, mock_enabled
from app.drivers.ssh_compat import enable_legacy_ssh_algorithms
from app.models import Device, ScheduledTask
from app.services.concurrency import (
    DEFAULT_TASK_CONCURRENCY,
    MAX_TASK_CONCURRENCY,
    clamp_task_concurrency,
    global_concurrency_slot,
)
from app.services.settings_service import get_runtime_settings

logger = logging.getLogger(__name__)

# 自动发现并发数：默认 20，与其余并发业务一致，上限 32
DEFAULT_DISCOVER_CONCURRENCY = DEFAULT_TASK_CONCURRENCY
MAX_DISCOVER_CONCURRENCY = MAX_TASK_CONCURRENCY
# 单次自动发现任务最多展开的目标数量上限，防止超大网段一次性扫描拖垮服务
MAX_DISCOVER_TARGETS = 65536
# 当前进程内正在执行的自动发现任务集合，用于拒绝同一任务的并发重复执行
_ACTIVE_DISCOVER_TASKS: set[int] = set()
_ACTIVE_DISCOVER_LOCK = threading.Lock()


def clamp_discover_concurrency(value: int | None) -> int:
    """规范化自动发现并发数：非法值回退默认值，低于 1 自动取 1，高于 32 自动取 32。"""
    return clamp_task_concurrency(value, default=DEFAULT_DISCOVER_CONCURRENCY)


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


def _count_discover_targets(text: str) -> int:
    """统计展开并去重后的目标数量，超过上限时立即报错。"""
    count = 0
    seen: set[str] = set()
    for token in _split_discover_tokens(text):
        for host in _iter_token_hosts(token):
            if host in seen:
                continue
            seen.add(host)
            count += 1
            if count > MAX_DISCOVER_TARGETS:
                raise ValueError(
                    f"扫描目标数量超过上限 {MAX_DISCOVER_TARGETS}，请缩小扫描网段或范围"
                )
    return count


def validate_discover_targets(text: str) -> None:
    """校验扫描目标配置语法并限制最大目标数量，防止误填超大网段。"""
    _count_discover_targets(text)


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


# SSH / Telnet 自动发现前的 ICMP 连通性探测：发送 3 个包，单包等待 1 秒
_DISCOVER_PING_COUNT = 3
_DISCOVER_PING_REPLY_TIMEOUT = 1.0


class _PingUnreachable(RuntimeError):
    """目标 IP 经 ICMP ping 3 个包均不通时直接终止后续 SSH / Telnet 探测。"""


def _icmp_checksum(data: bytes) -> int:
    """计算 ICMP 报文校验和。"""
    if len(data) % 2:
        data += b"\x00"
    total = sum(struct.unpack(f"!{len(data) // 2}H", data))
    total = (total >> 16) + (total & 0xFFFF)
    total += total >> 16
    return (~total) & 0xFFFF


def _build_icmp_echo_request(identifier: int, sequence: int, payload: bytes) -> bytes:
    """构造 ICMP Echo Request 报文。"""
    header = struct.pack("!BBHHH", 8, 0, 0, identifier, sequence)
    checksum = _icmp_checksum(header + payload)
    return struct.pack("!BBHHH", 8, 0, checksum, identifier, sequence) + payload


def _native_ping_host(host: str, count: int, timeout: float) -> bool | None:
    """使用 ICMP 原始套接字探测主机，返回 None 表示需回退系统 ping。

    低完整性进程（如带 Low Mandatory Level 标签的虚拟环境）调用系统 ping 子进程时，
    Windows 会拒绝 ICMP 发送并返回“传输失败”，而原始套接字在同进程中仍可正常收发。
    """
    try:
        target = socket.gethostbyname(host)
    except OSError:
        return False
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_ICMP)
    except OSError as exc:
        logger.debug("创建 ICMP 原始套接字失败，回退系统 ping: %s", exc)
        return None
    try:
        identifier = os.getpid() & 0xFFFF
        for sequence in range(1, count + 1):
            payload = b"NetAuto" + struct.pack("!H", sequence) + os.urandom(8)
            packet = _build_icmp_echo_request(identifier, sequence, payload)
            try:
                sock.sendto(packet, (target, 0))
            except OSError as exc:
                logger.debug("ICMP 原始套接字发送失败，回退系统 ping: %s", exc)
                return None
            deadline = time.monotonic() + timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                sock.settimeout(remaining)
                try:
                    data, address = sock.recvfrom(2048)
                except OSError:
                    # 超时或收到目标不可达等 ICMP 错误，继续尝试下一个包
                    break
                if address[0] != target or len(data) < 8:
                    continue
                # Windows / Linux 原始套接字收到的数据包含 IPv4 头，按 IHL 跳过
                if data[0] >> 4 == 4:
                    header_len = (data[0] & 0x0F) * 4
                    if len(data) < header_len + 8:
                        continue
                    icmp = data[header_len:]
                else:
                    icmp = data
                icmp_type, icmp_code, _, reply_id, reply_seq = struct.unpack(
                    "!BBHHH", icmp[:8]
                )
                if (
                    icmp_type == 0
                    and icmp_code == 0
                    and reply_id == identifier
                    and reply_seq == sequence
                    and icmp[8:] == payload
                ):
                    return True
        return False
    finally:
        sock.close()


def _system_ping_host(host: str, count: int) -> bool:
    """回退调用系统 ping 发送 count 个 ICMP 包，任一响应即视为连通。"""
    reply_timeout_ms = int(_DISCOVER_PING_REPLY_TIMEOUT * 1000)
    if os.name == "nt":
        command = ["ping", "-n", str(count), "-w", str(reply_timeout_ms), host]
    else:
        command = [
            "ping",
            "-c",
            str(count),
            "-W",
            str(int(_DISCOVER_PING_REPLY_TIMEOUT)),
            host,
        ]
    try:
        completed = subprocess.run(
            command,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=float(count) * (_DISCOVER_PING_REPLY_TIMEOUT + 1.0) + 2.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        # 缺少 ping 命令或命令执行超时均按不可达处理
        logger.debug("ping %s 执行失败: %s", host, exc)
        return False
    return completed.returncode == 0


def _ping_host(host: str, count: int = _DISCOVER_PING_COUNT) -> bool:
    """发送 count 个 ICMP 包探测主机，任一响应即视为连通；优先原生套接字，失败回退系统 ping。"""
    native_result = _native_ping_host(host, count, _DISCOVER_PING_REPLY_TIMEOUT)
    if native_result is not None:
        return native_result
    return _system_ping_host(host, count)


def _ensure_ping_reachable(host: str) -> None:
    """ping 3 个包均无响应时直接抛出 IP不通，阻止后续 SSH / Telnet 连接。"""
    if not _ping_host(host, _DISCOVER_PING_COUNT):
        raise _PingUnreachable(f"{host} IP不通")


def _port_open(host: str, port: int, timeout: float) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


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


def _is_model_candidate(value: str) -> bool:
    """型号候选必须包含数字，过滤纯单词、占位符等非型号值。"""
    text = (value or "").strip()
    if len(text) < 3 or len(text) > 128:
        return False
    return bool(re.search(r"\d", text))


def _collect_model_candidates(
    patterns: list[tuple[int, str, bool]], text: str
) -> list[tuple[int, str]]:
    """按模式收集型号候选；优先级越高代表来源越可信。

    第三个元素为 True 时只取首个匹配，避免 show inventory 等输出中的
    光模块、电源、风扇等子部件型号干扰整机型号。
    """
    candidates: list[tuple[int, str]] = []
    for priority, pattern, first_only in patterns:
        for match in re.finditer(pattern, text, re.IGNORECASE | re.MULTILINE):
            value = _clean_model(match.group(1) or "")
            if _is_model_candidate(value):
                candidates.append((priority, value))
                if first_only:
                    break
    return candidates


def _select_best_model(candidates: list[tuple[int, str]]) -> str:
    """优先取高可信来源，同来源下取更长的完整型号（避免只取到系列）。"""
    best = ""
    best_key: tuple[int, int, int] | None = None
    for index, (priority, value) in enumerate(candidates):
        key = (priority, len(value), -index)
        if best_key is None or key > best_key:
            best_key = key
            best = value
    return best


def parse_device_info(vendor: str, output: str, prompt: str = "") -> dict[str, str]:
    """从设备回显解析名称与型号，无法解析的字段保持空串。"""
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

    # 型号候选模式：(优先级, 正则, 是否只取首个匹配)
    # 优先级：显式字段 > 厂商硬件行 > 通用整行 > 版本串系列兜底。
    model_patterns: list[tuple[int, str, bool]] = []
    if vendor == "huawei_vrp":
        model_patterns.extend(
            [
                # display device manuinfo / display device 的显式字段最可靠
                (100, r"^\s*DEVICE_NAME\s*[:：]\s*(\S+)", True),
                (100, r"^\s*Board\s+Type\s*[:：]\s*(\S+)", True),
                (90, r"^\s*(?:Slot|MPU|LPU|Board)\s*\d*\s*[:：]\s*([A-Za-z0-9][A-Za-z0-9\-/]*)", True),
                # 华为云引擎 YunShan OS：末行 "HUAWEI CloudEngine S8700-6" 给出完整型号
                (80, r"HUAWEI\s+CloudEngine\s+([A-Za-z0-9][A-Za-z0-9\-/]*)", False),
                # 带空格的产品线型号，如 "HUAWEI AirEngine 5760-10" / "HUAWEI NetEngine 8000 M1A"
                (80, r"HUAWEI\s+((?:AirEngine|NetEngine)\s+[A-Za-z0-9][A-Za-z0-9\-/]*)", False),
                # sysDescr 首行直接给完整型号，如 "S5735-L48T4X-A2 \r\nHuawei Versatile..."
                (70, r"^[ \t]*((?:S|AR|NE|CE|USG|AC|AP|ME|CX|ATN)[A-Za-z0-9\-/]*\d[A-Za-z0-9\-/]*)[ \t]*\r?$", False),
                (80, r"HUAWEI\s+((?:S|AR|NE|CE|USG|AC|AP|ME|CX|ATN)[A-Za-z0-9\-/]*\d[A-Za-z0-9\-/]*)\s", False),
                # 版本串里的系列名只作兜底，避免把 S5735 当成完整型号
                (20, r"VRP.*?\(([A-Za-z0-9\-/]+)\s+V\d", False),
                (20, r"Version\s+\S+\s+\(([A-Za-z0-9\-/]+)\s+V\d", False),
            ]
        )
    elif vendor == "h3c_comware":
        model_patterns.extend(
            [
                # display device manuinfo / display device 的显式字段最可靠
                (100, r"^\s*DEVICE_NAME\s*[:：]\s*(\S+)", True),
                (100, r"^\s*Board\s+Type\s*[:：]\s*(\S+)", True),
                (90, r"^\s*(?:Slot|MPU|LPU|Board)\s*\d*\s*[:：]\s*([A-Za-z0-9][A-Za-z0-9\-/]*)", True),
                # sysDescr 首行直接给完整型号时优先提取
                (70, r"^[ \t]*((?:S|MSR|SR|CR|ER|WA|WX|LS|SecPath|CE)[A-Za-z0-9\-/]*\d[A-Za-z0-9\-/]*)[ \t]*\r?$", False),
                (80, r"H3C\s+((?:S|MSR|SR|CR|ER|WA|WX|LS|SecPath|CE)[A-Za-z0-9\-/]*\d[A-Za-z0-9\-/]*)", False),
                # 兼容 "H3C MSR 36-20" / "H3C SecPath F1000-AK..." 中间带空格的部分型号
                (80, r"H3C\s+((?:MSR|SecPath)\s+[A-Za-z0-9\-/]+)", False),
                (60, r"Comware.*?\s+([A-Z]\d[A-Za-z0-9\-/]+)\s", False),
            ]
        )
    elif vendor in ("ruijie_os",):
        model_patterns.extend(
            [
                # 锐捷部分接入交换机把型号放在 System description 括号里，且型号中间带空格：
                # "System description : Ruijie Full ... Switch (S2952G-E V3) By Ruijie Networks"
                (100, r"^\s*System\s+description\s*[:：][^\n]*?\(([^()\n]+)\)", True),
                # 锐捷 show version 常用 "System description : S5750C-..."，部分型号不带 RG- 前缀
                (100, r"^\s*System\s+description\s*[:：]\s*(\S+)", True),
                (100, r"^\s*Device\s+Type\s*[:：]\s*(\S+)", True),
                # "Module information" 下 "Slot 0 : S2952G-E V3" / "Slot 1: S5750C..."
                (90, r"^\s*Slot\s+\d+\s*[:：]\s*([^\n]+?)\s*$", True),
                (90, r"^\s*Model\s*[:：]\s*([A-Za-z0-9\-/]+)", True),
                # show version slots 表格行：Dev Slot Port Configured Module / Online Module ...
                (70, r"^\s*\d+\s+\d+\s+\d+\s+([A-Za-z0-9][A-Za-z0-9\-/]*(?:\s+V\d+)?)\s{2,}", False),
                # Ruijie 型号通常以 RG- 开头，可能出现在 "Ruijie Networks ..." 之后或实体描述中
                (80, r"\b(RG-[A-Za-z0-9\-/]+)", False),
                (80, r"Ruijie\s+(RG-[A-Za-z0-9\-/]+|[A-Za-z]*\d[A-Za-z0-9\-/]+)", False),
                # 兜底：整行型号，兼容不带 RG- 前缀的 S5750C-28GT4XS-H
                (60, r"^[ \t]*((?:RG-)?[A-Z]\d[A-Za-z0-9\-/]+)[ \t]*\r?$", False),
                (60, r"Model\s+([A-Za-z0-9\-/]+)", False),
            ]
        )
    elif vendor in ("zte_zxros",):
        model_patterns.extend(
            [
                (100, r"^\s*Model\s*[:：]\s*([A-Za-z0-9\-/]+)", True),
                (100, r"^\s*Device\s+Model\s*[:：]\s*([A-Za-z0-9\-/]+)", True),
                (90, r"^\s*(?:Slot|Board|Card)\s*\d*\s*[:：]\s*([A-Za-z0-9][A-Za-z0-9\-/]*)", True),
                (80, r"ZXR10\s+([A-Za-z0-9\-/]+)", False),
                (80, r"ZTE\s+(?:ZXR10\s+)?([A-Za-z0-9][A-Za-z0-9\-/]+)", False),
                (60, r"^[ \t]*((?:ZXR10\s+)?[A-Z]\d[A-Za-z0-9\-/]+)[ \t]*\r?$", False),
            ]
        )
    elif vendor in ("cisco_ios", "cisco_nxos"):
        model_patterns.extend(
            [
                # show inventory 的机框 PID 最可靠，避免取到光模块/电源 PID
                (100, r'NAME:\s*"[^"]*(?:Chassis|Switch)[^"]*"[^\n]*\n\s*PID:\s*([^,\s]+)', True),
                (100, r"Model\s+[Nn]umber\s*[:：]\s*([A-Za-z0-9\-/]+)", True),
                (90, r"^\s*PID\s*[:：]\s*([A-Za-z0-9\-/]+)", True),
                # "cisco C9300-48P (X86) processor ..." 是 IOS-XE 整机型号，优先于 Catalyst 平台名
                (90, r"cisco\s+([A-Za-z0-9][A-Za-z0-9\-/]+)\s+\([^)]*\)\s+processor", False),
                # NX-OS 机框行如 "cisco Nexus9000 C9504 (4 Slot) Chassis"
                (90, r"cisco\s+Nexus\d*\s+([A-Za-z0-9][A-Za-z0-9\-/]*\d[A-Za-z0-9\-/]*)(?:\s+\([^)]*\))?\s+[Cc]hassis", False),
                (90, r"cisco\s+Nexus\d*\s+([A-Za-z0-9][A-Za-z0-9\-/]*\d[A-Za-z0-9\-/]*)", False),
                # ENTITY-MIB 机框描述常含完整型号，如 "Cisco Systems, Inc. WS-C4500X-16 2 slot switch"
                (80, r"Cisco\s+Systems,?\s+Inc\.?\s+(?=[A-Za-z0-9\-/]*\d)([A-Za-z0-9][A-Za-z0-9\-/]+)", False),
                # 经典 IOS sysDescr 如 "Cisco IOS Software, C2960X Software ..."，跳过 IOS-XE/XR 等软件平台名
                (80, r"Cisco\s+IOS(?:\s+XT|\s+XE|\s+XR)?\s+Software\s*,\s*(?!IOS[- ](?:XE|XR|XT)\b)([A-Za-z0-9\-/]+)\s+Software", False),
                # IOS-XE sysDescr 中的平台名称，如 "Catalyst 4500 L3 Switch Software"，仅作系列兜底
                (60, r"\b(Catalyst\s+[A-Za-z0-9][A-Za-z0-9\-/]*)", False),
            ]
        )
    elif vendor == "juniper_junos":
        model_patterns.extend(
            [
                (100, r"^\s*Model\s*[:：]\s*([A-Za-z0-9\-/]+)", True),
                # show chassis hardware 的 Chassis 行给出整机型号
                (90, r"^\s*Chassis\s+([A-Za-z0-9][A-Za-z0-9\-/]*)", True),
                (80, r"Juniper\s+Networks[^,]*,\s*(?:Inc\.?\s*)?([A-Za-z0-9][A-Za-z0-9\-/]+)", False),
                # 兼容实体描述无逗号/Inc 的格式，如 "Juniper Networks EX4300-48T chassis"
                (80, r"Juniper\s+Networks(?:,?\s*Inc\.?)?\s+((?:EX|MX|QFX|PTX|SRX|ACX|NFX|VMX)[A-Za-z0-9\-/]+)", False),
            ]
        )
    model_patterns.extend(
        [
            (100, r"Model\s+[Nn]umber\s*[:：]\s*([A-Za-z0-9\-/]+)", True),
            (100, r"Product\s+[Mm]odel\s*[:：]\s*([A-Za-z0-9\-/]+)", True),
            (100, r"Device\s+[Mm]odel\s*[:：]\s*([A-Za-z0-9\-/]+)", True),
        ]
    )
    model = _select_best_model(_collect_model_candidates(model_patterns, text))

    return {
        "name": name[:128],
        "vendor": vendor,
        "model": model[:128],
    }


# 自动发现 SSH / Telnet 会话与厂商识别辅助
_CLI_PROMPT_PATTERNS = (r"(?m)[>#\$]\s*$",)
_CLI_LOGIN_PROMPTS = (
    r"login\s*:",
    r"username\s*:",
    r"user\s*name\s*:",
    r"用户名\s*[:：]",
)
_CLI_PASSWORD_PROMPTS = (r"password\s*:", r"passwd\s*:", r"密码\s*[:：]")
_CLI_DEVICE_ERROR_PATTERN = re.compile(
    r"(invalid|%\s*error|syntax error|unrecognized|incomplete command|incorrect|access denied|authentication failed)",
    re.I,
)
TELNET_IAC = 255
TELNET_DONT = 254
TELNET_DO = 253
TELNET_WONT = 252
TELNET_WILL = 251
TELNET_SB = 250
TELNET_SE = 240
# 华为 / 华三使用 display version，其余厂商使用 show version；banner 无法识别厂商时依次探测
_CLI_VERSION_PROBES = ("display version", "show version")
# 分页提示（Cisco / 华为 / 华三 / 锐捷 / 中兴 / Juniper 等）；遇到时自动发送空格翻页
_CLI_PAGER_PATTERN = re.compile(
    r"(-{2,}\s*More\s*-{2,}|<---\s*More\s*--->|--More--|"
    r"---\(more(?:\s+\d+%)?\)---|Press any key)",
    re.I,
)
# 登录后关闭分页并设置终端宽度，避免长输出被截断或型号行折行；命令不支持时设备报错可忽略
_CLI_SESSION_COMMANDS: dict[str, tuple[str, ...]] = {
    "huawei_vrp": ("screen-length 0 temporary", "screen-width 512"),
    "h3c_comware": ("screen-length disable", "screen-width 512"),
    "cisco_ios": ("terminal length 0", "terminal width 512"),
    "cisco_nxos": ("terminal length 0", "terminal width 512"),
    "ruijie_os": ("terminal length 0", "terminal width 512"),
    "zte_zxros": ("terminal length 0",),
    "juniper_junos": ("set cli screen-length 0", "set cli screen-width 512"),
}
# 型号探测命令链：version 输出取不到型号时继续执行后续命令，拿到型号即停止
_CLI_MODEL_COMMANDS: dict[str, tuple[str, ...]] = {
    "huawei_vrp": ("display version", "display device", "display device manuinfo"),
    "h3c_comware": ("display version", "display device", "display device manuinfo"),
    "cisco_ios": ("show version", "show inventory", "show module"),
    "cisco_nxos": ("show version", "show inventory", "show module"),
    "ruijie_os": ("show version", "show version slots", "show inventory"),
    "zte_zxros": ("show version", "show card", "show inventory"),
    "juniper_junos": ("show version", "show chassis hardware"),
}
# ANSI 转义序列 / 终端控制字符：解析型号和匹配提示符前统一清理
_ANSI_ESCAPE_PATTERN = re.compile(
    r"\x1b\[[0-9;?]*[ -/]*[@-~]"  # CSI 序列
    r"|\x1b\][^\x07]*(?:\x07|\x1b\\)"  # OSC 序列
)
_CLI_CONTROL_PATTERN = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _clean_cli_text(text: str) -> str:
    """清理 ANSI 转义与终端控制字符，统一换行，避免干扰提示符和型号解析。"""
    value = _ANSI_ESCAPE_PATTERN.sub("", text or "")
    value = _CLI_CONTROL_PATTERN.sub("", value)
    return value.replace("\r\n", "\n").replace("\r", "\n")


class _TelnetSession:
    """最小化的原生 socket Telnet 会话：处理 IAC 协商、按提示符读取、按行发送命令。"""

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
        # 使用单调时钟，避免系统时间调整导致超时判断异常
        deadline = time.monotonic() + timeout
        last_data = time.monotonic()
        text = ""
        while time.monotonic() < deadline:
            try:
                chunk = self.sock.recv(4096)
            except socket.timeout:
                if text and time.monotonic() - last_data >= idle:
                    break
                # 短暂让出 CPU，避免等待提示符时空转
                time.sleep(0.02)
                continue
            if not chunk:
                break
            text += self._parse(chunk)
            last_data = time.monotonic()
        return _clean_cli_text(text)

    def read_until(self, patterns: tuple[str, ...], timeout: float) -> str:
        deadline = time.monotonic() + timeout
        text = ""
        pager_mark = 0
        while time.monotonic() < deadline:
            chunk = self.read(min(0.4, max(0.05, deadline - time.monotonic())), idle=0.25)
            text += chunk
            # 在累计文本中查找新分页提示，兼容分页符被拆到多个 recv 的情况；
            # 同一分页提示只发送一次空格，避免连续翻页跳过输出内容
            pager = _CLI_PAGER_PATTERN.search(text, pager_mark)
            if pager:
                self.send_raw(" ")
                pager_mark = pager.end()
            if any(re.search(pattern, text, re.I | re.M) for pattern in patterns):
                break
        return text


    def send(self, line: str) -> None:
        self.sock.sendall((line + "\r\n").encode("utf-8", errors="replace"))

    def send_raw(self, text: str) -> None:
        self.sock.sendall(text.encode("utf-8", errors="replace"))

    def close(self) -> None:
        try:
            self.sock.close()
        except Exception:
            pass


class _ParamikoShellSession:
    """将 paramiko SSH 交互式 shell 通道适配为与 Telnet 会话一致的读取接口。"""

    def __init__(self, client, channel) -> None:
        self.client = client
        self.channel = channel
        self.channel.settimeout(0.3)

    def read(self, timeout: float, idle: float = 0.8) -> str:
        deadline = time.monotonic() + timeout
        last_data = time.monotonic()
        text = ""
        while time.monotonic() < deadline:
            try:
                if self.channel.recv_ready():
                    chunk = self.channel.recv(65535)
                    if not chunk:
                        break
                    text += chunk.decode("utf-8", errors="replace")
                    last_data = time.monotonic()
                elif self.channel.closed or self.channel.exit_status_ready():
                    break
                elif text and time.monotonic() - last_data >= idle:
                    break
                else:
                    time.sleep(0.02)
            except (socket.timeout, TimeoutError):
                if text and time.monotonic() - last_data >= idle:
                    break
                time.sleep(0.02)
        return _clean_cli_text(text)

    def read_until(self, patterns: tuple[str, ...], timeout: float) -> str:
        deadline = time.monotonic() + timeout
        text = ""
        pager_mark = 0
        while time.monotonic() < deadline:
            chunk = self.read(min(0.4, max(0.05, deadline - time.monotonic())), idle=0.25)
            text += chunk
            # 在累计文本中查找新分页提示，兼容分页符被拆到多个 recv 的情况；
            # 同一分页提示只发送一次空格，避免连续翻页跳过输出内容
            pager = _CLI_PAGER_PATTERN.search(text, pager_mark)
            if pager:
                self.send_raw(" ")
                pager_mark = pager.end()
            if any(re.search(pattern, text, re.I | re.M) for pattern in patterns):
                break
        return text


    def send(self, line: str) -> None:
        self.channel.sendall((line + "\n").encode("utf-8", errors="replace"))

    def send_raw(self, text: str) -> None:
        self.channel.sendall(text.encode("utf-8", errors="replace"))

    def close(self) -> None:
        try:
            self.channel.close()
        except Exception:
            pass
        try:
            self.client.close()
        except Exception:
            pass


def _extract_cli_prompt(text: str) -> str:
    """取回显中最后一个命令提示符行（如 HUAWEI# / <H3C> / Ruijie>）。"""
    lines = [
        line.strip() for line in _clean_cli_text(text or "").splitlines() if line.strip()
    ]
    for line in reversed(lines):
        if re.search(r"[>#\$]\s*$", line):
            return line
    return lines[-1] if lines else ""


def _build_prompt_patterns(prompt: str) -> tuple[str, ...]:
    """按登录后实际提示符生成精确匹配，宽松匹配仅作兜底，避免输出中途误判。"""
    line = (prompt or "").strip().splitlines()[-1].strip() if prompt else ""
    if not line:
        return _CLI_PROMPT_PATTERNS
    # 华为 / 华三风格：<HUAWEI>、[HUAWEI]、[~HUAWEI]
    bracket = re.fullmatch(r"[<\[]\s*[*~]?([^>\]]+?)\s*[>\]]", line)
    if bracket:
        base = re.escape(bracket.group(1).strip())
        return (
            rf"(?m)^\s*[<\[]\s*[*~]?{base}\s*[>\]]\s*$",
        ) + _CLI_PROMPT_PATTERNS
    # Cisco / 锐捷 / 中兴等风格：R1#、R1(config)#、R1>
    base = re.sub(r"\([^)]*\)\s*[>#\$]\s*$", "", line)
    base = re.sub(r"[>#\$]+\s*$", "", base).strip()
    if base:
        return (
            rf"(?m)^\s*{re.escape(base)}(?:\([^)]*\))?\s*[>#\$]\s*$",
        ) + _CLI_PROMPT_PATTERNS
    return _CLI_PROMPT_PATTERNS


def _open_ssh_cli_session(
    host: str, port: int, username: str, password: str, timeout: int
):
    """通过 paramiko 建立 SSH 交互式 shell 会话并读取登录 banner / 提示符。"""
    import paramiko

    enable_legacy_ssh_algorithms()
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        client.connect(
            hostname=host,
            port=port,
            username=username,
            password=password,
            timeout=timeout,
            allow_agent=False,
            look_for_keys=False,
        )
        # 固定终端类型与宽屏尺寸，减少长型号行折行；分页在识别厂商后还会主动关闭
        channel = client.invoke_shell(term="vt100", width=512, height=1000)
    except Exception:
        try:
            client.close()
        except Exception:
            pass
        raise
    session = _ParamikoShellSession(client, channel)
    try:
        initial_text = session.read_until(
            _CLI_PROMPT_PATTERNS, min(3.0, max(1.0, float(timeout)))
        )
    except Exception:
        session.close()
        raise
    return session, initial_text


def _telnet_login(
    session: _TelnetSession, username: str, password: str, timeout: int
) -> str:
    """处理 Telnet 登录提示；账号 / 密码未配置但设备要求时给出明确错误。"""
    text = session.read_until(
        _CLI_LOGIN_PROMPTS + _CLI_PASSWORD_PROMPTS + _CLI_PROMPT_PATTERNS,
        timeout,
    )
    if any(re.search(pattern, text, re.I) for pattern in _CLI_LOGIN_PROMPTS):
        if not username:
            raise RuntimeError("设备要求登录账号，但自动发现任务未配置登录账号")
        session.send(username)
        text = session.read_until(
            _CLI_PASSWORD_PROMPTS + _CLI_PROMPT_PATTERNS, timeout
        )
    if any(re.search(pattern, text, re.I) for pattern in _CLI_PASSWORD_PROMPTS):
        if not password:
            raise RuntimeError("设备要求登录密码，但自动发现任务未配置登录密码")
        session.send(password)
        text = session.read_until(_CLI_PROMPT_PATTERNS, timeout)
    if _CLI_DEVICE_ERROR_PATTERN.search(text) and not any(
        re.search(pattern, text, re.I | re.M) for pattern in _CLI_PROMPT_PATTERNS
    ):
        raise RuntimeError(f"Telnet 登录失败: {' '.join(text.split())[-200:]}")
    if not any(
        re.search(pattern, text, re.I | re.M) for pattern in _CLI_PROMPT_PATTERNS
    ):
        # 部分设备登录成功后不会立刻输出提示符，再等一小段时间
        text += session.read(2, idle=0.5)
    if not any(
        re.search(pattern, text, re.I | re.M) for pattern in _CLI_PROMPT_PATTERNS
    ):
        raise RuntimeError("Telnet 登录后未获取到命令提示符")
    return text


def _cli_enter_enable(
    session,
    enable_password: str,
    timeout: int,
    prompt_patterns: tuple[str, ...] | None = None,
) -> str:
    """配置了特权密码时进入 enable 模式；返回交互回显。"""
    if not enable_password:
        return ""
    patterns = prompt_patterns or _CLI_PROMPT_PATTERNS
    session.send("enable")
    resp = session.read_until(_CLI_PASSWORD_PROMPTS + patterns, timeout)
    if any(re.search(pattern, resp, re.I) for pattern in _CLI_PASSWORD_PROMPTS):
        session.send(enable_password)
        resp += session.read_until(patterns, timeout)
    return resp


def _detect_vendor_from_text(text: str) -> str:
    """从登录 banner / 版本回显识别项目厂商代码，无法识别时返回空串。"""
    return _vendor_from_snmp(text, "")


def _cli_prepare_session(
    session, vendor: str, prompt_patterns: tuple[str, ...], timeout: int
) -> None:
    """识别厂商后关闭分页并设置终端宽度；设备不支持的命令报错忽略。"""
    for command in _CLI_SESSION_COMMANDS.get(vendor, ()):
        session.send(command)
        session.read_until(prompt_patterns, min(timeout, 5))


def _discover_vendor_and_output(
    session,
    initial_text: str,
    command_timeout: int,
    prompt_patterns: tuple[str, ...] | None = None,
) -> tuple[str, str, str]:
    """自动探测厂商并按厂商型号命令链采集回显，返回厂商、全部回显与提示符。

    先根据登录 banner 识别厂商；banner 无法识别时依次探测 display / show version。
    识别厂商后关闭分页，再执行该厂商型号命令链，命中型号即停止，回显全程累积参与解析。
    """
    patterns = prompt_patterns or _CLI_PROMPT_PATTERNS
    combined = initial_text or ""
    vendor = _detect_vendor_from_text(combined)
    executed: set[str] = set()
    responses: list[str] = []

    def run(command: str) -> str:
        if command in executed:
            return ""
        executed.add(command)
        session.send(command)
        response = session.read_until(patterns, command_timeout)
        responses.append(response)
        return response

    if not vendor:
        for command in _CLI_VERSION_PROBES:
            combined += "\n" + run(command)
            vendor = _detect_vendor_from_text(combined)
            if vendor:
                break
    if not vendor:
        raise RuntimeError(
            "未能从设备回显识别厂商（支持华为 VRP、华三 Comware、思科 IOS / NX-OS、"
            "锐捷 RGOS、中兴 ZXROS、Juniper Junos）"
        )

    # 识别厂商后主动关闭分页并设置宽度，避免长输出截断或型号行折行
    _cli_prepare_session(session, vendor, patterns, command_timeout)
    commands = _CLI_MODEL_COMMANDS.get(
        vendor, (get_vendor_meta(vendor)["show_version"],)
    )
    for command in commands:
        if command in executed:
            # 探测阶段已执行过该命令：先检查是否已拿到型号，拿到则不再补发后续命令
            if parse_device_info(vendor, combined)["model"]:
                break
            continue
        combined += "\n" + run(command)
        if parse_device_info(vendor, combined)["model"]:
            break

    prompt = _extract_cli_prompt(responses[-1] if responses else combined)
    return vendor, combined, prompt


def _scan_device_cli(
    host: str,
    protocol: str,
    port: int,
    username: str,
    password: str,
    enable_password: str,
    settings,
) -> ScanResult:
    """通过 paramiko（SSH）或原生 socket（Telnet）登录并自动识别厂商与设备信息。"""
    if protocol == "telnet":
        connect_timeout = max(1, int(getattr(settings, "telnet_connect_timeout", 2) or 2))
    else:
        connect_timeout = max(1, int(getattr(settings, "ssh_connect_timeout", 16) or 16))
    command_timeout = max(3, min(int(settings.command_timeout or 60), 30))
    session = None
    try:
        if protocol == "telnet":
            session = _TelnetSession(host, port, connect_timeout)
            initial_text = _telnet_login(session, username, password, connect_timeout)
        else:
            session, initial_text = _open_ssh_cli_session(
                host, port, username, password, connect_timeout
            )
        # 以登录后的实际提示符生成精确匹配，后续命令避免在输出中途误判结束
        prompt_patterns = _build_prompt_patterns(_extract_cli_prompt(initial_text))
        enable_output = _cli_enter_enable(
            session, enable_password, command_timeout, prompt_patterns
        )
        if enable_output.strip():
            initial_text += "\n" + enable_output
        vendor, output, prompt = _discover_vendor_and_output(
            session, initial_text, command_timeout, prompt_patterns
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
    finally:
        if session is not None:
            session.close()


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
        (
            ("huawei", "versatile routing platform", "yunshan", "cloudengine", "华为"),
            "huawei_vrp",
        ),
        (("h3c", "comware", "华三", "新华三"), "h3c_comware"),
        (("ruijie", "rgos", "锐捷"), "ruijie_os"),
        (("zte", "zxr10", "zxros", "中兴"), "zte_zxros"),
        (("juniper", "junos", "瞻博"), "juniper_junos"),
        (("cisco", "catalyst", "思科"), "cisco_ios"),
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
    timeout = max(1.5, min(float(getattr(settings, "ssh_connect_timeout", 16) or 16), 5.0))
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


def _scan_cli_with_port_check(
    host: str,
    protocol: str,
    port: int,
    username: str,
    password: str,
    enable_password: str,
    settings,
) -> ScanResult:
    """SSH / Telnet 端口探测并执行 CLI 自动发现；ping 检查由调用方统一执行。"""
    if not _port_open(host, port, timeout=1.5):
        raise RuntimeError(f"{host}:{port} 端口不可达")
    try:
        return _scan_device_cli(
            host,
            protocol,
            port,
            username,
            password,
            enable_password,
            settings,
        )
    except Exception as exc:
        raise RuntimeError(
            f"{host}:{port} {protocol.upper()} 自动发现失败({type(exc).__name__}): {exc}"
        ) from exc


def scan_device(
    host: str,
    protocol: str,
    port: int,
    username: str = "",
    password: str = "",
    enable_password: str = "",
    community: str = "",
) -> ScanResult:
    """通过 paramiko SSH / 原生 Telnet / SNMP 读取目标设备；SSH / Telnet 连接前先 ping 3 个包。"""
    settings = get_runtime_settings()
    if protocol == "snmp":
        return _scan_device_snmp(host, port, community, settings)
    # SSH / Telnet 自动发现前先 ping 3 个包，不通直接失败且不执行后续端口探测与登录
    _ensure_ping_reachable(host)
    return _scan_cli_with_port_check(
        host,
        protocol,
        port,
        username,
        password,
        enable_password,
        settings,
    )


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
    """SNMP + CLI 混合发现：优先 SNMP，失败（报错、超时或未识别厂商）后依次回退 SSH、Telnet。

    每次执行 SSH / Telnet 前都先 ping 3 个包；不通直接失败并返回 IP不通，不再执行对应 CLI 连接。
    任一级成功即返回该级 ScanResult（protocol / port 为实际成功通道）；
    三级全部失败时抛错并在消息中汇总失败原因，全部写入任务运行记录。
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
    # 第二级：SSH 登录（paramiko 交互式 shell，自动探测厂商）；连接前先 ping 3 个包
    _ensure_ping_reachable(host)
    try:
        return _scan_cli_with_port_check(
            host,
            "ssh",
            ssh_port,
            username,
            password,
            enable_password,
            settings,
        )
    except Exception as exc:
        errors.append(f"SSH 失败：{exc}")
    # 第三级：Telnet 登录（原生 socket Telnet 会话，自动探测厂商）；连接前同样先 ping 3 个包
    _ensure_ping_reachable(host)
    try:
        return _scan_cli_with_port_check(
            host,
            "telnet",
            telnet_port,
            username,
            password,
            enable_password,
            settings,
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


# 自动发现策略：单任务最多 100 条，正则表达式最长 128 字符
MAX_DISCOVER_POLICIES = 100
MAX_DISCOVER_POLICY_REGEX_LENGTH = 128
_DISCOVER_IP_OPERATORS = {"", "eq", "ne", "in_network", "not_in_network"}
_DISCOVER_TEXT_OPERATORS = {"", "contains", "eq", "not_contains", "regex"}
_DISCOVER_VENDOR_OPERATORS = {"", "eq", "ne"}
_DISCOVER_POLICY_MATCH_MODES = {"any", "all"}
_IP_CONDITION_RANGE_PATTERN = re.compile(
    r"^(?P<start>(?:\d{1,3}\.){3}\d{1,3})-(?P<end>(?:(?:\d{1,3}\.){3}\d{1,3}|\d{1,3}))$"
)


def _policy_field(item, field: str, default=""):
    """兼容 ORM 对象、Pydantic 模型与普通字典读取策略字段。"""
    if isinstance(item, dict):
        value = item.get(field, default)
    else:
        value = getattr(item, field, default)
    return default if value is None else value


def _parse_policy_ipv4(value: str, label: str):
    text = (value or "").strip()
    if not text:
        raise ValueError(f"{label}不能为空")
    try:
        address = ipaddress.ip_address(text)
    except ValueError as exc:
        raise ValueError(f"{label}格式不合法：{text}") from exc
    if address.version != 4:
        raise ValueError(f"{label}当前仅支持 IPv4 地址")
    return address


def _parse_policy_ip_bounds(value: str, label: str) -> tuple[int, int, str]:
    """解析 IP 匹配值：单个 IP、CIDR 网段或 IP 范围（如 192.168.1.1-250）。"""
    text = (value or "").strip()
    if not text:
        raise ValueError(f"{label}不能为空")
    if len(text) > 64:
        raise ValueError(f"{label}不能超过 64 个字符")
    if "/" in text:
        try:
            network = ipaddress.ip_network(text, strict=False)
        except ValueError as exc:
            raise ValueError(f"{label}网段格式不合法：{text}") from exc
        if network.version != 4:
            raise ValueError(f"{label}当前仅支持 IPv4 网段")
        return (
            int(network.network_address),
            int(network.broadcast_address),
            str(network),
        )
    range_match = _IP_CONDITION_RANGE_PATTERN.fullmatch(text)
    if range_match:
        start_text = range_match.group("start")
        end_text = range_match.group("end")
        try:
            start = ipaddress.ip_address(start_text)
            if "." not in end_text:
                end_text = f"{start_text.rsplit('.', 1)[0]}.{end_text}"
            end = ipaddress.ip_address(end_text)
        except ValueError as exc:
            raise ValueError(f"{label}范围格式不合法：{text}") from exc
        if start.version != 4 or end.version != 4:
            raise ValueError(f"{label}当前仅支持 IPv4 范围")
        if int(end) < int(start):
            raise ValueError(f"{label}范围不合法（结束 IP 小于起始 IP）：{text}")
        return int(start), int(end), f"{start}-{end}"
    if "-" in text:
        raise ValueError(f"{label}范围格式不合法：{text}")
    address = _parse_policy_ipv4(text, label)
    return int(address), int(address), str(address)


def _normalize_policy_ip_condition(operator: str, value: str, label: str) -> str:
    """规范化 IP 条件值：等于/不等于仅单个 IP，网段条件支持 CIDR 与 IP 范围。"""
    if operator in ("eq", "ne"):
        address = _parse_policy_ipv4(
            value, f"{label}（等于/不等于仅支持单个 IPv4 地址）"
        )
        return str(address)
    _, _, normalized = _parse_policy_ip_bounds(value, label)
    return normalized


def _validate_policy_regex(pattern: str, label: str) -> None:
    """校验并限制策略正则：禁止反向引用、环视、嵌套量词与重复分支，降低 ReDoS 风险。"""
    text = (pattern or "").strip()
    if not text:
        raise ValueError(f"{label}不能为空")
    if len(text) > MAX_DISCOVER_POLICY_REGEX_LENGTH:
        raise ValueError(
            f"{label}不能超过 {MAX_DISCOVER_POLICY_REGEX_LENGTH} 个字符"
        )
    if any(ord(char) < 32 for char in text):
        raise ValueError(f"{label}不能包含控制字符")
    try:
        re.compile(text, re.IGNORECASE)
    except re.error as exc:
        raise ValueError(f"{label}不合法：{exc}") from exc
    try:
        from re import _constants as re_constants
        from re import _parser as re_parser

        repeat_ops = {
            getattr(re_constants, "MAX_REPEAT", None),
            getattr(re_constants, "MIN_REPEAT", None),
            getattr(re_constants, "POSSESSIVE_REPEAT", None),
        }
        repeat_ops.discard(None)
        disallowed_ops = {
            getattr(re_constants, "GROUPREF", None),
            getattr(re_constants, "GROUPREF_EXISTS", None),
            getattr(re_constants, "ASSERT", None),
            getattr(re_constants, "ASSERT_NOT", None),
        }
        disallowed_ops.discard(None)
        branch_op = getattr(re_constants, "BRANCH", None)
        subpattern_op = getattr(re_constants, "SUBPATTERN", None)

        def contains_repeat_or_branch(nodes) -> bool:
            for op, arg in nodes:
                if op in repeat_ops or op == branch_op:
                    return True
                if op == subpattern_op and contains_repeat_or_branch(arg[3]):
                    return True
            return False

        def validate_nodes(nodes) -> None:
            for op, arg in nodes:
                if op in disallowed_ops:
                    raise ValueError(
                        f"{label}不支持反向引用、环视或条件组，请简化表达式"
                    )
                if op in repeat_ops:
                    if contains_repeat_or_branch(arg[2]):
                        raise ValueError(
                            f"{label}不支持嵌套量词或对分支重复，请简化表达式"
                        )
                    validate_nodes(arg[2])
                elif op == branch_op:
                    for branch in arg[1]:
                        validate_nodes(branch)
                elif op == subpattern_op:
                    validate_nodes(arg[3])

        validate_nodes(re_parser.parse(text, re.IGNORECASE))
    except ImportError:  # pragma: no cover - 极端精简 Python 运行环境兜底
        if re.search(r"\\[1-9]|\(\?[=!<P]|\)\s*[+*?{]", text):
            raise ValueError(f"{label}包含不支持的正则结构，请简化表达式")


@lru_cache(maxsize=256)
def _compiled_policy_regex(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern, re.IGNORECASE)


def normalize_discover_policies(policies, settings=None) -> list[dict]:
    """校验并规范化自动发现策略列表，返回可直接保存 / 匹配的字典列表。

    规则：
    - 至少一条启用策略；匹配全部（兜底）策略之后不能再有启用策略；
    - 未选择匹配全部时必须至少配置一个条件；
    - IP 等于 / 不等于仅支持单个 IPv4；网段条件支持 CIDR 与 IP 范围；
    - 条件关系默认 any（满足任一条件即可），也可显式选择 all（全部满足）；
    - 厂商、型号、区域、类型及正则表达式均做合法性校验。
    """
    settings = settings or get_runtime_settings()
    items = list(policies or [])
    if len(items) > MAX_DISCOVER_POLICIES:
        raise ValueError(f"自动发现策略数量不能超过 {MAX_DISCOVER_POLICIES} 条")
    normalized: list[dict] = []
    for index, item in enumerate(items):
        prefix = f"第 {index + 1} 条策略"
        name = str(_policy_field(item, "name", "") or "").strip()
        if not name:
            raise ValueError(f"{prefix}：策略名称不能为空")
        if len(name) > 128:
            raise ValueError(f"{prefix}：策略名称不能超过 128 个字符")
        prefix = f"{prefix}「{name}」"
        enabled = bool(_policy_field(item, "enabled", True))
        match_all = bool(_policy_field(item, "match_all", False))
        match_mode = str(_policy_field(item, "match_mode", "any") or "any").strip()
        if match_mode not in _DISCOVER_POLICY_MATCH_MODES:
            raise ValueError(f"{prefix}：条件关系只能是满足任一或全部满足")

        ip_operator = str(_policy_field(item, "ip_operator", "") or "").strip()
        ip_value_raw = str(_policy_field(item, "ip_value", "") or "").strip()
        name_operator = str(_policy_field(item, "name_operator", "") or "").strip()
        name_value_raw = str(_policy_field(item, "name_value", "") or "").strip()
        vendor_operator = str(_policy_field(item, "vendor_operator", "") or "").strip()
        vendor_value = str(_policy_field(item, "vendor_value", "") or "").strip()
        model_operator = str(_policy_field(item, "model_operator", "") or "").strip()
        model_value_raw = str(_policy_field(item, "model_value", "") or "").strip()

        if ip_operator not in _DISCOVER_IP_OPERATORS:
            raise ValueError(f"{prefix}：目标 IP 条件不合法")
        if name_operator not in _DISCOVER_TEXT_OPERATORS:
            raise ValueError(f"{prefix}：设备名称条件不合法")
        if vendor_operator not in _DISCOVER_VENDOR_OPERATORS:
            raise ValueError(f"{prefix}：厂商条件不合法")
        if model_operator not in _DISCOVER_TEXT_OPERATORS:
            raise ValueError(f"{prefix}：型号条件不合法")

        has_condition = bool(
            ip_operator
            or ip_value_raw
            or name_operator
            or name_value_raw
            or vendor_operator
            or vendor_value
            or model_operator
            or model_value_raw
        )
        if match_all:
            if has_condition:
                raise ValueError(
                    f"{prefix}：选择“匹配全部（兜底）”时不能再配置其他匹配条件"
                )
            ip_operator = ip_value = ""
            name_operator = name_value = ""
            vendor_operator = vendor_value = ""
            model_operator = model_value = ""
        else:
            if ip_operator and not ip_value_raw:
                raise ValueError(f"{prefix}：请填写目标 IP 或网段")
            if ip_value_raw and not ip_operator:
                raise ValueError(f"{prefix}：请选择目标 IP 条件")
            if name_operator and not name_value_raw:
                raise ValueError(f"{prefix}：请填写设备名称条件值")
            if name_value_raw and not name_operator:
                raise ValueError(f"{prefix}：请选择设备名称条件")
            if vendor_operator and not vendor_value:
                raise ValueError(f"{prefix}：请选择厂商")
            if vendor_value and not vendor_operator:
                raise ValueError(f"{prefix}：请选择厂商条件")
            if model_operator and not model_value_raw:
                raise ValueError(f"{prefix}：请填写型号条件值")
            if model_value_raw and not model_operator:
                raise ValueError(f"{prefix}：请选择型号条件")
            if not any(
                (
                    ip_operator,
                    name_operator,
                    vendor_operator,
                    model_operator,
                )
            ):
                raise ValueError(
                    f"{prefix}：请至少配置一个匹配条件，或选择“匹配全部（兜底）”"
                )
            ip_value = (
                _normalize_policy_ip_condition(
                    ip_operator, ip_value_raw, f"{prefix}的目标 IP 条件"
                )
                if ip_operator
                else ""
            )
            name_value = name_value_raw
            if name_operator and len(name_value) > 128:
                raise ValueError(f"{prefix}：设备名称条件不能超过 128 个字符")
            if name_operator == "regex":
                _validate_policy_regex(name_value, f"{prefix}的设备名称正则")
            if vendor_operator:
                try:
                    get_vendor_meta(vendor_value)
                except Exception as exc:
                    raise ValueError(
                        f"{prefix}：不支持的设备厂商：{vendor_value}"
                    ) from exc
                if vendor_value == "mock" and not mock_enabled():
                    raise ValueError(f"{prefix}：Mock 驱动未启用")
            model_value = model_value_raw
            if model_operator and len(model_value) > 128:
                raise ValueError(f"{prefix}：型号条件不能超过 128 个字符")
            if model_operator == "regex":
                _validate_policy_regex(model_value, f"{prefix}的型号正则")

        region = str(_policy_field(item, "region", "") or "").strip()
        device_type = str(_policy_field(item, "device_type", "") or "").strip()
        if not region:
            raise ValueError(f"{prefix}：请选择设备区域")
        if region not in settings.device_region_list:
            raise ValueError(f"{prefix}：设备区域不在可选范围内：{region}")
        if not device_type:
            raise ValueError(f"{prefix}：请选择设备类型")
        if device_type not in settings.device_type_list:
            raise ValueError(f"{prefix}：设备类型不在可选范围内：{device_type}")

        normalized.append(
            {
                "name": name,
                "enabled": enabled,
                "match_all": match_all,
                "match_mode": match_mode,
                "ip_operator": ip_operator,
                "ip_value": ip_value,
                "name_operator": name_operator,
                "name_value": name_value,
                "vendor_operator": vendor_operator,
                "vendor_value": vendor_value,
                "model_operator": model_operator,
                "model_value": model_value,
                "region": region,
                "device_type": device_type,
            }
        )

    enabled_count = sum(1 for item in normalized if item["enabled"])
    if enabled_count == 0:
        raise ValueError("自动发现任务至少需要配置一条启用的策略")
    seen_fallback = False
    for item in normalized:
        if not item["enabled"]:
            continue
        if seen_fallback:
            raise ValueError(
                f"策略「{item['name']}」位于匹配全部（兜底）策略之后，请调整为最后一条启用策略"
            )
        if item["match_all"]:
            seen_fallback = True
    return normalized


@dataclass(frozen=True)
class DiscoverPolicyMatcher:
    """编译后的自动发现策略：IP 范围与正则只解析 / 编译一次，执行时快速匹配。"""

    index: int
    name: str
    enabled: bool
    match_all: bool
    match_mode: str
    ip_operator: str
    ip_bounds: tuple[int, int] | None
    name_operator: str
    name_value: str
    name_regex: re.Pattern[str] | None
    vendor_operator: str
    vendor_value: str
    model_operator: str
    model_value: str
    model_regex: re.Pattern[str] | None
    region: str
    device_type: str


def build_discover_policy_matchers(policies, settings=None) -> list[DiscoverPolicyMatcher]:
    """校验并编译自动发现策略，供任务执行与策略匹配测试共用。"""
    normalized = normalize_discover_policies(policies, settings)
    matchers: list[DiscoverPolicyMatcher] = []
    for index, item in enumerate(normalized):
        ip_bounds: tuple[int, int] | None = None
        if item["ip_operator"]:
            start, end, _ = _parse_policy_ip_bounds(
                item["ip_value"], f"策略「{item['name']}」的目标 IP 条件"
            )
            ip_bounds = (start, end)
        matchers.append(
            DiscoverPolicyMatcher(
                index=index,
                name=item["name"],
                enabled=item["enabled"],
                match_all=item["match_all"],
                match_mode=item["match_mode"],
                ip_operator=item["ip_operator"],
                ip_bounds=ip_bounds,
                name_operator=item["name_operator"],
                name_value=item["name_value"],
                name_regex=(
                    _compiled_policy_regex(item["name_value"])
                    if item["name_operator"] == "regex"
                    else None
                ),
                vendor_operator=item["vendor_operator"],
                vendor_value=item["vendor_value"],
                model_operator=item["model_operator"],
                model_value=item["model_value"],
                model_regex=(
                    _compiled_policy_regex(item["model_value"])
                    if item["model_operator"] == "regex"
                    else None
                ),
                region=item["region"],
                device_type=item["device_type"],
            )
        )
    return matchers


def _match_text_condition(
    actual: str,
    operator: str,
    expected: str,
    pattern: re.Pattern[str] | None,
) -> bool:
    """匹配名称 / 型号条件：包含、等于、不包含忽略大小写，正则忽略大小写。"""
    text = (actual or "").strip()
    if not text:
        return False
    folded = text.casefold()
    expected_folded = (expected or "").strip().casefold()
    if operator == "contains":
        return expected_folded in folded
    if operator == "eq":
        return folded == expected_folded
    if operator == "not_contains":
        return expected_folded not in folded
    if operator == "regex" and pattern is not None:
        return pattern.search(text) is not None
    return False


def _matches_one_policy(
    matcher: DiscoverPolicyMatcher,
    host: str,
    device_name: str,
    vendor: str,
    model: str,
) -> bool:
    if matcher.match_all:
        return True
    conditions: list[bool] = []
    if matcher.ip_operator:
        ip_matched = False
        try:
            address = ipaddress.ip_address((host or "").strip())
        except ValueError:
            address = None
        if address is not None and address.version == 4 and matcher.ip_bounds:
            value = int(address)
            start, end = matcher.ip_bounds
            if matcher.ip_operator == "eq":
                ip_matched = value == start
            elif matcher.ip_operator == "ne":
                ip_matched = value != start
            elif matcher.ip_operator == "in_network":
                ip_matched = start <= value <= end
            elif matcher.ip_operator == "not_in_network":
                ip_matched = not (start <= value <= end)
        conditions.append(ip_matched)
    if matcher.name_operator:
        conditions.append(
            _match_text_condition(
                device_name,
                matcher.name_operator,
                matcher.name_value,
                matcher.name_regex,
            )
        )
    if matcher.vendor_operator:
        actual_vendor = (vendor or "").strip()
        expected_vendor = matcher.vendor_value
        if not actual_vendor:
            conditions.append(False)
        elif matcher.vendor_operator == "eq":
            conditions.append(actual_vendor.casefold() == expected_vendor.casefold())
        else:
            conditions.append(actual_vendor.casefold() != expected_vendor.casefold())
    if matcher.model_operator:
        conditions.append(
            _match_text_condition(
                model,
                matcher.model_operator,
                matcher.model_value,
                matcher.model_regex,
            )
        )
    if not conditions:
        return False
    if matcher.match_mode == "all":
        return all(conditions)
    return any(conditions)


def match_discover_policies(
    matchers: list[DiscoverPolicyMatcher],
    host: str,
    device_name: str,
    vendor: str,
    model: str,
) -> DiscoverPolicyMatcher | None:
    """按策略顺序匹配，返回首个命中的启用策略；无命中时返回 None。"""
    for matcher in matchers:
        if not matcher.enabled:
            continue
        if _matches_one_policy(matcher, host, device_name, vendor, model):
            return matcher
    return None


def preview_discover_policy_match(
    policies,
    host: str,
    device_name: str,
    vendor: str,
    model: str,
    settings=None,
) -> dict:
    """策略匹配测试：返回命中的策略及写入区域 / 类型，不执行真实扫描。"""
    matchers = build_discover_policy_matchers(policies, settings)
    matched = match_discover_policies(
        matchers,
        (host or "").strip(),
        (device_name or "").strip(),
        (vendor or "").strip(),
        (model or "").strip(),
    )
    if matched is None:
        return {
            "matched": False,
            "policy_index": None,
            "policy_name": "",
            "region": "",
            "device_type": "",
            "message": "未命中任何启用策略，该设备不会加入设备管理",
        }
    return {
        "matched": True,
        "policy_index": matched.index,
        "policy_name": matched.name,
        "region": matched.region,
        "device_type": matched.device_type,
        "message": (
            f"命中策略「{matched.name}」：设备区域 {matched.region} / 设备类型 {matched.device_type}"
        ),
    }


def _resolve_discover_policies(
    scheduled_task: ScheduledTask, settings=None
) -> list[DiscoverPolicyMatcher]:
    """解析当前任务的自动发现策略，并校验区域 / 类型仍属于系统可选范围。"""
    try:
        return build_discover_policy_matchers(
            getattr(scheduled_task, "discover_policies", []) or [], settings
        )
    except ValueError as exc:
        raise RuntimeError(f"自动发现任务策略配置无效：{exc}") from exc


def run_discover_task(db, scheduled_task: ScheduledTask) -> dict:
    """执行一次设备自动发现任务，扫描成功后直接把设备写入设备管理并返回汇总信息。"""
    task_id = int(getattr(scheduled_task, "id", 0) or 0)
    # 同一任务在本进程内禁止重入，避免定时触发与手工触发并发扫描同一批目标或重复入库
    with _ACTIVE_DISCOVER_LOCK:
        if task_id and task_id in _ACTIVE_DISCOVER_TASKS:
            raise RuntimeError("自动发现任务正在执行中，请等待本次扫描结束")
        if task_id:
            _ACTIVE_DISCOVER_TASKS.add(task_id)
    try:
        return _run_discover_task(db, scheduled_task)
    finally:
        if task_id:
            with _ACTIVE_DISCOVER_LOCK:
                _ACTIVE_DISCOVER_TASKS.discard(task_id)


def _run_discover_task(db, scheduled_task: ScheduledTask) -> dict:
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
    # 编译策略并校验区域 / 类型仍属于当前系统可选范围；策略按顺序匹配，首个命中生效
    policy_matchers = _resolve_discover_policies(scheduled_task)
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

    def scan_with_global_slot(host: str):
        """在进程内全局并发槽位内执行单个目标扫描，限制跨任务的并发总数。"""
        with global_concurrency_slot():
            return scan(host)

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
    max_workers = clamp_task_concurrency(
        getattr(scheduled_task, "max_concurrency", None)
        if getattr(scheduled_task, "max_concurrency", None) is not None
        else getattr(scheduled_task, "discover_concurrency", None)
    )
    # 单次自动发现最长执行时长：系统设置运行时读取，0 表示不限制；使用单调时钟避免系统时间跳变影响
    max_duration_hours = max(
        0, min(int(get_runtime_settings(db).discover_max_duration_hours or 0), 168)
    )
    deadline = (
        time.monotonic() + max_duration_hours * 3600
        if max_duration_hours > 0
        else None
    )
    deadline_reached = False
    cancelled_pending = 0
    total = 0
    succeeded = 0
    failed = 0
    skipped = 0
    unmatched = 0
    # 所有失败原因（扫描失败 + 加入失败 + 未匹配策略）都写入运行记录，不再截断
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
        nonlocal total, exhausted, deadline_reached
        if exhausted or deadline_reached:
            return False
        # 超时后不再提交新目标，已提交任务在下方取消或等待结束
        if deadline is not None and time.monotonic() >= deadline:
            deadline_reached = True
            return False
        try:
            host = next(host_iter)
        except StopIteration:
            exhausted = True
            return False
        total += 1
        pending.add(executor.submit(scan_with_global_slot, host))
        return True

    def handle_done(done) -> None:
        """处理已完成目标：扫描失败记失败明细，成功设备按策略匹配后写入设备管理。"""
        nonlocal succeeded, failed, cancelled_pending, unmatched
        for future in done:
            if future.cancelled():
                cancelled_pending += 1
                continue
            host, result, error = future.result()
            if result is None:
                failed += 1
                errors.append(error or f"{host} 自动发现失败")
                continue
            # 扫描成功后直接写入设备管理：校验厂商、按策略匹配分类、处理名称冲突
            vendor = (result.vendor or "").strip()
            name = (result.name or "").strip() or result.host
            model = (result.model or "").strip()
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
            # 使用去 .test 后、重名后缀前的原始设备名称匹配策略；目标 IP 使用实际扫描地址
            policy = match_discover_policies(
                policy_matchers, result.host, name, vendor, model
            )
            if policy is None:
                unmatched += 1
                failed += 1
                errors.append(
                    f"{result.host}（设备名称：{name}）未匹配任何启用策略，未加入设备管理"
                )
                continue
            device_name = _unique_device_name(name, existing_names)
            # 混合协议按实际成功通道写入设备管理登录协议与端口，其余协议保持固定写入
            actual_protocol, actual_port = resolve_device_login(result)
            device = Device(
                name=device_name,
                host=result.host,
                port=actual_port,
                vendor=vendor,
                region=policy.region,
                device_type=policy.device_type,
                protocol=actual_protocol,
                source="discovery",
                username=device_username,
                password_enc=password_enc,
                enable_password_enc=enable_password_enc,
                model=model,
                description=f"{description}，策略：{policy.name}",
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

    try:
        # 保持最多 2 倍并发数的运行 / 等待任务，大网段按窗口持续提交，避免一次性创建大量任务
        while len(pending) < max_workers * 2 and submit_next():
            pass
        while pending:
            if deadline_reached:
                break
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    deadline_reached = True
                    break
                done, pending = wait(
                    pending, timeout=remaining, return_when=FIRST_COMPLETED
                )
                if not done:
                    # 等待超时仍有任务在运行：停止提交并进入收尾，等待已开始目标结束
                    deadline_reached = True
                    break
            else:
                done, pending = wait(pending, return_when=FIRST_COMPLETED)
            handle_done(done)
            while len(pending) < max_workers * 2 and submit_next():
                pass
        if deadline_reached:
            # 取消尚未开始的任务，已开始的任务等待完成并回收结果，避免线程泄漏
            for future in list(pending):
                if future.cancel():
                    pending.discard(future)
                    cancelled_pending += 1
            if pending:
                done, pending = wait(pending, return_when=ALL_COMPLETED)
                handle_done(done)
                pending = set()
    finally:
        executor.shutdown(wait=True, cancel_futures=True)
    db.commit()

    if deadline_reached:
        # 达到最长执行时长：只要有成功发现即为部分成功，否则失败
        status = "partial" if succeeded else "failed"
    else:
        status = "success" if failed == 0 else ("partial" if succeeded else "failed")
    message = f"发现并加入 {succeeded} 台，失败 {failed} 台"
    if unmatched:
        message += f"（其中未匹配策略 {unmatched} 台）"
    if skipped:
        message += f"，跳过已存在 {skipped} 台"
    if deadline_reached:
        message += (
            f"；达到最长执行时长 {max_duration_hours} 小时，已停止提交剩余目标"
        )
        if cancelled_pending:
            message += f"（取消未开始目标 {cancelled_pending} 个）"
    if errors:
        message += "；" + "；".join(errors)
    return {
        "status": status,
        "total": total,
        "succeeded": succeeded,
        "failed": failed,
        "skipped": skipped,
        "unmatched": unmatched,
        "message": message,
    }
