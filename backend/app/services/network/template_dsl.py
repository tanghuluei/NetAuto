"""业务工单命令模板 DSL：显式占位符与目标类型安全渲染。

模板只允许使用双花括号占位符 {{变量名}}（变量名两侧可有空白），例如：
- MAC白名单: {{MAC}} {{IP}} {{申请人}} {{事由}} {{WIFI}}
- 国际网权限: {{MAC}} {{申请人}} {{事由}} {{WIFI}}
- IP-MAC绑定: {{SERVER}} {{SCOPE_ID}} {{IP}} {{MAC}} {{申请人}} {{事由}}

安全规则：
1. 保存模板与渲染模板时都先校验语法与变量范围，旧版单花括号 {MAC} 会被拒绝；
2. 网络设备 CLI 模板：变量值必须先通过单行安全文本 / 结构化格式校验，再按字面替换，
   不允许换行、控制字符或 CLI 元字符，防止注入额外设备命令；
3. DHCP PowerShell 模板：变量值不写入脚本文本，而是编码为 Base64 JSON 通过参数传入，
   模板占位符编译为 PowerShell 变量引用 ${__netauto_XXX}，从根上避免引号 / 分号 /
   花括号逃逸；模板保存时禁止占位符出现在单引号字符串内（PowerShell 单引号不展开变量）。
"""

from __future__ import annotations

import base64
import ipaddress
import json
import re
import unicodedata
from typing import Any

from app.services.network.mac_utils import is_valid_mac

MAX_FREE_TEXT_LENGTH = 512

# 各申请类型允许的 DSL 变量（与前端命令模板提示、内置模板保持一致）
MODULE_VARIABLES: dict[str, tuple[str, ...]] = {
    "mac_whitelist": ("MAC", "IP", "申请人", "事由", "WIFI"),
    "ip_binding": ("SERVER", "SCOPE_ID", "IP", "MAC", "申请人", "事由"),
    "international": ("MAC", "申请人", "事由", "WIFI"),
}

# PowerShell 参数变量使用 ASCII 键名，避免远端 / 本地 PowerShell 对中文变量名的兼容差异
PS_VARIABLE_KEYS: dict[str, str] = {
    "MAC": "MAC",
    "IP": "IP",
    "SERVER": "SERVER",
    "SCOPE_ID": "SCOPE_ID",
    "申请人": "APPLICANT",
    "事由": "REASON",
    "WIFI": "WIFI",
}

ALL_VARIABLES: tuple[str, ...] = tuple(
    dict.fromkeys(name for names in MODULE_VARIABLES.values() for name in names)
)

_LEGACY_PLACEHOLDER_RE = re.compile(
    r"(?<!\{)\{(?P<name>"
    + "|".join(re.escape(name) for name in sorted(ALL_VARIABLES, key=len, reverse=True))
    + r")\}(?!\})"
)

# 网络设备 CLI 文本变量允许的 ASCII 字符；非 ASCII 允许字母 / 数字 / 组合符 / 标点 / 空格，
# 覆盖中文姓名、中文标点与常见业务名称，同时排除所有 ASCII shell / CLI 元字符。
_CLI_SAFE_ASCII = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789 ._-,/+@:()"
)

_STRUCTURED_VARIABLES = frozenset({"MAC", "IP", "SERVER", "SCOPE_ID"})
_FREE_TEXT_VARIABLES = frozenset({"申请人", "事由", "WIFI"})


class TemplateDslError(ValueError):
    """命令模板 DSL 语法错误或变量取值不符合安全规则。"""


def engine_for_business_type(business_type: str) -> str:
    """申请类型对应的模板渲染引擎：ip_binding 使用 PowerShell，其余使用设备 CLI。"""
    if business_type not in MODULE_VARIABLES:
        raise TemplateDslError(f"不支持的申请类型: {business_type}")
    return "powershell" if business_type == "ip_binding" else "cli"


def migrate_legacy_placeholders(text: str) -> str:
    """把旧版单花括号变量 {MAC} 转换为 DSL 双花括号 {{MAC}}，不改动 PowerShell 脚本花括号。"""
    return _LEGACY_PLACEHOLDER_RE.sub(
        lambda match: "{{" + match.group("name") + "}}", text or ""
    )


def _line_number(content: str, pos: int) -> int:
    return content.count("\n", 0, pos) + 1


def _validate_template_chars(content: str) -> None:
    """模板本身只允许换行 / 回车 / 制表符，拒绝其他控制字符与格式字符。"""
    for pos, char in enumerate(content):
        if char in ("\n", "\r", "\t"):
            continue
        category = unicodedata.category(char)
        if ord(char) < 32 or ord(char) == 127 or category in {"Cc", "Cf", "Cs", "Co", "Cn"}:
            raise TemplateDslError(
                f"模板第 {_line_number(content, pos)} 行包含非法控制字符或格式字符"
            )


def _parse_template(content: str) -> list[tuple[str, str, int, int]]:
    """把模板解析为 literal / var token 列表；仅双花括号 {{名称}} 是占位符。"""
    tokens: list[tuple[str, str, int, int]] = []
    index = 0
    literal_start = 0
    length = len(content)
    while index < length:
        if content.startswith("{{", index):
            close = content.find("}}", index + 2)
            if close == -1:
                raise TemplateDslError(
                    f"模板第 {_line_number(content, index)} 行存在未闭合的“{{{{”占位符"
                )
            raw_name = content[index + 2 : close]
            name = raw_name.strip()
            if (
                not name
                or "{" in raw_name
                or "}" in raw_name
                or "\n" in raw_name
                or "\r" in raw_name
            ):
                raise TemplateDslError(
                    f"模板第 {_line_number(content, index)} 行占位符格式错误，"
                    f"请使用 {{{{变量名}}}} 形式"
                )
            if index > literal_start:
                tokens.append(("literal", content[literal_start:index], literal_start, index))
            tokens.append(("var", name, index, close + 2))
            index = close + 2
            literal_start = index
            continue
        index += 1
    if literal_start < length:
        tokens.append(("literal", content[literal_start:], literal_start, length))
    return tokens


def _single_quoted_ranges(content: str) -> list[tuple[int, int]]:
    """粗略扫描 PowerShell 单引号字符串区间（处理 '' 转义），用于禁止占位符写在单引号内。"""
    ranges: list[tuple[int, int]] = []
    index = 0
    length = len(content)
    while index < length:
        char = content[index]
        if char == "#":
            # 行注释直到行尾（字符串内的 # 已在引号分支中跳过）
            newline = content.find("\n", index)
            if newline == -1:
                break
            index = newline + 1
            continue
        if char == "'":
            start = index
            index += 1
            while index < length:
                if content[index] == "'":
                    if index + 1 < length and content[index + 1] == "'":
                        index += 2
                        continue
                    index += 1
                    ranges.append((start, index))
                    break
                index += 1
            else:
                ranges.append((start, length))
            continue
        if char == '"':
            index += 1
            while index < length:
                if content[index] == "`" and index + 1 < length:
                    index += 2
                    continue
                if content[index] == '"':
                    index += 1
                    if index < length and content[index] == '"':
                        index += 1
                        continue
                    break
                index += 1
            continue
        index += 1
    return ranges


def validate_command_template(template_content: str, business_type: str) -> tuple[str, ...]:
    """校验命令模板 DSL 语法与变量范围，返回模板使用的变量名（按出现顺序去重）。"""
    allowed = MODULE_VARIABLES.get(business_type)
    if allowed is None:
        raise TemplateDslError(f"不支持的申请类型: {business_type}")
    content = template_content or ""
    if not content.strip():
        raise TemplateDslError("模板内容不能为空")
    _validate_template_chars(content)

    legacy = _LEGACY_PLACEHOLDER_RE.search(content)
    if legacy:
        name = legacy.group("name")
        raise TemplateDslError(
            f"检测到旧版单花括号占位符 {{{name}}}，请改为 DSL 双花括号语法 {{{{{name}}}}}"
        )

    tokens = _parse_template(content)
    used: list[str] = []
    for kind, name, start, _end in tokens:
        if kind != "var":
            continue
        if name not in allowed:
            raise TemplateDslError(
                f"当前申请类型不支持模板变量 {{{{{name}}}}}，可用变量: "
                + " ".join("{{" + item + "}}" for item in allowed)
            )
        if name not in used:
            used.append(name)

    if business_type == "ip_binding":
        single_ranges = _single_quoted_ranges(content)
        for kind, name, start, _end in tokens:
            if kind == "var" and any(
                range_start <= start < range_end for range_start, range_end in single_ranges
            ):
                raise TemplateDslError(
                    f"PowerShell 模板第 {_line_number(content, start)} 行占位符 "
                    f"{{{{{name}}}}} 不能放在单引号字符串内（单引号不会展开变量），"
                    "请改用双引号或不加引号"
                )
    else:
        # 网络设备 CLI 自由文本变量不能直接出现在行首，避免变量值成为一条独立命令
        for kind, name, start, _end in tokens:
            if kind != "var" or name not in _FREE_TEXT_VARIABLES:
                continue
            line_start = (
                max(content.rfind("\n", 0, start), content.rfind("\r", 0, start)) + 1
            )
            if not content[line_start:start].strip():
                raise TemplateDslError(
                    f"网络设备模板第 {_line_number(content, start)} 行自由文本占位符 "
                    f"{{{{{name}}}}} 前必须有命令关键字（不能位于行首）"
                )
    return tuple(used)


def _structured_value(name: str, value: Any) -> str:
    text = str(value if value is not None else "").strip()
    if name == "MAC":
        # 复用 mac_utils 的宽松格式校验，支持冒号 / 连字符 / 点分 / 无分隔 12 位格式
        if not is_valid_mac(text):
            raise TemplateDslError(f"模板变量 {name} 的 MAC 格式非法: {text[:40]}")
        return text
    try:
        parsed = ipaddress.ip_address(text)
    except ValueError as exc:
        raise TemplateDslError(f"模板变量 {name} 的 IP 地址格式非法: {text[:40]}") from exc
    return str(parsed)


def validate_structured_value(name: str, value: Any) -> str:
    """校验结构化变量（MAC / IP / SERVER / SCOPE_ID），供渲染与执行器兜底复用。"""
    if name not in _STRUCTURED_VARIABLES:
        raise TemplateDslError(f"不支持的模板变量: {name}")
    return _structured_value(name, value)


def _validate_cli_text(label: str, text: str) -> str:
    if len(text) > MAX_FREE_TEXT_LENGTH:
        raise TemplateDslError(f"{label}长度不能超过 {MAX_FREE_TEXT_LENGTH} 个字符")
    for char in text:
        if char in ("\r", "\n", "\t"):
            raise TemplateDslError(f"{label}不能包含换行或制表符")
        category = unicodedata.category(char)
        if ord(char) < 128:
            if char in _CLI_SAFE_ASCII:
                continue
            raise TemplateDslError(
                f"{label}包含不允许的字符 {char!r}（仅允许中英文、数字、空格和 ._- ,/+@:() ）"
            )
        if category in {"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"}:
            raise TemplateDslError(f"{label}包含非法控制字符或格式字符")
        if category.startswith(("L", "N", "M", "P")) or category == "Zs":
            continue
        raise TemplateDslError(f"{label}包含不允许的字符 {char!r}")
    return text


def _validate_powershell_text(label: str, text: str) -> str:
    if len(text) > MAX_FREE_TEXT_LENGTH:
        raise TemplateDslError(f"{label}长度不能超过 {MAX_FREE_TEXT_LENGTH} 个字符")
    for char in text:
        category = unicodedata.category(char)
        if (
            char in ("\r", "\n", "\t", "\x00")
            or category in {"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"}
        ):
            raise TemplateDslError(f"{label}不能包含换行、控制字符或格式字符")
    return text


def validate_user_text(value: Any, *, engine: str, label: str) -> str:
    """入口校验用户自由文本字段；engine=cli 时按设备 CLI 安全字符集，powershell 时只禁控制符。"""
    text = "" if value is None else str(value)
    if engine == "powershell":
        return _validate_powershell_text(label, text)
    if engine == "cli":
        return _validate_cli_text(label, text)
    raise TemplateDslError(f"不支持的校验引擎: {engine}")


def _validate_variable_value(name: str, value: Any, business_type: str) -> str:
    if name in _STRUCTURED_VARIABLES:
        return _structured_value(name, value)
    text = "" if value is None else str(value)
    if engine_for_business_type(business_type) == "powershell":
        return _validate_powershell_text(f"模板变量 {name}", text)
    return _validate_cli_text(f"模板变量 {name}", text)


def _require_variable(name: str, variables: dict[str, Any]) -> Any:
    if name not in variables:
        raise TemplateDslError(f"缺少模板变量 {name} 的取值")
    return variables[name]


def render_cli_template(
    template_content: str, business_type: str, variables: dict[str, Any]
) -> str:
    """按网络设备 CLI 引擎渲染模板：变量值严格单行安全校验后字面替换。"""
    if business_type not in ("mac_whitelist", "international"):
        raise TemplateDslError("网络设备 CLI 模板仅支持 MAC白名单 / 国际网权限")
    validate_command_template(template_content, business_type)
    parts: list[str] = []
    for kind, value, _start, _end in _parse_template(template_content or ""):
        if kind == "literal":
            parts.append(value)
        else:
            raw = _require_variable(value, variables)
            parts.append(_validate_variable_value(value, raw, business_type))
    return "".join(parts)


def render_powershell_preview(
    template_content: str, variables: dict[str, Any]
) -> str:
    """生成仅用于预览 / 日志展示的 PowerShell 模板文本（绝不用于执行）。"""
    validate_command_template(template_content, "ip_binding")
    parts: list[str] = []
    for kind, value, _start, _end in _parse_template(template_content or ""):
        if kind == "literal":
            parts.append(value)
        else:
            raw = _require_variable(value, variables)
            parts.append(_validate_variable_value(value, raw, "ip_binding"))
    return "".join(parts)


def compile_powershell_template(template_content: str) -> tuple[str, tuple[str, ...]]:
    """编译 PowerShell 模板：占位符编译为 ${__netauto_XXX} 变量引用，返回 (脚本文本, 使用变量)。"""
    used = validate_command_template(template_content, "ip_binding")
    parts: list[str] = []
    for kind, value, _start, _end in _parse_template(template_content or ""):
        if kind == "literal":
            parts.append(value)
        else:
            key = PS_VARIABLE_KEYS[value]
            parts.append("${__netauto_" + key + "}")
    return "".join(parts), used


def encode_powershell_payload(
    variables: dict[str, Any], used_variables: tuple[str, ...]
) -> str:
    """把模板所需变量编码为 Base64 JSON 参数，用户输入不会出现在 PowerShell 脚本文本中。"""
    payload = {
        PS_VARIABLE_KEYS[name]: _validate_variable_value(
            name, _require_variable(name, variables), "ip_binding"
        )
        for name in used_variables
    }
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return base64.b64encode(raw).decode("ascii")


def powershell_assignments(used_variables: tuple[str, ...]) -> str:
    """生成从 ${__netauto_data} JSON 取出变量值的 PowerShell 赋值语句。"""
    return "".join(
        f"$__netauto_{PS_VARIABLE_KEYS[name]} = [string]$__netauto_data.{PS_VARIABLE_KEYS[name]}; "
        for name in used_variables
    )
