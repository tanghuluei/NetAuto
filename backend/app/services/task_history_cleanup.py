"""历史任务记录清理：按保留天数删除已结束的后台任务历史记录及关联日志 / 中转文件。

由「定时任务」中的「历史任务记录清理」（kind=history_cleanup）触发，用户可自行配置
cron 表达式与保留天数（retention_days）。清理遵循以下规则：
- 只清理终态记录（成功 / 部分成功 / 失败 / 取消等），pending / queued / running 永不删除；
- 子表随父记录一起删除（批量下发目标、采集运行记录、配置检查结果、传输目标），
  避免残留孤儿数据；
- 同步删除批量下发/业务工单下发任务日志、采集日志文件与文件传输作业中转目录；
- RADIUS 审计日志属于安全审计数据，不在历史任务记录清理范围内。
"""

from __future__ import annotations

import logging
import shutil
from datetime import datetime, timedelta, timezone

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.log_setup import prune_empty_task_dirs, resolve_log_path
from app.models import (
    BatchDeployTarget,
    BatchDeployTask,
    CollectionTask,
    CollectorRun,
    ConfigCheckResult,
    ConfigCheckRun,
    LdapSyncRun,
    NetworkDeployTarget,
    NetworkDeployTask,
    NotificationLog,
    ReportRecord,
    ScheduledTaskRun,
    TransferJob,
    TransferTarget,
)
from app.models.base import utcnow
from app.services.transfer_service import (
    TRANSFER_FINISHED_STATUSES,
    transfer_root,
)

logger = logging.getLogger(__name__)

# 历史任务记录清理默认保留天数（定时任务未显式指定时使用）与允许的最大保留天数
DEFAULT_HISTORY_RETENTION_DAYS = 90
MAX_HISTORY_RETENTION_DAYS = 3650
# 单批删除条数：分批提交，避免一次性删除大量历史记录长时间占用数据库写锁
HISTORY_CLEANUP_BATCH_SIZE = 500

# 各任务历史表的终态白名单：只删除这些状态的记录，运行中 / 排队中状态永不删除
SCHEDULED_RUN_FINISHED_STATUSES = ("success", "partial", "failed")
BATCH_DEPLOY_TASK_FINISHED_STATUSES = ("success", "partial", "failed", "cancelled")
BATCH_DEPLOY_TARGET_FINISHED_STATUSES = ("success", "failed", "skipped")
NETWORK_DEPLOY_TASK_FINISHED_STATUSES = ("success", "partial", "failed", "cancelled")
NETWORK_DEPLOY_TARGET_FINISHED_STATUSES = ("success", "failed", "skipped")
COLLECTION_TASK_FINISHED_STATUSES = ("success", "partial", "failed", "cancelled")
COLLECTOR_RUN_FINISHED_STATUSES = ("success", "failed")
CONFIG_CHECK_RUN_FINISHED_STATUSES = ("success", "failed")
CONFIG_CHECK_RESULT_FINISHED_STATUSES = ("passed", "failed", "error")
TRANSFER_TARGET_FINISHED_STATUSES = ("success", "failed", "incomplete", "skipped")
NOTIFICATION_FINISHED_STATUSES = ("success", "failed")
REPORT_FINISHED_STATUSES = ("success", "failed")
LDAP_SYNC_FINISHED_STATUSES = ("success", "failed")


def _as_utc(value: datetime) -> datetime:
    """把时间统一为带 UTC 时区的 datetime，兼容调用方传入的 naive 时间。"""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _completion_time(model):
    """记录完成时间：优先 finished_at，缺失时回退 updated_at / created_at。"""
    return func.coalesce(model.finished_at, model.updated_at, model.created_at)


def _old_ids(
    db: Session,
    model,
    statuses: tuple[str, ...],
    cutoff: datetime,
    batch_size: int,
) -> list[int]:
    """查询一批超过保留天数且处于终态的记录 ID（按 ID 升序分批）。"""
    return [
        row[0]
        for row in db.query(model.id)
        .filter(
            model.status.in_(statuses),
            _completion_time(model) < cutoff,
        )
        .order_by(model.id)
        .limit(batch_size)
        .all()
    ]


def _remove_task_logs(relpaths: set[str]) -> int:
    """删除任务日志文件并尝试清理已空的单任务日志目录，返回删除的文件数。"""
    removed = 0
    for relpath in relpaths:
        if not relpath:
            continue
        try:
            path = resolve_log_path(relpath)
        except ValueError:
            logger.warning("任务日志路径越界，跳过删除: %s", relpath)
            continue
        try:
            if path.is_file():
                path.unlink()
                removed += 1
            # 清理已空的单任务目录及上级时间 / 类型目录（仅 logs/task 内部）；
            # 仍被其他日志占用时保持不动
            prune_empty_task_dirs(relpath)
        except OSError:
            logger.warning("删除任务日志文件失败: %s", path, exc_info=True)
    return removed


def _remove_transfer_dirs(job_ids: list[int]) -> int:
    """删除已清理传输作业对应的服务端中转目录，返回删除的目录数。"""
    removed = 0
    root = transfer_root()
    for job_id in job_ids:
        path = root / str(job_id)
        if not path.exists():
            continue
        try:
            shutil.rmtree(path)
            removed += 1
        except OSError:
            logger.warning("删除传输作业中转目录失败: %s", path, exc_info=True)
    return removed


def _cleanup_simple_table(
    db: Session,
    model,
    statuses: tuple[str, ...],
    cutoff: datetime,
    batch_size: int,
    key: str,
    stats: dict[str, int],
) -> None:
    """清理无子表的任务历史记录（定时任务运行 / 通知 / 报表 / AD 域同步运行）。"""
    while True:
        ids = _old_ids(db, model, statuses, cutoff, batch_size)
        if not ids:
            return
        deleted = (
            db.query(model)
            .filter(model.id.in_(ids), model.status.in_(statuses))
            .delete(synchronize_session=False)
            or 0
        )
        db.commit()
        stats[key] += deleted
        # 条件删除未命中（并发状态下记录已变化）时终止，避免死循环
        if deleted == 0:
            return


def _cleanup_batch_deploy(
    db: Session, cutoff: datetime, batch_size: int, stats: dict[str, int]
) -> None:
    """清理终态的批量下发任务及其目标、任务日志文件。"""
    while True:
        task_ids = _old_ids(
            db,
            BatchDeployTask,
            BATCH_DEPLOY_TASK_FINISHED_STATUSES,
            cutoff,
            batch_size,
        )
        if not task_ids:
            return
        log_paths = {
            row[0]
            for row in db.query(BatchDeployTarget.log_path)
            .filter(
                BatchDeployTarget.task_id.in_(task_ids),
                BatchDeployTarget.log_path != "",
            )
            .all()
        }
        # 先删子表目标再删父任务，避免外键约束阻止删除
        targets_deleted = (
            db.query(BatchDeployTarget)
            .filter(BatchDeployTarget.task_id.in_(task_ids))
            .delete(synchronize_session=False)
            or 0
        )
        tasks_deleted = (
            db.query(BatchDeployTask)
            .filter(
                BatchDeployTask.id.in_(task_ids),
                BatchDeployTask.status.in_(BATCH_DEPLOY_TASK_FINISHED_STATUSES),
            )
            .delete(synchronize_session=False)
            or 0
        )
        db.commit()
        stats["batch_deploy_tasks"] += tasks_deleted
        stats["batch_deploy_targets"] += targets_deleted
        stats["files"] += _remove_task_logs(log_paths)
        if tasks_deleted == 0:
            return


def _cleanup_network_deploy(
    db: Session, cutoff: datetime, batch_size: int, stats: dict[str, int]
) -> None:
    """清理终态的业务工单下发/撤销任务及其目标、任务日志文件。"""
    while True:
        task_ids = _old_ids(
            db,
            NetworkDeployTask,
            NETWORK_DEPLOY_TASK_FINISHED_STATUSES,
            cutoff,
            batch_size,
        )
        if not task_ids:
            return
        log_paths = {
            row[0]
            for row in db.query(NetworkDeployTarget.log_path)
            .filter(
                NetworkDeployTarget.task_id.in_(task_ids),
                NetworkDeployTarget.log_path != "",
            )
            .all()
        }
        targets_deleted = (
            db.query(NetworkDeployTarget)
            .filter(NetworkDeployTarget.task_id.in_(task_ids))
            .delete(synchronize_session=False)
            or 0
        )
        tasks_deleted = (
            db.query(NetworkDeployTask)
            .filter(
                NetworkDeployTask.id.in_(task_ids),
                NetworkDeployTask.status.in_(NETWORK_DEPLOY_TASK_FINISHED_STATUSES),
            )
            .delete(synchronize_session=False)
            or 0
        )
        db.commit()
        stats["network_deploy_tasks"] += tasks_deleted
        stats["network_deploy_targets"] += targets_deleted
        stats["files"] += _remove_task_logs(log_paths)
        if tasks_deleted == 0:
            return


def _cleanup_collection(
    db: Session, cutoff: datetime, batch_size: int, stats: dict[str, int]
) -> None:
    """清理终态的信息采集任务及其运行记录、采集日志文件。"""
    while True:
        task_ids = _old_ids(
            db,
            CollectionTask,
            COLLECTION_TASK_FINISHED_STATUSES,
            cutoff,
            batch_size,
        )
        if not task_ids:
            break
        log_paths = {
            row[0]
            for row in db.query(CollectorRun.log_path)
            .filter(
                CollectorRun.collection_task_id.in_(task_ids),
                CollectorRun.log_path != "",
            )
            .all()
        }
        runs_deleted = (
            db.query(CollectorRun)
            .filter(CollectorRun.collection_task_id.in_(task_ids))
            .delete(synchronize_session=False)
            or 0
        )
        tasks_deleted = (
            db.query(CollectionTask)
            .filter(
                CollectionTask.id.in_(task_ids),
                CollectionTask.status.in_(COLLECTION_TASK_FINISHED_STATUSES),
            )
            .delete(synchronize_session=False)
            or 0
        )
        db.commit()
        stats["collection_tasks"] += tasks_deleted
        stats["collector_runs"] += runs_deleted
        stats["files"] += _remove_task_logs(log_paths)
        if tasks_deleted == 0:
            break

    # 独立采集运行记录（未关联采集任务）按自身状态与完成时间清理
    while True:
        run_ids = [
            row[0]
            for row in db.query(CollectorRun.id)
            .filter(
                CollectorRun.collection_task_id.is_(None),
                CollectorRun.status.in_(COLLECTOR_RUN_FINISHED_STATUSES),
                _completion_time(CollectorRun) < cutoff,
            )
            .order_by(CollectorRun.id)
            .limit(batch_size)
            .all()
        ]
        if not run_ids:
            return
        log_paths = {
            row[0]
            for row in db.query(CollectorRun.log_path)
            .filter(CollectorRun.id.in_(run_ids), CollectorRun.log_path != "")
            .all()
        }
        deleted = (
            db.query(CollectorRun)
            .filter(
                CollectorRun.id.in_(run_ids),
                CollectorRun.status.in_(COLLECTOR_RUN_FINISHED_STATUSES),
            )
            .delete(synchronize_session=False)
            or 0
        )
        db.commit()
        stats["collector_runs"] += deleted
        stats["files"] += _remove_task_logs(log_paths)
        if deleted == 0:
            return


def _cleanup_config_check(
    db: Session, cutoff: datetime, batch_size: int, stats: dict[str, int]
) -> None:
    """清理终态的配置检查运行记录及其结果行。"""
    while True:
        run_ids = _old_ids(
            db,
            ConfigCheckRun,
            CONFIG_CHECK_RUN_FINISHED_STATUSES,
            cutoff,
            batch_size,
        )
        if not run_ids:
            return
        results_deleted = (
            db.query(ConfigCheckResult)
            .filter(ConfigCheckResult.run_id.in_(run_ids))
            .delete(synchronize_session=False)
            or 0
        )
        runs_deleted = (
            db.query(ConfigCheckRun)
            .filter(
                ConfigCheckRun.id.in_(run_ids),
                ConfigCheckRun.status.in_(CONFIG_CHECK_RUN_FINISHED_STATUSES),
            )
            .delete(synchronize_session=False)
            or 0
        )
        db.commit()
        stats["config_check_runs"] += runs_deleted
        stats["config_check_results"] += results_deleted
        if runs_deleted == 0:
            return


def _cleanup_transfer(
    db: Session, cutoff: datetime, batch_size: int, stats: dict[str, int]
) -> None:
    """清理终态的文件传输作业及其目标、服务端中转目录。"""
    while True:
        job_ids = _old_ids(
            db,
            TransferJob,
            TRANSFER_FINISHED_STATUSES,
            cutoff,
            batch_size,
        )
        if not job_ids:
            return
        targets_deleted = (
            db.query(TransferTarget)
            .filter(TransferTarget.job_id.in_(job_ids))
            .delete(synchronize_session=False)
            or 0
        )
        jobs_deleted = (
            db.query(TransferJob)
            .filter(
                TransferJob.id.in_(job_ids),
                TransferJob.status.in_(TRANSFER_FINISHED_STATUSES),
            )
            .delete(synchronize_session=False)
            or 0
        )
        db.commit()
        stats["transfer_jobs"] += jobs_deleted
        stats["transfer_targets"] += targets_deleted
        stats["files"] += _remove_transfer_dirs(job_ids)
        if jobs_deleted == 0:
            return


def cleanup_task_history(
    db: Session,
    retention_days: int = DEFAULT_HISTORY_RETENTION_DAYS,
    *,
    now: datetime | None = None,
    batch_size: int = HISTORY_CLEANUP_BATCH_SIZE,
) -> dict[str, int]:
    """清理超过保留天数的终态任务历史记录及关联日志 / 中转文件。

    返回各类记录的清理数量与删除文件数；仅删除已结束记录，
    pending / queued / running 记录以及 RADIUS 审计日志不会被清理。
    """
    days = int(retention_days or DEFAULT_HISTORY_RETENTION_DAYS)
    days = max(1, min(days, MAX_HISTORY_RETENTION_DAYS))
    current = _as_utc(now or utcnow())
    cutoff = current - timedelta(days=days)
    batch = max(1, int(batch_size))
    stats = {
        "scheduled_task_runs": 0,
        "batch_deploy_tasks": 0,
        "batch_deploy_targets": 0,
        "network_deploy_tasks": 0,
        "network_deploy_targets": 0,
        "collection_tasks": 0,
        "collector_runs": 0,
        "config_check_runs": 0,
        "config_check_results": 0,
        "transfer_jobs": 0,
        "transfer_targets": 0,
        "notification_logs": 0,
        "report_records": 0,
        "ldap_sync_runs": 0,
        "files": 0,
    }

    _cleanup_simple_table(
        db,
        ScheduledTaskRun,
        SCHEDULED_RUN_FINISHED_STATUSES,
        cutoff,
        batch,
        "scheduled_task_runs",
        stats,
    )
    _cleanup_batch_deploy(db, cutoff, batch, stats)
    _cleanup_network_deploy(db, cutoff, batch, stats)
    _cleanup_collection(db, cutoff, batch, stats)
    _cleanup_config_check(db, cutoff, batch, stats)
    _cleanup_transfer(db, cutoff, batch, stats)
    _cleanup_simple_table(
        db,
        NotificationLog,
        NOTIFICATION_FINISHED_STATUSES,
        cutoff,
        batch,
        "notification_logs",
        stats,
    )
    _cleanup_simple_table(
        db,
        ReportRecord,
        REPORT_FINISHED_STATUSES,
        cutoff,
        batch,
        "report_records",
        stats,
    )
    _cleanup_simple_table(
        db,
        LdapSyncRun,
        LDAP_SYNC_FINISHED_STATUSES,
        cutoff,
        batch,
        "ldap_sync_runs",
        stats,
    )
    stats["total"] = sum(
        value for key, value in stats.items() if key not in ("files", "total")
    )
    if stats["total"] or stats["files"]:
        logger.info(
            "历史任务记录清理完成：保留 %s 天，删除记录 %s 条，删除文件 %s 个",
            days,
            stats["total"],
            stats["files"],
        )
    return stats
