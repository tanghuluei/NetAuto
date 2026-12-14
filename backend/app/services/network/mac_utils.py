"""MAC 地址工具：宽松格式校验、规范化存储、按命令模板格式转换输出。"""

import re

# 支持的常见输入格式：2 位冒号/连字符、2 位点、4 位分组（冒号/连字符/点）、无连接符 12 位
_MAC_PATTERNS = [
    re.compile(r"^([0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}$"),
    re.compile(r"^([0-9A-Fa-f]{2}\.){5}[0-9A-Fa-f]{2}$"),
    re.compile(r"^[0-9A-Fa-f]{4}([:\-.][0-9A-Fa-f]{4}){2}$"),
    re.compile(r"^[0-9A-Fa-f]{12}$"),
]

MAC_FORMATS = ["xxxx-xxxx-xxxx", "xxxx.xxxx.xxxx", "xxxxxxxxxxxx"]

MAC_FORMAT_HINT = (
    "支持格式: AA:BB:CC:DD:EE:FF / AA-BB-CC-DD-EE-FF / AA.BB.CC.DD.EE.FF / "
    "AABB-CCDD-EEFF / AABBCCDDEEFF"
)


def is_valid_mac(raw: str) -> bool:
    return bool(raw) and any(p.match(raw.strip()) for p in _MAC_PATTERNS)


def normalize_mac(raw: str) -> str:
    """宽松输入 → 统一存储格式 AA:BB:CC:DD:EE:FF（大写冒号 2 位分组）。"""
    hex12 = re.sub(r"[:\-.]", "", (raw or "").strip()).upper()
    return ":".join(hex12[i : i + 2] for i in range(0, 12, 2))


def format_mac(normalized: str, fmt: str) -> str:
    """将存储格式转换为命令模板要求的输出格式。

    fmt: 'xxxx-xxxx-xxxx' → AABB-CCDD-EEFF
         'xxxx.xxxx.xxxx' → AABB.CCDD.EEFF
         'xxxxxxxxxxxx'  → AABBCCDDEEFF
         其他/2 位冒号格式 → 保持 AA:BB:CC:DD:EE:FF
    """
    raw = re.sub(r"[:\-.]", "", (normalized or "").strip()).upper()
    if len(raw) != 12:
        return normalized
    if fmt == "xxxx-xxxx-xxxx":
        return f"{raw[0:4]}-{raw[4:8]}-{raw[8:12]}"
    if fmt == "xxxx.xxxx.xxxx":
        return f"{raw[0:4]}.{raw[4:8]}.{raw[8:12]}"
    if fmt == "xxxxxxxxxxxx":
        return raw
    return normalized
