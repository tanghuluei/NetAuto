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
from concurrent.futures import ThreadPoolExecutor, as_completed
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
from app.services.concurrency import clamp_task_concurrency, global_concurrency_slot
from app.services.device_service import fetch_config
from app.services.task_heartbeat import TaskHeartbeat

logger = logging.getLogger(__name__)
from app.services.config_check_engine import (
    RELATION_LABELS,
    MODE_LABELS,
    CONDITION_MODE_LABELS,
    CHECK_TYPE_LABELS,
    default_expression,
    _tokenize_expression,
    _ExpressionParser,
    parse_expression,
    _eval_expression,
    _normalize_check_group,
    normalize_steps,
    _shift_expression,
    combine_branch_checks,
    branch_checks_from_steps,
    normalize_branches,
    legacy_block_branch,
    normalize_block_check,
    rule_steps,
    rule_block_config,
    rule_branches,
    _match_item,
    evaluate_check_group,
    evaluate_steps,
    _match_line,
    _block_name,
    _is_empty_block_body,
    extract_blocks,
    _match_condition,
    evaluate_branch,
    _evaluate_extracted_blocks,
    _residual_config,
    evaluate_unified,
    _items_missing_items,
    _steps_missing_items,
    _block_missing_items,
    _missing_preview,
    summarize_block_result,
    _summarize_steps_part,
    summarize_result,
)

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
    """创建执行记录，并为每台设备预生成待检查结果（保存设备名称与 IP 快照）；保存本次检查并发数（1~32）。"""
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
                # 保存设备 IP 快照，列表详情不依赖设备表实时查询
                device_ip=device.host,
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
