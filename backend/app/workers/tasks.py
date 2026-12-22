import logging

from app.core.db import SessionLocal
from app.core.log_setup import cleanup_old_logs
from app.models import Device
from app.services.backup_service import create_backup
from app.services.batch_deploy_service import run_batch_deploy
from app.services.collector_service import execute_runs
from app.services.config_check_service import execute_run
from app.services.scheduler_service import (
    check_due_scheduled_tasks,
    execute_scheduled_task_run,
)
from app.services.transfer_service import run_transfer_job
from app.workers.celery_app import celery_app

logger = logging.getLogger(__name__)


@celery_app.task(name="batch_deploy.run")
def run_batch_deploy_task(task_id: int) -> None:
    run_batch_deploy(task_id)


@celery_app.task(name="network_deploy.run")
def run_network_deploy_task(task_id: int) -> None:
    """后台执行业务工单下发/撤销任务并回写工单状态。"""
    from app.services.network.deploy_task_service import run_network_deploy

    run_network_deploy(task_id)


@celery_app.task(name="collector.run")
def run_collector_runs_task(
    run_ids: list[int], concurrency: int | None = None
) -> None:
    execute_runs(run_ids, concurrency)


@celery_app.task(name="config_check.run")
def run_config_check_task(run_id: int) -> None:
    execute_run(run_id)


@celery_app.task(name="transfer.run")
def run_transfer_task(job_id: int) -> None:
    run_transfer_job(job_id)


@celery_app.task(name="scheduled_tasks.check")
def check_scheduled_tasks_task() -> None:
    check_due_scheduled_tasks()


@celery_app.task(name="scheduled_task.run")
def run_scheduled_task_task(run_id: int) -> None:
    """执行定时任务运行记录；调度检查只负责派发，不等待任务完成。"""
    execute_scheduled_task_run(run_id)


@celery_app.task(name="beat.heartbeat")
def beat_heartbeat_task() -> None:
    """Beat 定时投递心跳，供后端监控线程判断 Beat 是否存活。"""
    from app.services.task_runner import record_celery_beat_heartbeat

    record_celery_beat_heartbeat()


@celery_app.task(name="logs.cleanup")
def cleanup_logs_task() -> None:
    """所有类型日志统一按「保留历史日志文件数」清理。"""
    cleanup_old_logs(runtime=True)


@celery_app.task(name="backup.device")
def backup_device_task(device_id: int, source: str = "scheduled") -> None:
    db = SessionLocal()
    try:
        device = db.get(Device, device_id)
        if device is None:
            logger.warning("定时备份设备不存在或已删除: device_id=%s", device_id)
            return
        try:
            create_backup(db, device, source, "scheduler")
        except Exception:
            # 保留失败日志，避免后台备份异常被静默吞掉
            logger.exception("定时备份设备 %s 失败", device_id)
    finally:
        db.close()


@celery_app.task(name="server_manage.radius.auth_test")
def run_radius_auth_test_task(
    log_id: int, payload: dict, created_by: str = ""
) -> None:
    """后台执行 RADIUS 认证测试，结果回写 RADIUS 审计日志。"""
    from app.services.radius_service import run_radius_auth_test

    run_radius_auth_test(log_id, payload, created_by)


@celery_app.task(name="server_manage.radius.external_probe")
def run_radius_external_probe_task(server_id: int) -> None:
    """后台主动探测单台外部 RADIUS，结果写回在线状态与心跳字段。"""
    from app.services.radius_service import run_radius_external_probe_task as probe

    probe(server_id)


@celery_app.task(name="notification.send")
def send_notification_task(log_id: int) -> None:
    """后台发送外部通知并回写发送记录。"""
    from app.services.notification_service import execute_send_log

    execute_send_log(log_id)


@celery_app.task(name="report.generate")
def generate_report_task(report_id: int) -> None:
    """后台生成报表并回写汇总与明细。"""
    from app.services.report_service import execute_report

    execute_report(report_id)


@celery_app.task(name="ldap.sync.run")
def run_ldap_sync_task(run_id: int) -> None:
    """后台执行 AD 域手动同步并回写运行记录与系统日志。"""
    from app.services.ldap_service import execute_ldap_sync_run

    execute_ldap_sync_run(run_id)
