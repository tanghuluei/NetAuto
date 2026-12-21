"""配置检查：按规则检查设备配置中是否存在指定配置片段。

规则结构：统一规则同时支持「整份配置步骤」与「配置块分支」两部分：
- 配置块：先按起始/结尾条件逐行匹配出所有配置块（如接口块，块内容包含起始行和结尾行），
  再在每个配置块内按「分支判断」执行：
  每个分支由一条判断条件（不作为检查项）和一组检查项组成；判断条件支持包含/正则/取反/
  块内为空，命中后按分支的组合表达式检查这些检查项；一个配置块命中任意一个分支通过即视为
  正常，未命中任何分支判断条件或命中的分支检查项未通过则视为未通过。
- 整份配置：仅对未被任何配置块覆盖的配置文本执行规则级步骤；
- 命中配置块的按分支逻辑检查；未命中任何配置块时配置块部分忽略，由整份配置步骤决定；
  两部分都通过时整条规则通过。
- 步骤内检查项按用户自定义表达式组合：用 1 开始的序号引用检查项，支持 and / or / not 与括号，
  如 1 and (2 or 3)；未填写表达式时兼容旧规则按 relation（and=且 / or=或）组合；
- 步骤间为「前一步通过才检查下一步」，某一步不通过即停止；
- 每个检查项按 contains（配置文本包含）/ regex（正则匹配）判断。
"""

from __future__ import annotations

import logging
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.db import SessionLocal
from app.drivers.base import DriverError
from app.models import (
    Backup,
    ConfigCheckResult,
    ConfigCheckRule,
    ConfigCheckRun,
    Device,
)
from app.models.base import utcnow
from app.services.concurrency import clamp_task_concurrency, global_concurrency_slot
from app.services.device_service import fetch_config
from app.services.task_heartbeat import TaskHeartbeat

logger = logging.getLogger(__name__)

RELATION_LABELS = {"and": "且", "or": "或"}
MODE_LABELS = {"contains": "包含", "regex": "正则"}
CONDITION_MODE_LABELS = {
    "contains": "包含",
    "regex": "正则",
    "not_contains": "不包含（取反）",
    "not_regex": "不正则（取反）",
    "empty": "块内为空",
}
CHECK_TYPE_LABELS = {"unified": "统一规则", "text": "整份配置", "block": "配置块"}


def default_expression(relation: str | None, item_count: int) -> str:
    """旧规则未保存表达式时，按 relation 为全部检查项生成默认表达式。"""
    if item_count <= 0:
        return ""
    sep = " or " if relation == "or" else " and "
    return sep.join(str(index) for index in range(1, item_count + 1))


def _tokenize_expression(expression: str) -> list[tuple[str, str, int]]:
    """把组合表达式拆成 token；支持 and/or/not、且/或/非、&&/||/!/&/| 与括号。"""
    tokens: list[tuple[str, str, int]] = []
    text = expression.replace("（", "(").replace("）", ")")
    index = 0
    total = len(text)
    while index < total:
        char = text[index]
        if char.isspace():
            index += 1
            continue
        if char.isdigit():
            end = index
            while end < total and text[end].isdigit():
                end += 1
            tokens.append(("num", text[index:end], index))
            index = end
            continue
        if text.startswith("&&", index):
            tokens.append(("and", "&&", index))
            index += 2
            continue
        if text.startswith("||", index):
            tokens.append(("or", "||", index))
            index += 2
            continue
        single_ops = {"&": ("and", "&"), "|": ("or", "|"), "!": ("not", "!")}
        if char in single_ops:
            kind, value = single_ops[char]
            tokens.append((kind, value, index))
            index += 1
            continue
        if char in "()":
            tokens.append((char, char, index))
            index += 1
            continue
        if char in "且或非":
            kind = {"且": "and", "或": "or", "非": "not"}[char]
            tokens.append((kind, char, index))
            index += 1
            continue
        if char.isascii() and (char.isalpha() or char == "_"):
            end = index
            while end < total and text[end].isascii() and (text[end].isalnum() or text[end] == "_"):
                end += 1
            word = text[index:end]
            lowered = word.lower()
            if lowered in ("and", "or", "not"):
                tokens.append((lowered, word, index))
            else:
                raise ValueError(
                    f"第 {index + 1} 个字符处存在不支持的标记「{word}」，检查项请使用序号引用"
                )
            index = end
            continue
        raise ValueError(f"第 {index + 1} 个字符「{char}」无法识别")
    return tokens


class _ExpressionParser:
    """递归下降解析组合表达式，避免使用 eval；优先级 not > and > or。"""

    def __init__(self, tokens: list[tuple[str, str, int]], item_count: int) -> None:
        self.tokens = tokens
        self.item_count = item_count
        self.pos = 0
        self.used: set[int] = set()

    def parse(self) -> tuple:
        if not self.tokens:
            raise ValueError("组合表达式不能为空")
        node = self._parse_or()
        if self.pos < len(self.tokens):
            token = self.tokens[self.pos]
            raise ValueError(f"表达式在「{token[1]}」处存在多余内容")
        return node

    def _peek(self) -> tuple[str, str, int] | None:
        return self.tokens[self.pos] if self.pos < len(self.tokens) else None

    def _advance(self) -> tuple[str, str, int]:
        token = self.tokens[self.pos]
        self.pos += 1
        return token

    def _parse_or(self) -> tuple:
        node = self._parse_and()
        while (token := self._peek()) is not None and token[0] == "or":
            self._advance()
            node = ("or", node, self._parse_and())
        return node

    def _parse_and(self) -> tuple:
        node = self._parse_not()
        while (token := self._peek()) is not None and token[0] == "and":
            self._advance()
            node = ("and", node, self._parse_not())
        return node

    def _parse_not(self) -> tuple:
        token = self._peek()
        if token is not None and token[0] == "not":
            self._advance()
            return ("not", self._parse_not())
        return self._parse_primary()

    def _parse_primary(self) -> tuple:
        token = self._peek()
        if token is None:
            raise ValueError("表达式不完整，缺少检查项序号")
        kind, value, _ = token
        if kind == "num":
            self._advance()
            index = int(value)
            if index < 1 or index > self.item_count:
                raise ValueError(
                    f"检查项序号 {index} 超出范围（当前步骤共 {self.item_count} 条检查项）"
                )
            self.used.add(index)
            return ("num", index)
        if kind == "(":
            self._advance()
            node = self._parse_or()
            closing = self._peek()
            if closing is None or closing[0] != ")":
                raise ValueError("表达式括号未闭合")
            self._advance()
            return node
        if kind == ")":
            raise ValueError("表达式存在多余的右括号")
        raise ValueError(f"表达式在「{value}」处缺少检查项序号")


def parse_expression(expression: str, item_count: int, require_all: bool = True) -> tuple:
    """校验并解析组合表达式，返回可供执行的语法树。"""
    parser = _ExpressionParser(_tokenize_expression(expression), item_count)
    node = parser.parse()
    if require_all:
        missing = [index for index in range(1, item_count + 1) if index not in parser.used]
        if missing:
            refs = "、".join(str(index) for index in missing)
            raise ValueError(f"表达式未引用第 {refs} 条检查项")
    return node


def _eval_expression(node: tuple, matched: list[bool]) -> bool:
    kind = node[0]
    if kind == "num":
        index = int(node[1])
        return bool(matched[index - 1]) if 1 <= index <= len(matched) else False
    if kind == "not":
        return not _eval_expression(node[1], matched)
    if kind == "and":
        return _eval_expression(node[1], matched) and _eval_expression(node[2], matched)
    if kind == "or":
        return _eval_expression(node[1], matched) or _eval_expression(node[2], matched)
    return False


def _normalize_check_group(
    relation: str,
    expression: str | None,
    remark: str | None,
    item_inputs: list[Any],
    prefix: str,
) -> dict[str, Any]:
    """校验并标准化一组检查项及其组合表达式；步骤与配置块分支共用。"""
    if relation not in RELATION_LABELS:
        raise ValueError(f"{prefix}的关系只能是「且」或「或」")
    if not item_inputs:
        raise ValueError(f"{prefix}至少需要一条检查项")
    items: list[dict[str, Any]] = []
    for item in item_inputs:
        # 只去掉首尾换行，行内前导空格在多空格缩进的配置里有意义
        content = (item.content or "").strip("\r\n")
        if not content.strip():
            raise ValueError(f"{prefix}存在空的检查内容")
        mode = item.mode or "regex"
        if mode not in MODE_LABELS:
            raise ValueError(f"{prefix}的匹配方式不支持: {mode}")
        if mode == "regex":
            try:
                re.compile(content, re.MULTILINE)
            except re.error as exc:
                raise ValueError(f"{prefix}的正则表达式无效: {exc}") from exc
        items.append({"content": content, "mode": mode})
    expression = (expression or "").strip()
    if not expression:
        # 未填写表达式时沿用旧行为：按 relation 组合全部检查项
        expression = default_expression(relation, len(items))
    try:
        parse_expression(expression, len(items), require_all=True)
    except ValueError as exc:
        raise ValueError(f"{prefix}组合表达式无效: {exc}") from exc
    return {
        "relation": relation,
        "expression": expression,
        "remark": (remark or "").strip(),
        "items": items,
    }


def normalize_steps(steps: list[Any]) -> list[dict[str, Any]]:
    """校验并标准化规则步骤：至少一个步骤，每个步骤至少一条检查项，正则必须可编译。"""
    if not steps:
        raise ValueError("请至少配置一个检查步骤")
    normalized: list[dict[str, Any]] = []
    for step_index, step in enumerate(steps, start=1):
        normalized.append(
            _normalize_check_group(
                step.relation or "and",
                getattr(step, "expression", ""),
                step.remark,
                list(step.items or []),
                f"第 {step_index} 步",
            )
        )
    return normalized


def _shift_expression(expression: str, offset: int) -> str:
    """把表达式中的检查项序号整体向后偏移，用于合并旧版多步骤检查项。"""
    if offset <= 0:
        return expression
    return re.sub(
        r"(?<!\d)(\d+)(?!\d)",
        lambda match: str(int(match.group(1)) + offset),
        expression,
    )


def combine_branch_checks(groups: list[dict[str, Any]]) -> dict[str, Any]:
    """把多组步骤级检查合并成一个组合表达式与检查项列表。

    配置块分支直接展示检查项、不再暴露步骤层级；兼容旧版分支下存在多个串联步骤
    的数据：步骤间按「且」合并，并把后续步骤表达式中的检查项序号重新编号。
    """
    if not groups:
        return {"expression": "", "items": []}
    if len(groups) == 1:
        group = groups[0]
        return {
            "expression": (group.get("expression") or "").strip(),
            "items": list(group.get("items") or []),
        }
    merged_items: list[dict[str, Any]] = []
    parts: list[str] = []
    for group in groups:
        group_items = list(group.get("items") or [])
        expression = (group.get("expression") or "").strip()
        if not expression:
            expression = default_expression("and", len(group_items))
        expression = _shift_expression(expression, len(merged_items))
        parts.append(f"({expression})")
        merged_items.extend(group_items)
    return {"expression": " and ".join(parts), "items": merged_items}


def branch_checks_from_steps(steps: list[Any]) -> dict[str, Any]:
    """从分支存储的检查步骤中提取直接检查项与组合表达式（兼容旧多步骤数据）。"""
    groups: list[dict[str, Any]] = []
    for step in steps or []:
        relation = step.relation or "and"
        items = [
            {"content": item.content or "", "mode": item.mode or "regex"}
            for item in step.items or []
        ]
        expression = (getattr(step, "expression", "") or "").strip()
        if not expression:
            expression = default_expression(relation, len(items))
        groups.append({"expression": expression, "items": items})
    return combine_branch_checks(groups)


def normalize_branches(branches: list[Any]) -> list[dict[str, Any]]:
    """校验配置块检查分支：至少一个分支，判断条件必填（块内为空除外），检查项可为空。

    分支判断条件仅用于判断配置块内是否存在某段配置（命中后才按组合表达式检查该分支的
    检查项）；同一配置块命中任意一个分支通过即视为块通过。分支未配置检查项时，判断条件
    命中即视为该分支通过（便于空接口直接通过）。
    """
    if not branches:
        raise ValueError("请至少配置一个配置块分支判断")
    normalized: list[dict[str, Any]] = []
    for branch_index, branch in enumerate(branches, start=1):
        condition_mode = branch.condition_mode or "regex"
        if condition_mode not in CONDITION_MODE_LABELS:
            raise ValueError(
                f"第 {branch_index} 个分支的判断条件匹配方式不支持: {condition_mode}"
            )
        condition_content = (branch.condition_content or "").strip("\r\n")
        if condition_mode == "empty":
            # 块内为空无需判断条件内容，避免前端残留文本造成误解
            condition_content = ""
        else:
            if not condition_content.strip():
                raise ValueError(f"第 {branch_index} 个分支的判断条件不能为空")
            if "\n" in condition_content or "\r" in condition_content:
                raise ValueError(f"第 {branch_index} 个分支的判断条件仅支持单行")
            if condition_mode in ("regex", "not_regex"):
                try:
                    re.compile(condition_content, re.MULTILINE)
                except re.error as exc:
                    raise ValueError(
                        f"第 {branch_index} 个分支的判断条件正则表达式无效: {exc}"
                    ) from exc

        expression = (getattr(branch, "expression", "") or "").strip()
        item_inputs = list(getattr(branch, "items", None) or [])
        legacy_steps = list(getattr(branch, "steps", None) or [])
        if not item_inputs and legacy_steps:
            # 兼容上一版分支结构：把多个检查步骤合并为直接检查项 + 组合表达式
            try:
                checks = combine_branch_checks(normalize_steps(legacy_steps))
            except ValueError as exc:
                raise ValueError(f"第 {branch_index} 个分支: {exc}") from exc
        elif not item_inputs:
            if expression:
                raise ValueError(f"第 {branch_index} 个分支未配置检查项时不能填写组合表达式")
            checks = {"expression": "", "items": []}
        else:
            group = _normalize_check_group(
                "and",
                expression,
                "",
                item_inputs,
                f"第 {branch_index} 个分支",
            )
            checks = {"expression": group["expression"], "items": group["items"]}
        normalized.append(
            {
                "condition_content": condition_content,
                "condition_mode": condition_mode,
                "remark": (branch.remark or "").strip(),
                "expression": checks["expression"],
                "items": checks["items"],
            }
        )
    return normalized


def legacy_block_branch(steps: list[dict[str, Any]]) -> dict[str, Any]:
    """把旧版块检查的规则级步骤包装成默认分支，判断条件 .* 命中任意配置块。"""
    checks = combine_branch_checks(steps)
    return {
        "condition_content": ".*",
        "condition_mode": "regex",
        "remark": "默认分支（兼容旧规则）",
        "expression": checks["expression"],
        "items": checks["items"],
    }


def normalize_block_check(
    check_type: str | None,
    start_content: str | None,
    start_mode: str | None,
    end_content: str | None,
    end_mode: str | None,
) -> dict[str, str]:
    """校验并标准化统一规则的配置块条件；未配置起始条件时清空块条件。

    旧客户端传 check_type=text 时忽略块条件；传 check_type=block 时起始条件必填；
    统一规则 check_type=unified 时块条件可选，由是否配置分支判断决定。
    """
    kind = check_type or "unified"
    if kind not in CHECK_TYPE_LABELS:
        raise ValueError(f"不支持的检查类型: {kind}")
    if kind == "text":
        return {
            "check_type": "unified",
            "block_start_content": "",
            "block_start_mode": "regex",
            "block_end_content": "",
            "block_end_mode": "regex",
        }

    start = (start_content or "").strip("\r\n")
    if not start.strip():
        if kind == "block":
            raise ValueError("配置块检查需要填写起始条件")
        return {
            "check_type": "unified",
            "block_start_content": "",
            "block_start_mode": "regex",
            "block_end_content": "",
            "block_end_mode": "regex",
        }
    if "\n" in start or "\r" in start:
        raise ValueError("配置块起始条件仅支持单行")
    start_mode = start_mode or "regex"
    if start_mode not in MODE_LABELS:
        raise ValueError(f"配置块起始条件的匹配方式不支持: {start_mode}")
    if start_mode == "regex":
        try:
            re.compile(start, re.MULTILINE)
        except re.error as exc:
            raise ValueError(f"配置块起始条件的正则表达式无效: {exc}") from exc

    end = (end_content or "").strip("\r\n")
    end_mode = end_mode or "regex"
    if not end.strip():
        # 结尾条件可选：留空表示到下一个起始块或配置末尾
        end = ""
        end_mode = "regex"
    else:
        if "\n" in end or "\r" in end:
            raise ValueError("配置块结尾条件仅支持单行")
        if end_mode not in MODE_LABELS:
            raise ValueError(f"配置块结尾条件的匹配方式不支持: {end_mode}")
        if end_mode == "regex":
            try:
                re.compile(end, re.MULTILINE)
            except re.error as exc:
                raise ValueError(f"配置块结尾条件的正则表达式无效: {exc}") from exc

    return {
        "check_type": "unified",
        "block_start_content": start,
        "block_start_mode": start_mode,
        "block_end_content": end,
        "block_end_mode": end_mode,
    }


def rule_steps(rule: ConfigCheckRule) -> list[dict[str, Any]]:
    """把 ORM 规则转换成执行用的纯数据结构（仅整份配置检查的规则级步骤）。"""
    steps: list[dict[str, Any]] = []
    for step in rule.steps or []:
        # 配置块分支下的步骤由 rule_branches 处理
        if getattr(step, "branch_id", None) is not None:
            continue
        relation = step.relation or "and"
        items = [
            {"content": item.content or "", "mode": item.mode or "regex"}
            for item in step.items or []
        ]
        expression = (getattr(step, "expression", "") or "").strip()
        if not expression:
            expression = default_expression(relation, len(items))
        steps.append(
            {
                "step_no": step.step_no,
                "relation": relation,
                "expression": expression,
                "remark": step.remark or "",
                "items": items,
            }
        )
    return steps


def rule_block_config(rule: ConfigCheckRule) -> dict[str, str]:
    """提取规则中的配置块起止条件，供执行时匹配配置块。"""
    return {
        "check_type": "unified",
        "start_content": rule.block_start_content or "",
        "start_mode": rule.block_start_mode or "regex",
        "end_content": rule.block_end_content or "",
        "end_mode": rule.block_end_mode or "regex",
    }


def rule_branches(rule: ConfigCheckRule) -> list[dict[str, Any]]:
    """把配置块规则的分支判断转换成执行用的纯数据结构（分支直接包含检查项）。"""
    branches: list[dict[str, Any]] = []
    ordered = sorted(
        rule.branches or [],
        key=lambda branch: (
            branch.sort_order if branch.sort_order is not None else 0,
            branch.id or 0,
        ),
    )
    for branch in ordered:
        checks = branch_checks_from_steps(branch.steps or [])
        branches.append(
            {
                "index": len(branches) + 1,
                "condition": {
                    "content": branch.condition_content or "",
                    "mode": branch.condition_mode or "regex",
                },
                "remark": branch.remark or "",
                "expression": checks["expression"],
                "items": checks["items"],
            }
        )
    return branches


def _match_item(config: str, item: dict[str, Any]) -> dict[str, Any]:
    content = item["content"]
    mode = item["mode"]
    result: dict[str, Any] = {"content": content, "mode": mode, "matched": False, "error": ""}
    if not content.strip():
        result["error"] = "检查内容为空"
        return result
    if mode == "regex":
        try:
            result["matched"] = re.search(content, config, re.MULTILINE) is not None
        except re.error as exc:
            result["error"] = f"正则表达式无效: {exc}"
    else:
        result["matched"] = content in config
    return result


def evaluate_check_group(
    config: str,
    relation: str,
    expression: str | None,
    items: list[dict[str, Any]],
) -> dict[str, Any]:
    """按组合表达式检查一组检查项并返回逐项命中明细（步骤与配置块分支共用）。"""
    item_results = [_match_item(config or "", item) for item in items]
    expression = (expression or "").strip() or default_expression(
        relation, len(item_results)
    )
    expression_error = ""
    try:
        # 按自定义表达式对检查项布尔结果求值
        node = parse_expression(expression, len(item_results), require_all=False)
        passed = _eval_expression(
            node, [bool(item["matched"]) for item in item_results]
        )
    except ValueError as exc:
        passed = False
        expression_error = str(exc)
    return {
        "passed": passed,
        "expression": expression,
        "expression_error": expression_error,
        "items": item_results,
    }


def evaluate_steps(config: str, steps: list[dict[str, Any]]) -> dict[str, Any]:
    """按步骤顺序串联检查一段配置文本，返回每步命中明细与最终结果。"""
    step_results: list[dict[str, Any]] = []
    failed_step: int | None = None
    for step in steps:
        group = evaluate_check_group(
            config,
            step["relation"],
            step.get("expression"),
            step["items"],
        )
        step_results.append(
            {
                "step_no": step["step_no"],
                "relation": step["relation"],
                "expression": group["expression"],
                "expression_error": group["expression_error"],
                "remark": step.get("remark", ""),
                "passed": group["passed"],
                "items": group["items"],
            }
        )
        if not group["passed"]:
            failed_step = step["step_no"]
            break
    return {
        "passed": bool(step_results) and failed_step is None,
        "failed_step": failed_step,
        "steps": step_results,
    }


def evaluate_config(config: str, steps: list[dict[str, Any]]) -> dict[str, Any]:
    """整份配置检查：直接对完整配置文本执行步骤。"""
    result = evaluate_steps(config, steps)
    result["check_type"] = "text"
    return result


def _match_line(
    line: str,
    content: str,
    mode: str,
    pattern: re.Pattern[str] | None = None,
) -> tuple[bool, list[str | None]]:
    """按行匹配配置块的起始/结尾条件；正则模式返回捕获组用于提取块名。"""
    if mode == "regex":
        compiled = pattern or re.compile(content, re.MULTILINE)
        match = compiled.search(line)
        if match is None:
            return False, []
        return True, list(match.groups())
    return content in line, []


def _block_name(header: str, groups: list[str | None]) -> str:
    """块名优先取起始正则的捕获组，否则使用起始行原文。"""
    for value in groups:
        if value is not None and str(value).strip():
            return str(value).strip()
    return header


def _is_empty_block_body(lines: list[str], start: int, body_end: int) -> bool:
    """判断配置块起始行之后是否没有任何有效子配置（忽略空行与 # / ! 分隔符）。"""
    for line in lines[start + 1 : body_end]:
        stripped = line.strip()
        if stripped and stripped not in ("#", "!"):
            return False
    return True


def extract_blocks(config: str, block: dict[str, str]) -> list[dict[str, Any]]:
    """从配置文本中逐行扫描并提取所有匹配的配置块。

    - 起始/结尾条件按行匹配（包含=行内包含，正则=行内搜索），均为单行条件；
    - 块内容包含起始行与结尾行：未配置结尾或未匹配到结尾行时，包含起始行到下一个
      起始行之前或配置末尾，便于判断条件与检查项直接匹配起止行；
    - 遇到下一个起始行时优先截断为当前块边界，避免缺失结尾符时吞掉后续块；
    - 未配置结尾条件时，块持续到下一个起始行或配置末尾；
    - 返回起始/结束行下标（end_line 为不含的右边界），用于从整份配置中剔除已覆盖文本，
      并标记空配置块（只有起始行与空行/分隔符，没有任何子配置）。
    """
    lines = (config or "").splitlines()
    start_content = block.get("start_content", "")
    start_mode = block.get("start_mode", "regex")
    end_content = block.get("end_content", "")
    end_mode = block.get("end_mode", "regex")
    if not start_content.strip():
        return []

    start_pattern = re.compile(start_content, re.MULTILINE) if start_mode == "regex" else None
    end_pattern = (
        re.compile(end_content, re.MULTILINE)
        if end_content.strip() and end_mode == "regex"
        else None
    )

    blocks: list[dict[str, Any]] = []
    total = len(lines)
    index = 0
    while index < total:
        matched, groups = _match_line(lines[index], start_content, start_mode, start_pattern)
        if not matched:
            index += 1
            continue

        header = lines[index].strip()
        name = _block_name(header, groups)
        cursor = index + 1
        # end_line 为结尾行下标（包含在块内容内）；未匹配到结尾行时用 next_index 截断
        end_line: int | None = None
        next_index = total
        while cursor < total:
            # 下一个起始行优先作为边界，并留给下一轮继续匹配
            is_start, _ = _match_line(lines[cursor], start_content, start_mode, start_pattern)
            if is_start:
                next_index = cursor
                break
            if end_content.strip():
                is_end, _ = _match_line(lines[cursor], end_content, end_mode, end_pattern)
                if is_end:
                    end_line = cursor
                    next_index = cursor + 1
                    break
            cursor += 1

        right = end_line + 1 if end_line is not None else next_index
        # 结尾行若存在属于块边界，不参与空块判断
        body_end = end_line if end_line is not None else right
        blocks.append(
            {
                "index": len(blocks) + 1,
                "name": name,
                "header": header,
                "content": "\n".join(lines[index:right]),
                "start_line": index,
                "end_line": right,
                "empty": _is_empty_block_body(lines, index, body_end),
            }
        )
        index = next_index
    return blocks


def _match_condition(
    content: str, condition: dict[str, Any], is_empty: bool = False
) -> dict[str, Any]:
    """匹配分支判断条件；支持包含、正则、取反（不包含/不正则）与块内为空。"""
    raw = condition.get("content") or ""
    mode = condition.get("mode") or "regex"
    result: dict[str, Any] = {
        "content": raw,
        "mode": mode,
        "matched": False,
        "error": "",
    }
    if mode == "empty":
        result["matched"] = bool(is_empty)
        return result
    if mode in ("contains", "not_contains"):
        if not raw.strip():
            result["error"] = "判断条件为空"
            return result
        hit = raw in (content or "")
        result["matched"] = hit if mode == "contains" else not hit
        return result
    if mode in ("regex", "not_regex"):
        if not raw.strip():
            result["error"] = "判断条件为空"
            return result
        try:
            hit = re.search(raw, content or "", re.MULTILINE) is not None
        except re.error as exc:
            result["error"] = f"正则表达式无效: {exc}"
            return result
        result["matched"] = hit if mode == "regex" else not hit
        return result
    result["error"] = f"不支持的判断条件匹配方式: {mode}"
    return result


def evaluate_branch(
    content: str, branch: dict[str, Any], is_empty: bool = False
) -> dict[str, Any]:
    """执行单个分支：先判断条件是否命中，命中后才按表达式检查该分支的检查项。

    分支未配置检查项时，判断条件命中即视为该分支通过。
    """
    condition = _match_condition(content, branch["condition"], is_empty)
    if condition["matched"]:
        if not (branch.get("items") or []):
            passed = True
            expression = ""
            expression_error = ""
            items: list[dict[str, Any]] = []
        else:
            group = evaluate_check_group(
                content,
                "and",
                branch.get("expression"),
                branch.get("items") or [],
            )
            passed = group["passed"]
            expression = group["expression"]
            expression_error = group["expression_error"]
            items = group["items"]
    else:
        # 判断条件未命中时不执行分支检查项，避免展示无关的缺失项
        passed = False
        expression = (branch.get("expression") or "").strip()
        expression_error = ""
        items = []
    return {
        "index": branch["index"],
        "remark": branch.get("remark", ""),
        "condition": condition,
        "passed": bool(condition["matched"]) and passed,
        "expression": expression,
        "expression_error": expression_error,
        "items": items,
    }


def _evaluate_extracted_blocks(
    extracted: list[dict[str, Any]], branches: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], int, int]:
    """逐块执行分支判断，返回逐块明细、匹配块数与未通过块数。"""
    block_results: list[dict[str, Any]] = []
    for item in extracted:
        branch_results = [
            evaluate_branch(item["content"], branch, bool(item.get("empty")))
            for branch in branches
        ]
        passed = any(row["passed"] for row in branch_results)
        block_results.append(
            {
                "index": item["index"],
                "name": item["name"],
                "header": item["header"],
                "empty": bool(item.get("empty")),
                "passed": passed,
                # 配置块分支直接检查项，不再记录步骤号，保留字段兼容旧明细结构
                "failed_step": None,
                "branches": branch_results,
            }
        )
    matched_count = len(block_results)
    failed_count = sum(1 for row in block_results if not row["passed"])
    return block_results, matched_count, failed_count


def _residual_config(config: str, extracted: list[dict[str, Any]]) -> str:
    """剔除已被配置块覆盖的行，返回剩余配置文本供整份配置步骤检查。"""
    if not extracted:
        return config or ""
    lines = (config or "").splitlines()
    covered: set[int] = set()
    for item in extracted:
        covered.update(range(item["start_line"], item["end_line"]))
    return "\n".join(line for index, line in enumerate(lines) if index not in covered)


def evaluate_blocks(
    config: str, branches: list[dict[str, Any]], block: dict[str, str]
) -> dict[str, Any]:
    """兼容旧版纯配置块检查：提取所有匹配块，逐块按分支判断执行。"""
    extracted = extract_blocks(config, block)
    block_results, matched_count, failed_count = _evaluate_extracted_blocks(
        extracted, branches
    )
    return {
        "check_type": "block",
        "passed": matched_count > 0 and failed_count == 0,
        "matched_count": matched_count,
        "failed_count": failed_count,
        "block": {
            "start_content": block.get("start_content", ""),
            "start_mode": block.get("start_mode", "regex"),
            "end_content": block.get("end_content", ""),
            "end_mode": block.get("end_mode", "regex"),
        },
        "blocks": block_results,
    }


def evaluate_unified(
    config: str,
    steps: list[dict[str, Any]],
    branches: list[dict[str, Any]],
    block: dict[str, str],
) -> dict[str, Any]:
    """统一规则检查：命中配置块走分支逻辑，未覆盖的配置文本走整份配置步骤逻辑。

    - 配置块部分：提取所有匹配块逐块执行分支判断；未命中任何配置块且配置了整份配置步骤时
      忽略配置块部分（仅配置块的规则保持旧行为：未匹配到块视为未通过）；
    - 整份配置部分：只对未被任何配置块覆盖的配置文本执行规则级步骤；
    - 两部分都通过时整条规则通过。
    """
    has_blocks = bool((block.get("start_content") or "").strip()) and bool(branches)
    has_steps = bool(steps)
    detail: dict[str, Any] = {
        "check_type": "unified",
        "has_blocks": has_blocks,
        "has_steps": has_steps,
        "failed_step": None,
    }
    if not has_blocks and not has_steps:
        detail["passed"] = False
        return detail

    extracted: list[dict[str, Any]] = []
    block_passed = True
    if has_blocks:
        extracted = extract_blocks(config, block)
        block_results, matched_count, failed_count = _evaluate_extracted_blocks(
            extracted, branches
        )
        # 同时配置整份配置步骤时，未命中任何配置块则忽略配置块部分，由整份配置步骤决定结果
        block_ignored = matched_count == 0 and has_steps
        block_passed = (
            True
            if block_ignored
            else (matched_count > 0 and failed_count == 0)
        )
        detail.update(
            {
                "matched_count": matched_count,
                "failed_count": failed_count,
                "block": {
                    "start_content": block.get("start_content", ""),
                    "start_mode": block.get("start_mode", "regex"),
                    "end_content": block.get("end_content", ""),
                    "end_mode": block.get("end_mode", "regex"),
                },
                "blocks": block_results,
                "block_passed": block_passed,
                "block_ignored": block_ignored,
            }
        )

    if has_steps:
        target_config = _residual_config(config, extracted) if has_blocks else (config or "")
        step_result = evaluate_steps(target_config, steps)
        detail["steps"] = step_result["steps"]
        detail["failed_step"] = step_result["failed_step"]
        detail["text_passed"] = step_result["passed"]
    else:
        detail["text_passed"] = None

    detail["passed"] = block_passed and (detail["text_passed"] if has_steps else True)
    return detail


def _items_missing_items(items: list[dict[str, Any]]) -> list[str]:
    """取一组检查项中未命中的检查内容，用于结果摘要。"""
    return [
        item["content"]
        for item in items or []
        if not item.get("matched")
    ]


def _steps_missing_items(steps: list[dict[str, Any]]) -> list[str]:
    """取步骤列表中第一个未通过步骤的缺失检查项（兼容历史明细）。"""
    for step in steps or []:
        if not step.get("passed"):
            return _items_missing_items(step.get("items") or [])
    return []


def _block_missing_items(block: dict[str, Any]) -> list[str]:
    """取配置块中第一个未通过步骤的缺失检查项（兼容旧明细结构）。"""
    return _steps_missing_items(block.get("steps") or [])


def _missing_preview(missing: list[str]) -> str:
    """生成缺失项预览文本，最多展示第一项并截断。"""
    if not missing:
        return ""
    first = " ".join(missing[0].split())[:40]
    if len(missing) == 1:
        return f"缺少 {first}"
    return f"缺少 {len(missing)} 项（如 {first}）"


def summarize_block_result(detail: dict[str, Any]) -> str:
    """把配置块检查明细压缩成一句结果说明，突出具体哪些块缺少哪些配置。"""
    matched = int(detail.get("matched_count") or 0)
    if matched == 0:
        return "未匹配到配置块"
    blocks = detail.get("blocks") or []
    failed_blocks = [block for block in blocks if not block.get("passed")]
    if not failed_blocks:
        return f"匹配 {matched} 个配置块，全部通过"

    previews: list[str] = []
    for block in failed_blocks[:3]:
        block_name = block.get("name", "配置块")
        branches = block.get("branches") or []
        if branches:
            # 新结构：先看是否有判断条件命中，再从命中的分支中找未通过项
            matched_branches = [
                branch
                for branch in branches
                if (branch.get("condition") or {}).get("matched")
            ]
            if not matched_branches:
                previews.append(f"{block_name} 未命中任何分支判断条件")
                continue
            failed_branch = next(
                (branch for branch in matched_branches if not branch.get("passed")),
                matched_branches[0],
            )
            if "items" in failed_branch:
                missing = _items_missing_items(failed_branch.get("items") or [])
            else:
                # 兼容上一版分支明细：检查步骤挂在分支 steps 下
                missing = _steps_missing_items(failed_branch.get("steps") or [])
            preview = _missing_preview(missing)
            previews.append(f"{block_name} {preview or '分支检查未通过'}")
        else:
            # 兼容历史明细：步骤直接挂在块上
            preview = _missing_preview(_block_missing_items(block))
            previews.append(f"{block_name} {preview or '未通过'}")
    suffix = " 等" if len(failed_blocks) > 3 else ""
    return (
        f"匹配 {matched} 个配置块，{len(failed_blocks)} 个未通过: "
        f"{'；'.join(previews)}{suffix}"
    )


def _summarize_steps_part(detail: dict[str, Any], prefix: str = "") -> str:
    """压缩整份配置步骤检查明细；兼容旧明细缺少 text_passed 的情况。"""
    steps = detail.get("steps") or []
    if not steps:
        return ""
    passed = detail.get("text_passed")
    if passed is None:
        passed = detail.get("passed")
    if passed:
        return f"{prefix}全部 {len(steps)} 个步骤通过"
    failed = next((step for step in steps if not step.get("passed")), None)
    if failed is None:
        return f"{prefix}检查未通过"
    expression = (failed.get("expression") or "").strip()
    if not expression:
        expression = RELATION_LABELS.get(failed.get("relation", "and"), "且")
    if len(expression) > 80:
        expression = f"{expression[:77]}..."
    missing = [item["content"] for item in failed.get("items", []) if not item.get("matched")]
    text = f"{prefix}第 {failed.get('step_no')} 步未通过（{expression}）"
    if missing:
        preview = ", ".join(" ".join(content.split())[:40] for content in missing[:3])
        text += f": 缺失 {len(missing)} 条，如 {preview}"
    return text


def summarize_result(detail: dict[str, Any]) -> str:
    """把检查明细压缩成一句结果说明，便于列表展示。"""
    check_type = detail.get("check_type")
    if check_type == "block":
        return summarize_block_result(detail)
    if check_type != "unified":
        steps = detail.get("steps") or []
        if not steps:
            return "规则未配置检查步骤"
        return _summarize_steps_part(detail)

    has_blocks = bool(detail.get("has_blocks"))
    has_steps = bool(detail.get("has_steps"))
    if has_blocks and not has_steps:
        matched = int(detail.get("matched_count") or 0)
        if matched == 0 and detail.get("block_ignored"):
            return "未命中配置块（已忽略）"
        return summarize_block_result(detail)
    if has_steps and not has_blocks:
        return _summarize_steps_part(detail) or "规则未配置检查步骤"
    if not has_blocks and not has_steps:
        return "规则未配置检查步骤或配置块分支"

    # 统一规则同时配置了两部分：分别给出配置块与整份配置结果
    matched = int(detail.get("matched_count") or 0)
    if matched == 0 and detail.get("block_ignored"):
        block_text = "未命中配置块（已忽略）"
    else:
        block_text = summarize_block_result(detail)
    step_text = _summarize_steps_part(detail) or "规则未配置检查步骤"
    return f"配置块：{block_text}；整份配置：{step_text}"


def _latest_backup(db: Session, device: Device) -> Backup | None:
    return (
        db.query(Backup)
        .filter(Backup.device_id == device.id)
        .order_by(Backup.created_at.desc(), Backup.id.desc())
        .first()
    )


def load_device_config(db: Session, device: Device, source: str) -> tuple[str, str, str]:
    """读取检查用的设备配置，并在首选来源不可用时自动回退。

    返回 (配置内容, 实际来源, 回退说明)：
    - 最近备份：没有备份时回退到实时抓取；
    - 实时抓取：SSH 读取失败时回退到最近一次备份；
    - 两种方式都不可用时抛出异常，由调用方标记为异常结果。
    """
    if source == "backup":
        backup = _latest_backup(db, device)
        if backup is not None:
            return backup.content or "", "backup", ""
        try:
            # fetch_config 内部已获取设备锁，避免与下发/备份/采集并发访问同一设备
            return fetch_config(db, device), "live", "该设备暂无备份记录，已回退到实时抓取"
        except Exception as exc:
            raise RuntimeError(f"暂无备份记录，实时抓取也失败: {exc}") from exc

    try:
        # fetch_config 内部已获取设备锁，避免与下发/备份/采集并发访问同一设备
        return fetch_config(db, device), "live", ""
    except Exception as live_exc:
        backup = _latest_backup(db, device)
        if backup is not None:
            return (
                backup.content or "",
                "backup",
                f"实时抓取失败，已回退到最近一次备份: {live_exc}",
            )
        raise RuntimeError(f"实时抓取失败: {live_exc}；该设备也没有可用备份") from live_exc


def create_config_check_run(
    db: Session,
    rule: ConfigCheckRule,
    device_ids: list[int],
    source: str,
    username: str = "",
    max_concurrency: int = 20,
) -> ConfigCheckRun:
    """创建执行记录，并为每台设备预生成待检查结果；保存本次检查并发数（1~32）。"""
    devices = (
        db.query(Device).filter(Device.id.in_(device_ids)).order_by(Device.id).all()
        if device_ids
        else []
    )
    run = ConfigCheckRun(
        rule_id=rule.id,
        rule_name=rule.name,
        device_ids=list(device_ids),
        source=source,
        max_concurrency=clamp_task_concurrency(max_concurrency),
        status="pending",
        total=len(devices),
        created_by=username,
    )
    db.add(run)
    db.flush()
    for device in devices:
        db.add(
            ConfigCheckResult(
                run_id=run.id,
                device_id=device.id,
                device_name=device.name,
                status="pending",
            )
        )
    db.commit()
    db.refresh(run)
    return run


def _finish_with_error(db: Session, run: ConfigCheckRun, message: str) -> None:
    """标记整次检查失败：仅更新仍 pending 的结果行，且仅运行记录仍为 running 时更新。"""
    finished_at = utcnow()
    db.query(ConfigCheckResult).filter(
        ConfigCheckResult.run_id == run.id,
        ConfigCheckResult.status == "pending",
    ).update(
        {
            ConfigCheckResult.status: "error",
            ConfigCheckResult.message: message,
            ConfigCheckResult.finished_at: finished_at,
        },
        synchronize_session=False,
    )
    db.query(ConfigCheckRun).filter(
        ConfigCheckRun.id == run.id, ConfigCheckRun.status == "running"
    ).update(
        {
            ConfigCheckRun.status: "failed",
            ConfigCheckRun.failed: ConfigCheckRun.total,
            ConfigCheckRun.passed: 0,
            ConfigCheckRun.message: message,
            ConfigCheckRun.finished_at: finished_at,
        },
        synchronize_session=False,
    )
    db.commit()


def _check_device_result(
    run_id: int,
    source: str,
    steps: list[dict[str, Any]],
    branches: list[dict[str, Any]],
    block_config: dict[str, Any],
    result_id: int,
    device_id: int | None,
    device_name: str,
) -> tuple[str, str]:
    """并发检查单台设备：占用全局并发槽位并使用独立会话，完成后立即提交结果行。

    返回 (status, message)，由主线程汇总进度并回写运行记录，避免多线程同时更新运行计数。
    """
    with global_concurrency_slot():
        db = SessionLocal()
        # 单台结果读取配置期间保持心跳，避免运行记录心跳正常但结果行长期 pending
        result_heartbeat = TaskHeartbeat(
            ConfigCheckResult, result_id, statuses=("pending",)
        )
        result_heartbeat.start()
        try:
            device = db.get(Device, device_id) if device_id else None
            started = utcnow()
            detail: dict[str, Any] | None = None
            status = "error"
            message = ""
            if device is None:
                status = "error"
                message = "设备已被删除"
            else:
                try:
                    config, actual_source, fallback = load_device_config(
                        db, device, source
                    )
                except (DriverError, RuntimeError) as exc:
                    status = "error"
                    message = f"读取配置失败: {exc}"
                except Exception as exc:  # 单台设备异常不影响其它设备
                    logger.exception("配置检查读取配置失败: device=%s", device_name)
                    status = "error"
                    message = f"读取配置失败: {exc}"
                else:
                    detail = evaluate_unified(config, steps, branches, block_config)
                    # 记录实际使用的配置来源与回退原因，前端据此提示
                    detail["source"] = actual_source
                    detail["fallback"] = fallback
                    status = "passed" if detail["passed"] else "failed"
                    summary = summarize_result(detail)
                    message = f"[回退] {fallback}；{summary}" if fallback else summary
            finished = utcnow()
            values: dict[str, Any] = {
                "status": status,
                "message": message,
                "started_at": started,
                "finished_at": finished,
            }
            if detail is not None:
                values["detail"] = detail
            db.query(ConfigCheckResult).filter(
                ConfigCheckResult.id == result_id,
                ConfigCheckResult.run_id == run_id,
            ).update(values, synchronize_session=False)
            db.commit()
            return status, message
        except Exception as exc:
            logger.exception(
                "配置检查单台设备执行失败: run=%s device=%s", run_id, device_name
            )
            try:
                db.rollback()
                db.query(ConfigCheckResult).filter(
                    ConfigCheckResult.id == result_id,
                    ConfigCheckResult.run_id == run_id,
                ).update(
                    {
                        "status": "error",
                        "message": f"执行失败: {exc}",
                        "finished_at": utcnow(),
                    },
                    synchronize_session=False,
                )
                db.commit()
            except Exception:
                db.rollback()
            return "error", f"执行失败: {exc}"
        finally:
            result_heartbeat.stop()
            db.close()


def execute_run(run_id: int) -> None:
    """后台按配置并发数执行一次配置检查；每台设备检查完立即提交，前端可轮询进度。"""
    db = SessionLocal()
    run: ConfigCheckRun | None = None
    heartbeat: TaskHeartbeat | None = None
    try:
        run = db.get(ConfigCheckRun, run_id)
        if run is None:
            return
        # 原子抢占 queued/pending -> running，重复派发或 Celery 重投时仅一方执行
        claimed = (
            db.query(ConfigCheckRun)
            .filter(
                ConfigCheckRun.id == run_id,
                ConfigCheckRun.status.in_(("pending", "queued")),
            )
            .update(
                {
                    ConfigCheckRun.status: "running",
                    ConfigCheckRun.started_at: utcnow(),
                },
                synchronize_session=False,
            )
        )
        if claimed != 1:
            db.rollback()
            return
        db.commit()
        db.refresh(run)
        heartbeat = TaskHeartbeat(ConfigCheckRun, run_id)
        heartbeat.start()

        rule = db.get(ConfigCheckRule, run.rule_id) if run.rule_id else None
        if rule is None:
            _finish_with_error(db, run, "检查规则已被删除")
            return
        block_config = rule_block_config(rule)
        steps = rule_steps(rule)
        branches = rule_branches(rule)
        has_block_start = bool(block_config["start_content"].strip())
        if has_block_start and not branches:
            _finish_with_error(db, run, "配置块检查规则未配置分支判断")
            return
        if branches and not has_block_start:
            _finish_with_error(db, run, "配置块检查规则未配置起始条件")
            return
        if not steps and not branches:
            _finish_with_error(db, run, "检查规则未配置检查步骤或配置块分支")
            return

        # 运行记录字段先读入局部变量，避免并发等待期间会话状态过期
        source = run.source or "live"
        concurrency = clamp_task_concurrency(getattr(run, "max_concurrency", None))
        result_rows = (
            db.query(
                ConfigCheckResult.id,
                ConfigCheckResult.device_id,
                ConfigCheckResult.device_name,
            )
            .filter(ConfigCheckResult.run_id == run_id)
            .order_by(ConfigCheckResult.id)
            .all()
        )
        passed = 0
        failed = 0

        def record_progress(
            result_id: int,
            device_id: int | None,
            device_name: str,
            status: str,
        ) -> None:
            """主线程汇总单台结果并更新运行记录进度，避免多线程同时改写计数。"""
            nonlocal passed, failed
            if status == "passed":
                passed += 1
            else:
                failed += 1
            # 条件更新仅在运行记录仍为 running 时推进，避免覆盖已失败/已完成记录
            db.query(ConfigCheckRun).filter(
                ConfigCheckRun.id == run_id, ConfigCheckRun.status == "running"
            ).update(
                {"passed": passed, "failed": failed},
                synchronize_session=False,
            )
            db.commit()

        workers = min(concurrency, len(result_rows)) if result_rows else 0
        if workers <= 1:
            # 单台设备直接串行执行，减少线程池开销
            for result_id, device_id, device_name in result_rows:
                status, _ = _check_device_result(
                    run_id,
                    source,
                    steps,
                    branches,
                    block_config,
                    result_id,
                    device_id,
                    device_name,
                )
                record_progress(result_id, device_id, device_name, status)
        elif workers > 1:
            # 多台设备按并发数开线程池并行检查，实际同时在执行的数量仍受进程内全局 64 槽位限制
            with ThreadPoolExecutor(
                max_workers=workers, thread_name_prefix=f"config-check-{run_id}"
            ) as pool:
                futures = {
                    pool.submit(
                        _check_device_result,
                        run_id,
                        source,
                        steps,
                        branches,
                        block_config,
                        result_id,
                        device_id,
                        device_name,
                    ): (result_id, device_id, device_name)
                    for result_id, device_id, device_name in result_rows
                }
                for future in as_completed(futures):
                    result_id, device_id, device_name = futures[future]
                    try:
                        status, _ = future.result()
                    except Exception as exc:
                        logger.exception(
                            "配置检查任务异常: run=%s result=%s", run_id, result_id
                        )
                        status = "error"
                    record_progress(result_id, device_id, device_name, status)

        final_status = "success" if failed == 0 else "failed"
        db.query(ConfigCheckRun).filter(
            ConfigCheckRun.id == run_id, ConfigCheckRun.status == "running"
        ).update(
            {
                ConfigCheckRun.status: final_status,
                ConfigCheckRun.message: f"通过 {passed} 台，未通过 {failed} 台",
                ConfigCheckRun.finished_at: utcnow(),
            },
            synchronize_session=False,
        )
        db.commit()
    except Exception as exc:  # 兜底：避免后台线程静默失败
        logger.exception("配置检查执行失败: run=%s", run_id)
        try:
            db.rollback()
            finished_at = utcnow()
            # 兜底失败时把仍 pending 的结果行一并标记异常，避免残留 pending
            db.query(ConfigCheckResult).filter(
                ConfigCheckResult.run_id == run_id,
                ConfigCheckResult.status == "pending",
            ).update(
                {
                    ConfigCheckResult.status: "error",
                    ConfigCheckResult.message: f"执行失败: {exc}",
                    ConfigCheckResult.finished_at: finished_at,
                },
                synchronize_session=False,
            )
            db.query(ConfigCheckRun).filter(
                ConfigCheckRun.id == run_id, ConfigCheckRun.status == "running"
            ).update(
                {
                    ConfigCheckRun.status: "failed",
                    ConfigCheckRun.message: f"执行失败: {exc}",
                    ConfigCheckRun.finished_at: finished_at,
                },
                synchronize_session=False,
            )
            db.commit()
        except Exception:  # pragma: no cover - 数据库不可用时无需再抛错
            db.rollback()
    finally:
        if heartbeat is not None:
            heartbeat.stop()
        db.close()
