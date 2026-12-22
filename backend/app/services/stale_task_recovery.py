"""回收长时间无心跳的后台任务记录，避免 Worker 崩溃导致记录永久停留在执行中。

所有后台任务执行期间通过 task_heartbeat 定期刷新 heartbeat_at，正常运行的长时间任务不会命中回收条件；
仅当任务超过阈值既未结束又无心跳时才标记失败。阈值与定时任务保持一致：
queued / pending 超过 6 小时视为派发丢失；running 超过 12 小时无心跳视为 Worker 异常中断。
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from sqlalchemy import func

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
    RadiusAuditLog,
    ReportRecord,
    TransferJob,
    TransferTarget,
)
from app.models.base import utcnow
from app.services.task_heartbeat import (
    STALE_PENDING_TASK_HOURS,
    STALE_RUNNING_TASK_HOURS,
)

logger = logging.getLogger(__name__)

PENDING_TIMEOUT_MESSAGE = (
    f"排队超过 {STALE_PENDING_TASK_HOURS} 小时仍未执行，"
    "可能任务派发丢失或 Worker 长时间不可用"
)
RUNNING_TIMEOUT_MESSAGE = (
    f"执行超过 {STALE_RUNNING_TASK_HOURS} 小时无心跳且未回写结果，"
    "可能 Worker 异常中断"
)


def _last_activity(model, include_started: bool = True):
    """最近存活时间：优先心跳，其次开始时间（若有），最后创建时间。"""
    parts = [model.heartbeat_at]
    if include_started and hasattr(model, "started_at"):
        parts.append(model.started_at)
    parts.append(model.created_at)
    return func.coalesce(*parts)


def recover_stale_batch_deploy_tasks(
    db, pending_cutoff: datetime, running_cutoff: datetime, now: datetime
) -> int:
    recovered = db.query(BatchDeployTarget).filter(
        BatchDeployTarget.status == "running",
        _last_activity(BatchDeployTarget) < running_cutoff,
    ).update(
        {
            BatchDeployTarget.status: "failed",
            BatchDeployTarget.message: RUNNING_TIMEOUT_MESSAGE,
            BatchDeployTarget.finished_at: now,
        },
        synchronize_session=False,
    ) or 0
    recovered += db.query(BatchDeployTarget).filter(
        BatchDeployTarget.status == "pending",
        _last_activity(BatchDeployTarget, include_started=False) < pending_cutoff,
    ).update(
        {
            BatchDeployTarget.status: "failed",
            BatchDeployTarget.message: PENDING_TIMEOUT_MESSAGE,
            BatchDeployTarget.finished_at: now,
        },
        synchronize_session=False,
    ) or 0
    recovered += db.query(BatchDeployTask).filter(
        BatchDeployTask.status.in_(("pending", "queued")),
        _last_activity(BatchDeployTask, include_started=False) < pending_cutoff,
    ).update(
        {
            BatchDeployTask.status: "failed",
            BatchDeployTask.message: PENDING_TIMEOUT_MESSAGE,
            BatchDeployTask.finished_at: now,
        },
        synchronize_session=False,
    ) or 0
    recovered += db.query(BatchDeployTask).filter(
        BatchDeployTask.status == "running",
        _last_activity(BatchDeployTask) < running_cutoff,
    ).update(
        {
            BatchDeployTask.status: "failed",
            BatchDeployTask.message: RUNNING_TIMEOUT_MESSAGE,
            BatchDeployTask.finished_at: now,
        },
        synchronize_session=False,
    ) or 0
    # 目标均已结束但父任务仍在 running 的记录（父任务心跳可能仍在刷新）：重算父任务终态
    recovered += _refresh_stale_batch_deploy_tasks(db)
    return recovered


def _refresh_stale_batch_deploy_tasks(db) -> int:
    """把目标均已结束但父任务仍在 running 的批量下发记录刷新为终态。"""
    updated = 0
    try:
        from app.services.batch_deploy_service import refresh_task_counts

        active_task_ids = [
            row[0]
            for row in db.query(BatchDeployTask.id)
            .filter(BatchDeployTask.status == "running")
            .all()
        ]
        for task_id in active_task_ids:
            has_active_target = (
                db.query(BatchDeployTarget.id)
                .filter(
                    BatchDeployTarget.task_id == task_id,
                    BatchDeployTarget.status.in_(("pending", "running")),
                )
                .first()
                is not None
            )
            if has_active_target:
                continue
            # commit=False：与本次批量下发回收更新共用事务，由 recover_stale_background_tasks 统一提交
            task = db.get(BatchDeployTask, task_id)
            previous_status = task.status if task is not None else "running"
            refresh_task_counts(db, task_id, commit=False)
            if task is not None:
                db.expire(task)
            refreshed = db.get(BatchDeployTask, task_id)
            if refreshed is not None and refreshed.status != previous_status:
                updated += 1
    except Exception:
        logger.exception("刷新批量下发任务终态失败")
        raise
    return updated


def recover_stale_collection_tasks(
    db, pending_cutoff: datetime, running_cutoff: datetime, now: datetime
) -> int:
    stale_run_ids = [
        row[0]
        for row in db.query(CollectorRun.id)
        .filter(
            CollectorRun.status == "running",
            _last_activity(CollectorRun) < running_cutoff,
        )
        .all()
    ]
    pending_run_ids = [
        row[0]
        for row in db.query(CollectorRun.id)
        .filter(
            CollectorRun.status.in_(("pending", "queued")),
            _last_activity(CollectorRun, include_started=False) < pending_cutoff,
        )
        .all()
    ]
    recovered = 0
    if stale_run_ids:
        recovered += db.query(CollectorRun).filter(
            CollectorRun.id.in_(stale_run_ids)
        ).update(
            {
                CollectorRun.status: "failed",
                CollectorRun.error: RUNNING_TIMEOUT_MESSAGE,
                CollectorRun.finished_at: now,
            },
            synchronize_session=False,
        ) or 0
    if pending_run_ids:
        recovered += db.query(CollectorRun).filter(
            CollectorRun.id.in_(pending_run_ids)
        ).update(
            {
                CollectorRun.status: "failed",
                CollectorRun.error: PENDING_TIMEOUT_MESSAGE,
                CollectorRun.finished_at: now,
            },
            synchronize_session=False,
        ) or 0
    affected_task_ids = {
        row[0]
        for row in db.query(CollectorRun.collection_task_id)
        .filter(
            CollectorRun.id.in_(stale_run_ids + pending_run_ids),
            CollectorRun.collection_task_id.isnot(None),
        )
        .all()
    }
    stale_running_task_ids = {
        row[0]
        for row in db.query(CollectionTask.id)
        .filter(
            CollectionTask.status == "running",
            _last_activity(CollectionTask) < running_cutoff,
        )
        .all()
    }
    stale_pending_task_ids = {
        row[0]
        for row in db.query(CollectionTask.id)
        .filter(
            CollectionTask.status.in_(("pending", "queued")),
            _last_activity(CollectionTask, include_started=False) < pending_cutoff,
        )
        .all()
    }
    stale_task_ids = stale_running_task_ids | stale_pending_task_ids
    if stale_task_ids:
        recovered += db.query(CollectionTask).filter(
            CollectionTask.id.in_(stale_task_ids)
        ).update(
            {
                CollectionTask.status: "failed",
                CollectionTask.finished_at: now,
            },
            synchronize_session=False,
        ) or 0
    # 仅刷新未被回收且父任务心跳仍在的采集任务，避免把已回收的父任务重新改回 running
    refresh_ids = affected_task_ids - stale_task_ids
    if refresh_ids:
        try:
            from app.services.collector_service import refresh_collection_task_status

            for task_id in refresh_ids:
                refresh_collection_task_status(db, task_id, commit=False)
        except Exception:
            logger.exception("刷新采集任务终态失败")
            raise
    return recovered


def recover_stale_config_check_runs(
    db, pending_cutoff: datetime, running_cutoff: datetime, now: datetime
) -> int:
    stale_run_ids = [
        row[0]
        for row in db.query(ConfigCheckRun.id)
        .filter(
            ConfigCheckRun.status == "running",
            _last_activity(ConfigCheckRun) < running_cutoff,
        )
        .all()
    ]
    pending_run_ids = [
        row[0]
        for row in db.query(ConfigCheckRun.id)
        .filter(
            ConfigCheckRun.status.in_(("pending", "queued")),
            _last_activity(ConfigCheckRun, include_started=False) < pending_cutoff,
        )
        .all()
    ]
    recovered = 0
    if stale_run_ids:
        recovered += db.query(ConfigCheckRun).filter(
            ConfigCheckRun.id.in_(stale_run_ids)
        ).update(
            {
                ConfigCheckRun.status: "failed",
                ConfigCheckRun.failed: ConfigCheckRun.total,
                ConfigCheckRun.passed: 0,
                ConfigCheckRun.message: RUNNING_TIMEOUT_MESSAGE,
                ConfigCheckRun.finished_at: now,
            },
            synchronize_session=False,
        ) or 0
    if pending_run_ids:
        recovered += db.query(ConfigCheckRun).filter(
            ConfigCheckRun.id.in_(pending_run_ids)
        ).update(
            {
                ConfigCheckRun.status: "failed",
                ConfigCheckRun.failed: ConfigCheckRun.total,
                ConfigCheckRun.passed: 0,
                ConfigCheckRun.message: PENDING_TIMEOUT_MESSAGE,
                ConfigCheckRun.finished_at: now,
            },
            synchronize_session=False,
        ) or 0
    all_stale_run_ids = stale_run_ids + pending_run_ids
    if all_stale_run_ids:
        db.query(ConfigCheckResult).filter(
            ConfigCheckResult.run_id.in_(all_stale_run_ids),
            ConfigCheckResult.status == "pending",
        ).update(
            {
                ConfigCheckResult.status: "error",
                ConfigCheckResult.message: RUNNING_TIMEOUT_MESSAGE,
                ConfigCheckResult.finished_at: now,
            },
            synchronize_session=False,
        )
    return recovered


def recover_stale_transfer_jobs(
    db, pending_cutoff: datetime, running_cutoff: datetime, now: datetime
) -> int:
    recovered = db.query(TransferTarget).filter(
        TransferTarget.status == "running",
        _last_activity(TransferTarget) < running_cutoff,
    ).update(
        {
            TransferTarget.status: "failed",
            TransferTarget.message: RUNNING_TIMEOUT_MESSAGE,
            TransferTarget.finished_at: now,
            TransferTarget.speed: 0.0,
        },
        synchronize_session=False,
    ) or 0
    recovered += db.query(TransferTarget).filter(
        TransferTarget.status == "pending",
        _last_activity(TransferTarget, include_started=False) < pending_cutoff,
    ).update(
        {
            TransferTarget.status: "failed",
            TransferTarget.message: PENDING_TIMEOUT_MESSAGE,
            TransferTarget.finished_at: now,
        },
        synchronize_session=False,
    ) or 0
    recovered += db.query(TransferJob).filter(
        TransferJob.status.in_(("pending", "queued")),
        _last_activity(TransferJob, include_started=False) < pending_cutoff,
    ).update(
        {
            TransferJob.status: "failed",
            TransferJob.message: PENDING_TIMEOUT_MESSAGE,
            TransferJob.finished_at: now,
        },
        synchronize_session=False,
    ) or 0
    recovered += db.query(TransferJob).filter(
        TransferJob.status == "running",
        _last_activity(TransferJob) < running_cutoff,
    ).update(
        {
            TransferJob.status: "failed",
            TransferJob.message: RUNNING_TIMEOUT_MESSAGE,
            TransferJob.finished_at: now,
        },
        synchronize_session=False,
    ) or 0
    return recovered


def recover_stale_notification_logs(
    db, pending_cutoff: datetime, running_cutoff: datetime, now: datetime
) -> int:
    recovered = db.query(NotificationLog).filter(
        NotificationLog.status.in_(("pending", "queued")),
        _last_activity(NotificationLog, include_started=False) < pending_cutoff,
    ).update(
        {
            NotificationLog.status: "failed",
            NotificationLog.error: PENDING_TIMEOUT_MESSAGE,
            NotificationLog.finished_at: now,
        },
        synchronize_session=False,
    ) or 0
    recovered += db.query(NotificationLog).filter(
        NotificationLog.status == "running",
        _last_activity(NotificationLog, include_started=False) < running_cutoff,
    ).update(
        {
            NotificationLog.status: "failed",
            NotificationLog.error: RUNNING_TIMEOUT_MESSAGE,
            NotificationLog.finished_at: now,
        },
        synchronize_session=False,
    ) or 0
    return recovered


def recover_stale_report_records(
    db, pending_cutoff: datetime, running_cutoff: datetime, now: datetime
) -> int:
    recovered = db.query(ReportRecord).filter(
        ReportRecord.status.in_(("pending", "queued")),
        _last_activity(ReportRecord, include_started=False) < pending_cutoff,
    ).update(
        {
            ReportRecord.status: "failed",
            ReportRecord.error: PENDING_TIMEOUT_MESSAGE,
            ReportRecord.finished_at: now,
        },
        synchronize_session=False,
    ) or 0
    recovered += db.query(ReportRecord).filter(
        ReportRecord.status == "running",
        _last_activity(ReportRecord) < running_cutoff,
    ).update(
        {
            ReportRecord.status: "failed",
            ReportRecord.error: RUNNING_TIMEOUT_MESSAGE,
            ReportRecord.finished_at: now,
        },
        synchronize_session=False,
    ) or 0
    return recovered


def recover_stale_ldap_sync_runs(
    db, pending_cutoff: datetime, running_cutoff: datetime, now: datetime
) -> int:
    """回收长时间无心跳的 AD 域手动同步记录：排队丢失 / 执行中断标记失败。"""
    recovered = db.query(LdapSyncRun).filter(
        LdapSyncRun.status.in_(("pending", "queued")),
        _last_activity(LdapSyncRun, include_started=False) < pending_cutoff,
    ).update(
        {
            LdapSyncRun.status: "failed",
            LdapSyncRun.error: PENDING_TIMEOUT_MESSAGE,
            LdapSyncRun.finished_at: now,
        },
        synchronize_session=False,
    ) or 0
    recovered += db.query(LdapSyncRun).filter(
        LdapSyncRun.status == "running",
        _last_activity(LdapSyncRun) < running_cutoff,
    ).update(
        {
            LdapSyncRun.status: "failed",
            LdapSyncRun.error: RUNNING_TIMEOUT_MESSAGE,
            LdapSyncRun.finished_at: now,
        },
        synchronize_session=False,
    ) or 0
    return recovered


def recover_stale_radius_auth_tests(
    db, pending_cutoff: datetime, running_cutoff: datetime, now: datetime
) -> int:
    # 认证测试记录创建时即为 pending，后台执行期间刷新心跳；按无心跳超时判定 Worker 异常
    return db.query(RadiusAuditLog).filter(
        RadiusAuditLog.status == "pending",
        _last_activity(RadiusAuditLog, include_started=False) < running_cutoff,
    ).update(
        {
            RadiusAuditLog.status: "error",
            RadiusAuditLog.reply_message: (
                f"后台认证测试超过 {STALE_RUNNING_TASK_HOURS} 小时无心跳且未完成，"
                "可能 Worker 异常中断"
            ),
        },
        synchronize_session=False,
    ) or 0


def recover_stale_network_deploy_tasks(
    db, pending_cutoff: datetime, running_cutoff: datetime, now: datetime
) -> int:
    """回收超时的业务工单下发任务/目标并同步工单失败状态与具体原因。

    - 目标 running 无心跳按执行超时、pending 超时按派发丢失标记 failed；
    - 父任务超时后其仍未结束的目标补写对应超时原因，再由 refresh_task_counts
      统一汇总任务终态、写入工单 deploy_message 与 deploy_log；
    - 目标均已结束但父任务仍为活动状态的记录同样刷新，避免工单卡在 deploying。
    """
    recovered = db.query(NetworkDeployTarget).filter(
        NetworkDeployTarget.status == "running",
        _last_activity(NetworkDeployTarget) < running_cutoff,
    ).update(
        {
            NetworkDeployTarget.status: "failed",
            NetworkDeployTarget.message: RUNNING_TIMEOUT_MESSAGE,
            NetworkDeployTarget.finished_at: now,
        },
        synchronize_session=False,
    ) or 0
    recovered += db.query(NetworkDeployTarget).filter(
        NetworkDeployTarget.status == "pending",
        _last_activity(NetworkDeployTarget, include_started=False) < pending_cutoff,
    ).update(
        {
            NetworkDeployTarget.status: "failed",
            NetworkDeployTarget.message: PENDING_TIMEOUT_MESSAGE,
            NetworkDeployTarget.finished_at: now,
        },
        synchronize_session=False,
    ) or 0
    stale_running_task_ids = {
        row[0]
        for row in db.query(NetworkDeployTask.id)
        .filter(
            NetworkDeployTask.status == "running",
            _last_activity(NetworkDeployTask) < running_cutoff,
        )
        .all()
    }
    stale_pending_task_ids = {
        row[0]
        for row in db.query(NetworkDeployTask.id)
        .filter(
            NetworkDeployTask.status.in_(("pending", "queued")),
            _last_activity(NetworkDeployTask, include_started=False) < pending_cutoff,
        )
        .all()
    }
    stale_task_ids = stale_running_task_ids | stale_pending_task_ids
    for task_ids, message in (
        (stale_running_task_ids, RUNNING_TIMEOUT_MESSAGE),
        (stale_pending_task_ids, PENDING_TIMEOUT_MESSAGE),
    ):
        if not task_ids:
            continue
        recovered += db.query(NetworkDeployTarget).filter(
            NetworkDeployTarget.task_id.in_(task_ids),
            NetworkDeployTarget.status.in_(("pending", "running")),
        ).update(
            {
                NetworkDeployTarget.status: "failed",
                NetworkDeployTarget.message: message,
                NetworkDeployTarget.finished_at: now,
            },
            synchronize_session=False,
        ) or 0

    active_task_ids = {
        row[0]
        for row in db.query(NetworkDeployTask.id)
        .filter(NetworkDeployTask.status.in_(("pending", "queued", "running")))
        .all()
    }
    from app.services.network.deploy_task_service import (
        refresh_task_counts,
        sync_request_from_task,
    )

    for task_id in sorted(active_task_ids | stale_task_ids):
        has_active_target = (
            db.query(NetworkDeployTarget.id)
            .filter(
                NetworkDeployTarget.task_id == task_id,
                NetworkDeployTarget.status.in_(("pending", "running")),
            )
            .first()
            is not None
        )
        if has_active_target:
            continue
        task = db.get(NetworkDeployTask, task_id)
        if task is None:
            continue
        has_any_target = (
            db.query(NetworkDeployTarget.id)
            .filter(NetworkDeployTarget.task_id == task_id)
            .first()
            is not None
        )
        previous_status = task.status
        if not has_any_target:
            message = (
                RUNNING_TIMEOUT_MESSAGE
                if task_id in stale_running_task_ids
                else PENDING_TIMEOUT_MESSAGE
            )
            db.query(NetworkDeployTask).filter(NetworkDeployTask.id == task_id).update(
                {
                    NetworkDeployTask.status: "failed",
                    NetworkDeployTask.message: message,
                    NetworkDeployTask.finished_at: now,
                },
                synchronize_session=False,
            )
            db.flush()
            sync_request_from_task(db, task_id, commit=False)
            recovered += 1
            continue
        refresh_task_counts(db, task_id, commit=False)
        db.expire(task)
        refreshed = db.get(NetworkDeployTask, task_id)
        if refreshed is not None and refreshed.status != previous_status:
            recovered += 1
    return recovered


def recover_stale_background_tasks(
    db, now: datetime | None = None
) -> int:
    """回收所有后台任务类型中长时间无心跳的 pending/queued/running 记录。"""
    now = now or utcnow()
    pending_cutoff = now - timedelta(hours=STALE_PENDING_TASK_HOURS)
    running_cutoff = now - timedelta(hours=STALE_RUNNING_TASK_HOURS)
    recovered = 0
    for handler in (
        recover_stale_batch_deploy_tasks,
        recover_stale_collection_tasks,
        recover_stale_config_check_runs,
        recover_stale_transfer_jobs,
        recover_stale_notification_logs,
        recover_stale_report_records,
        recover_stale_ldap_sync_runs,
        recover_stale_radius_auth_tests,
        recover_stale_network_deploy_tasks,
    ):
        # 逐类型独立提交：某一类型异常只回滚自身，不影响其他类型的回收结果
        try:
            count = handler(db, pending_cutoff, running_cutoff, now) or 0
        except Exception:
            db.rollback()
            logger.exception("回收后台任务记录失败: %s", handler.__name__)
            continue
        if count:
            db.commit()
            recovered += count
        else:
            db.rollback()
    if recovered:
        logger.warning("回收超时后台任务记录：%s 条", recovered)
    return recovered
