"""配置检查：按规则步骤检查设备配置中是否存在指定配置片段。

规则结构：规则 -> 步骤（按 step_no 串联）-> 检查项。
- 步骤内检查项按 relation 组合：and（且，全部存在）/ or（或，任一存在）；
- 步骤间为「前一步通过才检查下一步」，某一步不通过即停止；
- 每个检查项按 contains（配置文本包含）/ regex（正则匹配）判断。
"""

from __future__ import annotations

import logging
import re
from typing import Any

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
from app.services.device_service import fetch_config

logger = logging.getLogger(__name__)

RELATION_LABELS = {"and": "且", "or": "或"}
MODE_LABELS = {"contains": "包含", "regex": "正则"}


def normalize_steps(steps: list[Any]) -> list[dict[str, Any]]:
    """校验并标准化规则步骤：至少一个步骤，每个步骤至少一条检查项，正则必须可编译。"""
    if not steps:
        raise ValueError("请至少配置一个检查步骤")
    normalized: list[dict[str, Any]] = []
    for step_index, step in enumerate(steps, start=1):
        relation = step.relation or "and"
        if relation not in RELATION_LABELS:
            raise ValueError(f"第 {step_index} 步的关系只能是「且」或「或」")
        if not step.items:
            raise ValueError(f"第 {step_index} 步至少需要一条检查项")
        items: list[dict[str, Any]] = []
        for item in step.items:
            # 只去掉首尾换行，行内前导空格在多空格缩进的配置里有意义
            content = (item.content or "").strip("\r\n")
            if not content.strip():
                raise ValueError(f"第 {step_index} 步存在空的检查内容")
            mode = item.mode or "contains"
            if mode not in MODE_LABELS:
                raise ValueError(f"第 {step_index} 步的匹配方式不支持: {mode}")
            if mode == "regex":
                try:
                    re.compile(content, re.MULTILINE)
                except re.error as exc:
                    raise ValueError(f"第 {step_index} 步的正则表达式无效: {exc}") from exc
            items.append({"content": content, "mode": mode})
        normalized.append(
            {
                "relation": relation,
                "remark": (step.remark or "").strip(),
                "items": items,
            }
        )
    return normalized


def rule_steps(rule: ConfigCheckRule) -> list[dict[str, Any]]:
    """把 ORM 规则转换成执行用的纯数据结构。"""
    return [
        {
            "step_no": step.step_no,
            "relation": step.relation or "and",
            "remark": step.remark or "",
            "items": [
                {"content": item.content or "", "mode": item.mode or "contains"}
                for item in step.items or []
            ],
        }
        for step in rule.steps or []
    ]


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


def evaluate_config(config: str, steps: list[dict[str, Any]]) -> dict[str, Any]:
    """按步骤顺序串联检查，返回每步命中明细与最终结果。"""
    step_results: list[dict[str, Any]] = []
    failed_step: int | None = None
    for step in steps:
        items = [_match_item(config or "", item) for item in step["items"]]
        relation = step["relation"]
        if relation == "or":
            passed = any(item["matched"] for item in items)
        else:
            passed = all(item["matched"] for item in items)
        step_results.append(
            {
                "step_no": step["step_no"],
                "relation": relation,
                "remark": step.get("remark", ""),
                "passed": passed,
                "items": items,
            }
        )
        if not passed:
            failed_step = step["step_no"]
            break
    return {
        "passed": bool(step_results) and failed_step is None,
        "failed_step": failed_step,
        "steps": step_results,
    }


def summarize_result(detail: dict[str, Any]) -> str:
    """把检查明细压缩成一句结果说明，便于列表展示。"""
    steps = detail.get("steps") or []
    if not steps:
        return "规则未配置检查步骤"
    if detail.get("passed"):
        return f"全部 {len(steps)} 个步骤通过"
    failed = next((step for step in steps if not step.get("passed")), None)
    if failed is None:
        return "检查未通过"
    label = RELATION_LABELS.get(failed.get("relation", "and"), "且")
    missing = [item["content"] for item in failed.get("items", []) if not item.get("matched")]
    text = f"第 {failed.get('step_no')} 步未通过（{label}）"
    if missing:
        preview = ", ".join(" ".join(content.split())[:40] for content in missing[:3])
        text += f": 缺失 {len(missing)} 条，如 {preview}"
    return text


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
            return fetch_config(db, device), "live", "该设备暂无备份记录，已回退到实时抓取"
        except Exception as exc:
            raise RuntimeError(f"暂无备份记录，实时抓取也失败: {exc}") from exc

    try:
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
) -> ConfigCheckRun:
    """创建执行记录，并为每台设备预生成待检查结果。"""
    devices = (
        db.query(Device).filter(Device.id.in_(device_ids)).order_by(Device.id).all()
        if device_ids
        else []
    )
    run = ConfigCheckRun(
        rule_id=rule.id,
        rule_name=rule.name,
        source=source,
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
    for result in run.results or []:
        result.status = "error"
        result.message = message
        result.finished_at = utcnow()
    run.status = "failed"
    run.failed = run.total
    run.passed = 0
    run.message = message
    run.finished_at = utcnow()
    db.commit()


def execute_run(run_id: int) -> None:
    """后台执行一次配置检查；每台设备检查完立即提交，前端可轮询进度。"""
    db = SessionLocal()
    run: ConfigCheckRun | None = None
    try:
        run = db.get(ConfigCheckRun, run_id)
        if run is None or run.status != "pending":
            return
        run.status = "running"
        run.started_at = utcnow()
        db.commit()

        rule = db.get(ConfigCheckRule, run.rule_id) if run.rule_id else None
        if rule is None:
            _finish_with_error(db, run, "检查规则已被删除")
            return
        steps = rule_steps(rule)
        if not steps:
            _finish_with_error(db, run, "检查规则未配置检查步骤")
            return

        passed = 0
        failed = 0
        for result in run.results or []:
            result.started_at = utcnow()
            device = db.get(Device, result.device_id) if result.device_id else None
            if device is None:
                result.status = "error"
                result.message = "设备已被删除"
            else:
                try:
                    config, actual_source, fallback = load_device_config(db, device, run.source)
                except (DriverError, RuntimeError) as exc:
                    result.status = "error"
                    result.message = f"读取配置失败: {exc}"
                except Exception as exc:  # 单台设备异常不影响其它设备
                    logger.exception("配置检查读取配置失败: device=%s", result.device_name)
                    result.status = "error"
                    result.message = f"读取配置失败: {exc}"
                else:
                    detail = evaluate_config(config, steps)
                    # 记录实际使用的配置来源与回退原因，前端据此提示
                    detail["source"] = actual_source
                    detail["fallback"] = fallback
                    result.status = "passed" if detail["passed"] else "failed"
                    result.detail = detail
                    summary = summarize_result(detail)
                    result.message = f"[回退] {fallback}；{summary}" if fallback else summary
            result.finished_at = utcnow()
            if result.status == "passed":
                passed += 1
            else:
                failed += 1
            run.passed = passed
            run.failed = failed
            db.commit()

        run.status = "success" if failed == 0 else "failed"
        run.message = f"通过 {passed} 台，未通过 {failed} 台"
        run.finished_at = utcnow()
        db.commit()
    except Exception as exc:  # 兜底：避免后台线程静默失败
        logger.exception("配置检查执行失败: run=%s", run_id)
        try:
            if run is not None:
                run.status = "failed"
                run.message = f"执行失败: {exc}"
                run.finished_at = utcnow()
                db.commit()
        except Exception:  # pragma: no cover - 数据库不可用时无需再抛错
            db.rollback()
    finally:
        db.close()
