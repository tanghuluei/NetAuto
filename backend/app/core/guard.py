"""高危命令 / 配置行拦截。

默认拒绝明显具有破坏性的命令（重启、清空配置、删除默认路由等）。
确有需要时，调用方可在请求中显式传 allow_dangerous=true 放行。
"""

import re

_RULES: list[tuple[re.Pattern, str]] = [
    (
        re.compile(r"^\s*reload(\s+(in|at)\s+\S+|\s+now)?\s*$", re.IGNORECASE),
        "重启设备",
    ),
    (
        re.compile(
            r"^\s*(write\s+erase|erase\s+(startup-config|nvram:)|delete\s+/force|"
            r"reset\s+saved-configuration|factory-reset|execute\s+factoryreset|"
            r"request\s+system\s+zeroize|format\s+\S+)\s*$",
            re.IGNORECASE,
        ),
        "清空配置 / 格式化存储",
    ),
    (
        re.compile(
            r"^\s*no\s+ip\s+route\s+0\.0\.0\.0\s+0\.0\.0\.0\s*$",
            re.IGNORECASE,
        ),
        "删除默认路由",
    ),
    (
        re.compile(
            r"^\s*undo\s+ip\s+route-static\s+0\.0\.0\.0\s+0\.0\.0\.0\s*$",
            re.IGNORECASE,
        ),
        "删除默认路由",
    ),
]


def scan_dangerous(text: str) -> list[dict]:
    findings: list[dict] = []
    for lineno, line in enumerate((text or "").splitlines(), start=1):
        stripped = line.strip()
        if not stripped:
            continue
        for pattern, reason in _RULES:
            if pattern.match(stripped):
                findings.append(
                    {"line": lineno, "content": stripped, "reason": reason}
                )
                break
    return findings


def format_findings(findings: list[dict], limit: int = 10) -> str:
    parts = []
    for item in findings[:limit]:
        parts.append(f"第{item['line']}行 [{item['reason']}] {item['content']}")
    if len(findings) > limit:
        parts.append(f"... 共 {len(findings)} 处")
    return "；".join(parts)
