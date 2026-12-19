from app.core.db import SessionLocal
from app.core.log_setup import cleanup_old_logs
from app.models import Device
from app.services.backup_service import create_backup
from app.services.batch_deploy_service import run_batch_deploy
from app.services.collector_service import execute_runs
from app.services.config_check_service import execute_run
from app.services.ldap_service import run_ldap_sync_job
from app.services.scheduler_service import (
    check_due_ldap_sync,
    check_due_scheduled_tasks,
    execute_scheduled_task_run,
)
from app.services.transfer_service import run_transfer_job
from app.workers.celery_app import celery_app


@celery_app.task(name="batch_deploy.run")
def run_batch_deploy_task(task_id: int) -> None:
    run_batch_deploy(task_id)


@celery_app.task(name="collector.run")
def run_collector_runs_task(run_ids: list[int]) -> None:
    execute_runs(run_ids)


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


@celery_app.task(name="ldap_sync.check")
def check_ldap_sync_task() -> None:
    """检查 AD 域自动同步 Cron 是否到期，仅派发后台同步任务。"""
    check_due_ldap_sync()


@celery_app.task(name="ldap_sync.run")
def run_ldap_sync_task(trigger: str = "cron") -> None:
    """后台执行 AD 域同步。"""
    run_ldap_sync_job(trigger)


@celery_app.task(name="logs.cleanup")
def cleanup_logs_task() -> None:
    """所有类型日志统一按「保留历史日志文件数」清理。"""
    cleanup_old_logs(runtime=True)


@celery_app.task(name="backup.device")
def backup_device_task(device_id: int, source: str = "scheduled") -> None:
    db = SessionLocal()
    try:
        device = db.get(Device, device_id)
        if device is not None:
            try:
                create_backup(db, device, source, "scheduler")
            except Exception:
                pass
    finally:
        db.close()


@celery_app.task(name="logs.cleanup")
def cleanup_logs_task() -> None:
    from app.core.log_setup import cleanup_old_logs

    cleanup_old_logs(runtime=True)
