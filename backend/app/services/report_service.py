"""报表中心服务：配置、合规、审计、巡检报表生成与 Excel 导出。"""

from __future__ import annotations

import io
import json
import logging
from collections import Counter, deque
from datetime import datetime, timedelta, timezone
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from sqlalchemy import case, func
from sqlalchemy.orm import Session, selectinload

from app.core.db import SessionLocal
from app.core.timeutil import format_local
from app.models import (
    Backup,
    Collector,
    CollectorRun,
    ConfigCheckResult,
    ConfigCheckRule,
    ConfigCheckRun,
    ConfigTemplate,
    Device,
    RadiusAuditLog,
    ReportRecord,
    ScheduledTask,
    ScheduledTaskRun,
    TemplateVersion,
)
from app.models.base import utcnow

logger = logging.getLogger(__name__)

REPORT_TYPE_LABELS = {
    "config": "配置报表",
    "compliance": "合规报表",
    "audit": "审计报表",
    "inspection": "巡检报告",
}


def serialize_report(record: ReportRecord, *, include_content: bool = False) -> dict[str, Any]:
    data = {
        "id": record.id,
        "name": record.name or "",
        "report_type": record.report_type,
        "report_type_label": REPORT_TYPE_LABELS.get(record.report_type, record.report_type),
        "status": record.status,
        "params": record.params or {},
        "summary": record.summary or {},
        "error": record.error or "",
        "created_by": record.created_by or "",
        "started_at": record.started_at,
        "finished_at": record.finished_at,
        "heartbeat_at": record.heartbeat_at,
        "created_at": record.created_at,
    }
    if include_content:
        data["content"] = record.content or {}
    return data


def _format_time(value: Any) -> str:
    """按系统配置时区格式化报表 / 导出时间，统一附带时区偏移（%z）。

    兼容 ORM 返回的 datetime、历史聚合查询返回的字符串时间与空值；
    无时区输入（如旧 SQLite 数据）统一按 UTC 解释，避免导出文本缺时区或时区错位。
    """
    if value is None:
        return ""
    parsed: datetime | None = None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            parsed = None
    if parsed is not None:
        return format_local(parsed, "%Y-%m-%d %H:%M:%S %z")
    return str(value)


def _section(title: str, headers: list[str], rows: list[list[Any]]) -> dict[str, Any]:
    return {"title": title, "headers": headers, "rows": rows}


def _parse_days(params: dict[str, Any]) -> int:
    try:
        days = int(params.get("days") or 30)
    except (TypeError, ValueError):
        days = 30
    return max(1, min(days, 3650))


def _cutoff(days: int) -> datetime:
    return datetime.now(timezone.utc) - timedelta(days=days)


def _config_check_rule_scope(rule: ConfigCheckRule) -> str:
    """按统一规则实际配置的检查内容生成展示名称。"""
    has_steps = any(
        getattr(step, "branch_id", None) is None for step in rule.steps or []
    )
    has_branches = bool(rule.branches)
    if has_steps and has_branches:
        return "整份配置 + 配置块"
    if has_branches:
        return "配置块"
    return "整份配置"


def _generate_config_report(db: Session, params: dict[str, Any]) -> dict[str, Any]:
    devices = db.query(Device).order_by(Device.name.asc()).all()
    # 只做 SQL 聚合统计，避免把 Backups.content 等大字段全量载入内存
    backup_stats = {
        device_id: (int(count or 0), int(changed or 0))
        for device_id, count, changed in (
            db.query(
                Backup.device_id,
                func.count(Backup.id),
                func.sum(case((Backup.is_changed.is_(True), 1), else_=0)),
            )
            .filter(Backup.device_id.isnot(None))
            .group_by(Backup.device_id)
            .all()
        )
    }
    total_backups = int(db.query(func.count(Backup.id)).scalar() or 0)
    changed_backups = int(
        db.query(func.count(Backup.id)).filter(Backup.is_changed.is_(True)).scalar() or 0
    )
    # 用窗口函数取每台设备最新一条备份的时间与变更标记，不再加载全部备份记录
    ranked_backups = (
        db.query(
            Backup.device_id.label("device_id"),
            Backup.created_at.label("created_at"),
            Backup.is_changed.label("is_changed"),
            func.row_number()
            .over(
                partition_by=Backup.device_id,
                order_by=(Backup.created_at.desc(), Backup.id.desc()),
            )
            .label("row_no"),
        )
        .filter(Backup.device_id.isnot(None))
        .subquery()
    )
    latest_backups = {
        row.device_id: row
        for row in db.query(
            ranked_backups.c.device_id,
            ranked_backups.c.created_at,
            ranked_backups.c.is_changed,
        )
        .filter(ranked_backups.c.row_no == 1)
        .all()
    }
    device_rows = []
    without_backup = 0
    for device in devices:
        latest = latest_backups.get(device.id)
        count, _ = backup_stats.get(device.id, (0, 0))
        if count == 0:
            without_backup += 1
        device_rows.append(
            [
                device.name,
                device.host,
                device.vendor,
                device.region or "",
                device.device_type or "",
                device.protocol,
                _format_time(latest.created_at) if latest else "",
                count,
                "是" if latest and latest.is_changed else "否",
            ]
        )
    templates = db.query(ConfigTemplate).order_by(ConfigTemplate.name.asc()).all()
    # 模板版本数与最新版本时间同样在 SQL 层聚合，不加载版本正文与版本集合
    version_counts = dict(
        db.query(TemplateVersion.template_id, func.count(TemplateVersion.id))
        .group_by(TemplateVersion.template_id)
        .all()
    )
    ranked_versions = (
        db.query(
            TemplateVersion.template_id.label("template_id"),
            TemplateVersion.created_at.label("created_at"),
            func.row_number()
            .over(
                partition_by=TemplateVersion.template_id,
                order_by=(TemplateVersion.version.desc(), TemplateVersion.id.desc()),
            )
            .label("row_no"),
        ).subquery()
    )
    latest_template_versions = {
        row.template_id: row.created_at
        for row in db.query(
            ranked_versions.c.template_id, ranked_versions.c.created_at
        )
        .filter(ranked_versions.c.row_no == 1)
        .all()
    }
    template_rows = []
    for template in templates:
        version_count = int(version_counts.get(template.id, 0) or 0)
        latest_created_at = latest_template_versions.get(template.id)
        template_rows.append(
            [
                template.name,
                version_count,
                _format_time(latest_created_at) if latest_created_at else "",
            ]
        )
    rules = (
        db.query(ConfigCheckRule)
        .options(
            selectinload(ConfigCheckRule.steps),
            selectinload(ConfigCheckRule.branches),
        )
        .order_by(ConfigCheckRule.name.asc())
        .all()
    )
    rule_rows = [
        [
            rule.name,
            _config_check_rule_scope(rule),
            rule.created_by or "",
            _format_time(rule.created_at),
        ]
        for rule in rules
    ]
    summary = {
        "设备总数": len(devices),
        "备份总数": total_backups,
        "无备份设备数": without_backup,
        "配置发生变更的备份数": changed_backups,
        "配置模板数": len(templates),
        "配置检查规则数": len(rules),
        "厂商分布": "，".join(
            f"{vendor} {count} 台" for vendor, count in Counter(d.vendor for d in devices).most_common()
        ),
        "生成时间": _format_time(utcnow()),
    }
    return {
        "summary": summary,
        "content": {
            "sections": [
                _section(
                    "设备配置概览",
                    ["设备名称", "IP地址", "厂商", "区域", "设备类型", "协议", "最新备份时间", "备份份数", "最近配置是否变更"],
                    device_rows,
                ),
                _section("配置模板清单", ["模板名称", "版本数", "最新版本时间"], template_rows),
                _section("配置检查规则清单", ["规则名称", "检查内容", "创建人", "创建时间"], rule_rows),
            ]
        },
    }


def _generate_compliance_report(db: Session, params: dict[str, Any]) -> dict[str, Any]:
    days = _parse_days(params)
    cutoff = _cutoff(days)
    rules = db.query(ConfigCheckRule).order_by(ConfigCheckRule.name.asc()).all()
    runs = (
        db.query(ConfigCheckRun)
        .filter(ConfigCheckRun.created_at >= cutoff)
        .order_by(ConfigCheckRun.created_at.desc())
        .all()
    )
    run_rows = []
    detail_rows = []
    total_devices = 0
    total_passed = 0
    total_failed = 0
    for run in runs:
        total_devices += int(run.total or 0)
        total_passed += int(run.passed or 0)
        total_failed += int(run.failed or 0)
        rate = f"{(run.passed / run.total * 100):.1f}%" if run.total else "-"
        run_rows.append(
            [
                run.rule_name or "",
                _format_time(run.created_at),
                "实时抓取" if run.source == "live" else "最近备份",
                run.status,
                int(run.total or 0),
                int(run.passed or 0),
                int(run.failed or 0),
                rate,
            ]
        )
        for result in run.results:
            detail_rows.append(
                [
                    run.rule_name or "",
                    result.device_name or "",
                    result.status,
                    result.message or "",
                    _format_time(result.finished_at or result.updated_at),
                ]
            )
            if len(detail_rows) >= 2000:
                break
        if len(detail_rows) >= 2000:
            break
    total_checked = total_passed + total_failed
    summary = {
        "统计周期（天）": days,
        "检查规则数": len(rules),
        "检查执行次数": len(runs),
        "检查设备项次": total_devices,
        "通过项次": total_passed,
        "失败项次": total_failed,
        "合规率": f"{(total_passed / total_checked * 100):.1f}%" if total_checked else "-",
        "生成时间": _format_time(utcnow()),
    }
    return {
        "summary": summary,
        "content": {
            "sections": [
                _section(
                    "配置合规执行汇总",
                    ["检查规则", "检查时间", "配置来源", "状态", "设备总数", "通过", "失败", "通过率"],
                    run_rows,
                ),
                _section(
                    "设备合规检查明细",
                    ["检查规则", "设备名称", "状态", "结果消息", "完成时间"],
                    detail_rows,
                ),
            ]
        },
    }


def _parse_log_time(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        text = str(value).replace("Z", "+00:00")
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed
    except ValueError:
        return None


def _generate_audit_report(db: Session, params: dict[str, Any]) -> dict[str, Any]:
    days = _parse_days(params)
    cutoff = _cutoff(days)
    # 平台日志逐行流式读取并按时间过滤，仅保留最近 1000 条用于明细，避免全量载入内存
    logs_count = 0
    action_counter: Counter[str] = Counter()
    usernames: set[str] = set()
    recent_logs: deque[dict[str, Any]] = deque(maxlen=1000)
    try:
        from app.api.system_logs import iter_system_log_records

        for item in iter_system_log_records():
            parsed = _parse_log_time(item.get("timestamp"))
            if parsed is not None and parsed < cutoff:
                continue
            logs_count += 1
            action_counter[str(item.get("action") or "")] += 1
            username = item.get("username")
            if username:
                usernames.add(str(username))
            recent_logs.append(item)
    except Exception:
        logger.exception("读取平台系统日志失败")
    logs = list(reversed(recent_logs))
    login_failures = 0
    radius_total = 0
    radius_logs = []
    try:
        radius_query = db.query(RadiusAuditLog).filter(
            RadiusAuditLog.created_at >= cutoff
        )
        # 统计使用 SQL COUNT，不再受明细 limit(1000) 截断影响
        radius_total = int(radius_query.count() or 0)
        login_failures = int(
            radius_query.filter(
                RadiusAuditLog.event_type == "platform",
                RadiusAuditLog.status == "failed",
            ).count()
            or 0
        )
        radius_logs = (
            radius_query.order_by(RadiusAuditLog.created_at.desc()).limit(1000).all()
        )
    except Exception:
        logger.exception("读取 RADIUS 审计日志失败")
    login_events = action_counter.get("login", 0)
    summary_rows = [
        [action or "-", count] for action, count in action_counter.most_common()
    ]
    log_rows = []
    for item in logs[:1000]:
        detail = item.get("detail")
        try:
            detail_text = json.dumps(detail or {}, ensure_ascii=False)
        except Exception:
            detail_text = str(detail or "")
        log_rows.append(
            [
                _format_time(_parse_log_time(item.get("timestamp"))),
                item.get("username") or "",
                item.get("action") or "",
                item.get("target_type") or "",
                item.get("ip") or "",
                detail_text[:1000],
            ]
        )
    aaa_rows = [
        [
            _format_time(log.created_at),
            {"auth": "认证", "accounting": "计费", "platform": "平台登录"}.get(log.event_type, log.event_type),
            log.username or "",
            log.nas_name or "",
            log.status,
            log.reply_message or "",
        ]
        for log in radius_logs
    ]
    summary = {
        "统计周期（天）": days,
        "平台审计日志数": logs_count,
        "涉及用户数": len(usernames),
        "登录操作数": login_events,
        "平台登录失败数": login_failures,
        "RADIUS 审计记录数": radius_total,
        "生成时间": _format_time(utcnow()),
    }
    return {
        "summary": summary,
        "content": {
            "sections": [
                _section("平台操作类型统计", ["操作", "次数"], summary_rows),
                _section(
                    "平台审计日志明细",
                    ["时间", "用户", "操作", "对象类型", "IP", "详情"],
                    log_rows,
                ),
                _section(
                    "RADIUS 认证与计费审计",
                    ["时间", "事件类型", "用户名", "NAS客户端", "状态", "结果消息"],
                    aaa_rows,
                ),
            ]
        },
    }


def _generate_inspection_report(db: Session, params: dict[str, Any]) -> dict[str, Any]:
    days = _parse_days(params)
    cutoff = _cutoff(days)
    tasks = db.query(ScheduledTask).order_by(ScheduledTask.id.asc()).all()
    runs = (
        db.query(ScheduledTaskRun)
        .filter(ScheduledTaskRun.created_at >= cutoff)
        .order_by(ScheduledTaskRun.created_at.desc())
        .all()
    )
    runs_by_task: dict[int, list[ScheduledTaskRun]] = {}
    for run in runs:
        if run.scheduled_task_id is not None:
            runs_by_task.setdefault(run.scheduled_task_id, []).append(run)
    task_rows = []
    for task in tasks:
        task_runs = runs_by_task.get(task.id, [])
        success = sum(1 for item in task_runs if item.status == "success")
        failed = sum(1 for item in task_runs if item.status in ("failed", "partial"))
        task_rows.append(
            [
                task.name,
                task.kind,
                task.cron,
                "启用" if task.enabled else "停用",
                len(task_runs),
                success,
                failed,
            ]
        )
    run_rows = [
        [
            run.scheduled_task_name or "",
            run.kind,
            "手动" if run.trigger == "manual" else "定时",
            run.status,
            int(run.total or 0),
            int(run.succeeded or 0),
            int(run.failed or 0),
            _format_time(run.started_at),
            _format_time(run.finished_at),
            run.message or "",
        ]
        for run in runs[:1000]
    ]
    collector_runs = (
        db.query(CollectorRun)
        .filter(CollectorRun.created_at >= cutoff)
        .order_by(CollectorRun.created_at.desc())
        .limit(1000)
        .all()
    )
    collector_rows = [
        [
            run.collector_name or "",
            run.device_name or "",
            run.status,
            _format_time(run.started_at),
            _format_time(run.finished_at),
            run.error or "",
        ]
        for run in collector_runs
    ]
    config_runs = (
        db.query(ConfigCheckRun)
        .filter(ConfigCheckRun.created_at >= cutoff)
        .order_by(ConfigCheckRun.created_at.desc())
        .limit(1000)
        .all()
    )
    config_rows = [
        [
            run.rule_name or "",
            run.status,
            int(run.total or 0),
            int(run.passed or 0),
            int(run.failed or 0),
            _format_time(run.started_at),
            _format_time(run.finished_at),
        ]
        for run in config_runs
    ]
    backups = (
        db.query(Backup)
        .filter(Backup.created_at >= cutoff)
        .order_by(Backup.created_at.desc())
        .limit(1000)
        .all()
    )
    backup_rows = [
        [
            backup.device_name or "",
            backup.source,
            backup.size,
            "是" if backup.is_changed else "否",
            _format_time(backup.created_at),
        ]
        for backup in backups
    ]
    run_success = sum(1 for run in runs if run.status == "success")
    run_failed = sum(1 for run in runs if run.status in ("failed", "partial"))
    collector_success = sum(1 for run in collector_runs if run.status == "success")
    summary = {
        "统计周期（天）": days,
        "定时任务数": len(tasks),
        "定时任务运行次数": len(runs),
        "定时任务成功次数": run_success,
        "定时任务失败/部分失败次数": run_failed,
        "信息采集运行次数": len(collector_runs),
        "信息采集成功次数": collector_success,
        "配置检查运行次数": len(config_runs),
        "备份次数": len(backups),
        "配置模板数": db.query(ConfigTemplate).count(),
        "采集模板数": db.query(Collector).count(),
        "生成时间": _format_time(utcnow()),
    }
    return {
        "summary": summary,
        "content": {
            "sections": [
                _section(
                    "定时任务执行概况",
                    ["任务名称", "任务类型", "Cron", "状态", "运行次数", "成功", "失败/部分失败"],
                    task_rows,
                ),
                _section(
                    "定时任务运行明细",
                    ["任务名称", "类型", "触发方式", "状态", "总数", "成功", "失败", "开始时间", "结束时间", "消息"],
                    run_rows,
                ),
                _section(
                    "信息采集运行明细",
                    ["采集模板", "设备名称", "状态", "开始时间", "完成时间", "错误"],
                    collector_rows,
                ),
                _section(
                    "配置检查运行明细",
                    ["检查规则", "状态", "设备总数", "通过", "失败", "开始时间", "结束时间"],
                    config_rows,
                ),
                _section("最近配置备份", ["设备名称", "来源", "大小（字节）", "配置是否变更", "备份时间"], backup_rows),
            ]
        },
    }


GENERATORS = {
    "config": _generate_config_report,
    "compliance": _generate_compliance_report,
    "audit": _generate_audit_report,
    "inspection": _generate_inspection_report,
}


def generate_report_content(db: Session, report_type: str, params: dict[str, Any]) -> dict[str, Any]:
    generator = GENERATORS.get(report_type)
    if generator is None:
        raise ValueError(f"不支持的报表类型：{report_type}")
    return generator(db, params or {})


def execute_report(report_id: int) -> None:
    """后台生成报表并回写状态、汇总与明细内容。

    原子抢占 pending/queued -> running，重复派发时仅一方执行；
    结果更新使用条件过滤，避免覆盖其他执行者已写入的终态。
    """
    from app.services.task_heartbeat import TaskHeartbeat

    db = SessionLocal()
    heartbeat: TaskHeartbeat | None = None
    try:
        record = db.get(ReportRecord, report_id)
        if record is None:
            return
        claimed = (
            db.query(ReportRecord)
            .filter(
                ReportRecord.id == report_id,
                ReportRecord.status.in_(("pending", "queued")),
            )
            .update(
                {
                    ReportRecord.status: "running",
                    ReportRecord.started_at: utcnow(),
                    ReportRecord.error: "",
                },
                synchronize_session=False,
            )
            == 1
        )
        db.commit()
        if not claimed:
            return
        db.refresh(record)
        heartbeat = TaskHeartbeat(ReportRecord, report_id)
        heartbeat.start()
        values: dict = {}
        try:
            result = generate_report_content(db, record.report_type, record.params or {})
            values = {
                "summary": result.get("summary") or {},
                "content": result.get("content") or {},
                "status": "success",
                "error": "",
                "finished_at": utcnow(),
            }
        except Exception as exc:
            logger.exception("生成报表失败: %s (%s)", report_id, record.report_type)
            db.rollback()
            values = {
                "status": "failed",
                "error": str(exc),
                "summary": {},
                "content": {},
                "finished_at": utcnow(),
            }
        db.query(ReportRecord).filter(
            ReportRecord.id == report_id, ReportRecord.status == "running"
        ).update(values, synchronize_session=False)
        db.commit()
    finally:
        if heartbeat is not None:
            heartbeat.stop()
        db.close()


def _safe_sheet_name(name: str, used: set[str]) -> str:
    cleaned = "".join("_" if ch in "[]:*?/\\" else ch for ch in str(name or "Sheet"))
    cleaned = cleaned[:31] or "Sheet"
    candidate = cleaned
    index = 2
    while candidate in used:
        suffix = f"_{index}"
        candidate = cleaned[: 31 - len(suffix)] + suffix
        index += 1
    used.add(candidate)
    return candidate


def _excel_value(value: Any) -> Any:
    if value is None:
        return ""
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, (int, float, str, bool)):
        return value
    return str(value)


def build_report_excel(record: ReportRecord) -> bytes:
    workbook = Workbook()
    summary_sheet = workbook.active
    summary_sheet.title = "报表概要"
    bold_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill("solid", fgColor="409EFF")
    summary_sheet.append(["项目", "内容"])
    summary_sheet["A1"].font = bold_font
    summary_sheet["A1"].fill = header_fill
    summary_sheet["B1"].font = bold_font
    summary_sheet["B1"].fill = header_fill
    overview = [
        ["报表名称", record.name or ""],
        ["报表类型", REPORT_TYPE_LABELS.get(record.report_type, record.report_type)],
        ["状态", record.status],
        ["创建人", record.created_by or ""],
        ["创建时间", _format_time(record.created_at)],
        ["完成时间", _format_time(record.finished_at)],
    ]
    for row in overview:
        summary_sheet.append(row)
    summary_sheet.append([])
    summary_sheet.append(["汇总项", "数值"])
    summary_sheet.cell(row=summary_sheet.max_row, column=1).font = bold_font
    summary_sheet.cell(row=summary_sheet.max_row, column=1).fill = header_fill
    summary_sheet.cell(row=summary_sheet.max_row, column=2).font = bold_font
    summary_sheet.cell(row=summary_sheet.max_row, column=2).fill = header_fill
    for key, value in (record.summary or {}).items():
        summary_sheet.append([str(key), _excel_value(value)])
    summary_sheet.column_dimensions["A"].width = 32
    summary_sheet.column_dimensions["B"].width = 70
    used = {"报表概要"}
    content = record.content if isinstance(record.content, dict) else {}
    for section in content.get("sections") or []:
        title = str(section.get("title") or "明细")
        sheet = workbook.create_sheet(_safe_sheet_name(title, used))
        headers = [str(item) for item in (section.get("headers") or [])]
        if headers:
            sheet.append(headers)
            for cell in sheet[1]:
                cell.font = bold_font
                cell.fill = header_fill
                cell.alignment = Alignment(vertical="center")
        for row in section.get("rows") or []:
            values = list(row) if isinstance(row, (list, tuple)) else [row]
            sheet.append([_excel_value(value) for value in values])
        for index, header in enumerate(headers, start=1):
            max_len = len(header)
            for row_index in range(2, min(sheet.max_row, 301) + 1):
                cell_value = sheet.cell(row=row_index, column=index).value
                if cell_value is not None:
                    max_len = max(max_len, len(str(cell_value)))
            column_letter = sheet.cell(row=1, column=index).column_letter
            sheet.column_dimensions[column_letter].width = min(max(max_len + 2, 10), 48)
        sheet.freeze_panes = "A2"
    output = io.BytesIO()
    workbook.save(output)
    return output.getvalue()
