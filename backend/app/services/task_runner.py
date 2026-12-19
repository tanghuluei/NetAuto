"""任务分发：生产走 Celery，开发模式下退回本地线程。"""

import logging
import threading

from app.core.config import get_settings

logger = logging.getLogger(__name__)


def _run_in_thread(target, *args) -> None:
    thread = threading.Thread(target=target, args=args, daemon=True)
    thread.start()


def dispatch_batch_deploy(task_id: int) -> str:
    settings = get_settings()
    if settings.task_mode == "celery":
        try:
            from app.workers.tasks import run_batch_deploy_task

            run_batch_deploy_task.delay(task_id)
            return "celery"
        except Exception:
            logger.exception("Celery 任务分发失败，回退到本地线程")
    from app.services.batch_deploy_service import run_batch_deploy

    _run_in_thread(run_batch_deploy, task_id)
    return "eager"


def dispatch_collector_runs(run_ids: list[int]) -> str:
    if not run_ids:
        return "none"
    settings = get_settings()
    if settings.task_mode == "celery":
        try:
            from app.workers.tasks import run_collector_runs_task

            run_collector_runs_task.delay(run_ids)
            return "celery"
        except Exception:
            logger.exception("Celery 任务分发失败，回退到本地线程")
    from app.services.collector_service import execute_runs

    _run_in_thread(execute_runs, run_ids)
    return "eager"


def dispatch_config_check(run_id: int) -> str:
    settings = get_settings()
    if settings.task_mode == "celery":
        try:
            from app.workers.tasks import run_config_check_task

            run_config_check_task.delay(run_id)
            return "celery"
        except Exception:
            logger.exception("Celery 任务分发失败，回退到本地线程")
    from app.services.config_check_service import execute_run

    _run_in_thread(execute_run, run_id)
    return "eager"


def dispatch_scheduled_task(run_id: int) -> str:
    """派发定时任务运行记录到后台执行（Celery 或本地线程）。"""
    settings = get_settings()
    if settings.task_mode == "celery":
        try:
            from app.workers.tasks import run_scheduled_task_task

            run_scheduled_task_task.delay(run_id)
            return "celery"
        except Exception:
            logger.exception("Celery 任务分发失败，回退到本地线程")
    from app.services.scheduler_service import execute_scheduled_task_run

    _run_in_thread(execute_scheduled_task_run, run_id)
    return "eager"


def dispatch_ldap_sync(trigger: str = "cron") -> str:
    """派发 AD 域自动同步到后台执行（Celery 或本地线程）。"""
    settings = get_settings()
    if settings.task_mode == "celery":
        try:
            from app.workers.tasks import run_ldap_sync_task

            run_ldap_sync_task.delay(trigger)
            return "celery"
        except Exception:
            logger.exception("Celery 任务分发失败，回退到本地线程")
    from app.services.ldap_service import run_ldap_sync_job

    _run_in_thread(run_ldap_sync_job, trigger)
    return "eager"


def dispatch_transfer(job_id: int) -> str:
    settings = get_settings()
    if settings.task_mode == "celery":
        try:
            from app.workers.tasks import run_transfer_task

            run_transfer_task.delay(job_id)
            return "celery"
        except Exception:
            logger.exception("Celery 任务分发失败，回退到本地线程")
    from app.services.transfer_service import run_transfer_job

    _run_in_thread(run_transfer_job, job_id)
    return "eager"



def dispatch_radius_auth_test(
    log_id: int, server_id: int, payload: dict, created_by: str = ""
) -> str:
    """派发 RADIUS 认证测试到后台执行（Celery 或本地线程）。"""
    settings = get_settings()
    if settings.task_mode == "celery":
        try:
            from app.workers.tasks import run_radius_auth_test_task

            run_radius_auth_test_task.delay(log_id, server_id, payload, created_by)
            return "celery"
        except Exception:
            logger.exception("Celery 任务分发失败，回退到本地线程")
    from app.services.aaa_service import run_radius_auth_test

    _run_in_thread(run_radius_auth_test, log_id, server_id, payload, created_by)
    return "eager"


def dispatch_notification_send(log_id: int) -> str:
    """派发外部通知发送到后台执行（Celery 或本地线程）。"""
    settings = get_settings()
    if settings.task_mode == "celery":
        try:
            from app.workers.tasks import send_notification_task

            send_notification_task.delay(log_id)
            return "celery"
        except Exception:
            logger.exception("Celery 任务分发失败，回退到本地线程")
    from app.services.notification_service import execute_send_log

    _run_in_thread(execute_send_log, log_id)
    return "eager"


def dispatch_report_generation(report_id: int) -> str:
    """派发报表生成任务到后台执行（Celery 或本地线程）。"""
    settings = get_settings()
    if settings.task_mode == "celery":
        try:
            from app.workers.tasks import generate_report_task

            generate_report_task.delay(report_id)
            return "celery"
        except Exception:
            logger.exception("Celery 任务分发失败，回退到本地线程")
    from app.services.report_service import execute_report

    _run_in_thread(execute_report, report_id)
    return "eager"
