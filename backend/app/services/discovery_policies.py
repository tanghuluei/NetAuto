"""自动发现策略：校验、规范化与匹配。

从 discovery_service.py 拆出的纯策略模块，不依赖数据库与扫描驱动，
便于单测与后续复用；原 discovery_service 继续 re-export 公共名称保持兼容。
"""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass
from functools import lru_cache

from app.drivers.registry import get_vendor_meta, mock_enabled
from app.services.settings_service import get_runtime_settings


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
