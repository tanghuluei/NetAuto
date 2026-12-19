import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.db import SessionLocal
from app.core.log_setup import append_log, task_log_relpath, write_log
from app.core.timeutil import now_local
from app.drivers import DriverError
from app.models import BatchDeployTarget, BatchDeployTask, Device
from app.models.base import utcnow
from app.services.backup_service import store_backup
from app.services.device_service import open_driver, run_commands
from app.services.locks import device_lock
from app.services.settings_service import get_runtime_settings

MAX_LOG_CHARS = 20_000


def _limit(text: str, size: int = MAX_LOG_CHARS) -> str:
    if not text:
        return ""
    return text if len(text) <= size else text[:size] + "\n...(已截断)"


def resolve_devices(db: Session, device_ids: list[int]) -> list[Device]:
    if not device_ids:
        raise ValueError("请至少选择一台目标设备")
    query = db.query(Device).filter(Device.id.in_(device_ids))
    devices = query.order_by(Device.id).all()
    if not devices:
        raise ValueError("没有找到匹配的目标设备")
    return devices


def create_batch_deploy(db: Session, payload, username: str) -> BatchDeployTask:
    devices = resolve_devices(db, payload.device_ids)

    raw_config = (payload.raw_config or "").strip()
    if not raw_config:
        raise ValueError("请填写要下发的配置内容")

    # 批量下发只支持直接提交配置内容；mode / variables 等模板下发字段仅为兼容旧记录保留
    task = BatchDeployTask(
        name=payload.name,
        mode="raw",
        template_version_id=None,
        variables={},
        raw_config=raw_config,
        max_concurrency=payload.max_concurrency,
        stop_on_error=payload.stop_on_error,
        backup_before_deploy=payload.backup_before_deploy,
        status="pending",
        total=len(devices),
        created_by=username,
    )
    db.add(task)
    db.flush()
    for device in devices:
        db.add(
            BatchDeployTarget(
                task_id=task.id,
                device_id=device.id,
                device_name=device.name,
                status="pending",
            )
        )
    db.commit()
    db.refresh(task)
    return task


def refresh_task_counts(db: Session, task_id: int) -> None:
    task = db.get(BatchDeployTask, task_id)
    if task is None:
        return
    rows = (
        db.query(BatchDeployTarget.status, func.count(BatchDeployTarget.id))
        .filter(BatchDeployTarget.task_id == task_id)
        .group_by(BatchDeployTarget.status)
        .all()
    )
    counts = {status: count for status, count in rows}
    task.succeeded = counts.get("success", 0)
    task.failed = counts.get("failed", 0)
    task.skipped = counts.get("skipped", 0)
    task.total = sum(counts.values())

    pending = counts.get("pending", 0)
    running = counts.get("running", 0)
    if task.status != "cancelled" and pending == 0 and running == 0:
        if task.failed > 0 and task.succeeded > 0:
            task.status = "partial"
        elif task.failed > 0:
            task.status = "failed"
        elif task.succeeded > 0:
            task.status = "success"
        else:
            task.status = "failed"
        task.finished_at = task.finished_at or utcnow()
    db.commit()


def execute_target(target_id: int) -> None:
    db = SessionLocal()
    runtime = get_runtime_settings(db)
    target: BatchDeployTarget | None = None
    driver = None
    try:
        target = db.get(BatchDeployTarget, target_id)
        if target is None or target.status != "pending":
            return
        task = db.get(BatchDeployTask, target.task_id)
        if task is None:
            return
        if task.status == "cancelled":
            target.status = "skipped"
            target.message = "任务已取消"
            db.commit()
            return

        device = db.get(Device, target.device_id)
        if device is None:
            raise DriverError("目标设备不存在或已被删除")

        target.status = "running"
        target.started_at = utcnow()
        target.log = ""
        target.log_path = task_log_relpath(task.id, target.id)
        write_log(
            target.log_path,
            (
                f"任务: {task.name} (#{task.id})\n"
                f"设备: {target.device_name} (#{target.device_id})\n"
                f"开始时间: {now_local():%Y-%m-%d %H:%M:%S}\n"
                f"{'-' * 60}\n"
            ),
            append=False,
        )
        db.commit()

        rendered = task.raw_config or ""
        target.rendered_config = rendered
        db.commit()

        with device_lock(device.id):
            try:
                driver = open_driver(device)
                driver.connect()
                append_log(target.log_path, f"已连接设备 {device.host}:{device.port}")

                # 按任务开关在下发前保存现网配置；不再生成配置差异对比
                if task.backup_before_deploy:
                    try:
                        current = driver.get_config()
                    except Exception as exc:
                        current = ""
                        append_log(
                            target.log_path,
                            f"读取当前配置失败，跳过下发前备份：{exc}",
                        )
                    if current:
                        backup = store_backup(
                            db, device, current, "pre_deploy", task.created_by
                        )
                        target.backup_id = backup.id
                        db.commit()
                        append_log(target.log_path, f"已创建下发前备份 #{backup.id}")

                # 与设备管理「执行命令」保持同一逻辑：逐行原样下发并检测报错/超时
                commands = [
                    line.rstrip()
                    for line in rendered.splitlines()
                    if line.strip() and not line.strip().startswith(("!", "#"))
                ]
                if not commands:
                    append_log(target.log_path, "没有可下发的配置行")
                    target.status = "success"
                    target.message = "没有可下发的配置行"
                    target.finished_at = utcnow()
                    db.commit()
                    return

                append_log(
                    target.log_path,
                    f"开始下发配置，共 {len(commands)} 条命令",
                )

                def _log_command(_index, _total, command, output):
                    append_log(
                        target.log_path,
                        f"> {command}\n{(output or '').strip() or '(无输出)'}",
                    )

                _, failures = run_commands(
                    driver,
                    commands,
                    stop_on_error=task.stop_on_error,
                    on_output=_log_command,
                )
                if failures:
                    first = failures[0]
                    if task.stop_on_error:
                        message = (
                            f"第 {first['index']}/{first['total']} 条命令报错或超时"
                            f"（{first['error']}），已停止后续命令：{first['command']}"
                        )
                    else:
                        message = (
                            f"共 {len(failures)} 条命令报错或超时，首个错误"
                            f"（第 {first['index']}/{first['total']} 条）："
                            f"{first['command']}（{first['error']}）"
                        )
                    target.status = "failed"
                    target.message = message
                    target.finished_at = utcnow()
                    append_log(target.log_path, f"执行失败：{message}")
                    db.commit()
                else:
                    target.status = "success"
                    target.message = "下发成功"
                    target.finished_at = utcnow()
                    append_log(target.log_path, "下发完成")
                    db.commit()
            except DriverError as exc:
                target.status = "failed"
                target.message = str(exc)
                target.finished_at = utcnow()
                append_log(target.log_path, f"执行失败：{exc}")
                db.commit()
            except Exception as exc:
                target.status = "failed"
                target.message = str(exc)
                target.finished_at = utcnow()
                append_log(target.log_path, "执行异常：\n" + traceback.format_exc())
                db.commit()
            finally:
                if driver is not None:
                    driver.disconnect()
    except Exception as exc:
        if target is not None:
            try:
                target.status = "failed"
                target.message = str(exc)
                target.finished_at = utcnow()
                if isinstance(exc, DriverError):
                    detail = f"执行失败：{exc}"
                else:
                    detail = "执行异常：\n" + traceback.format_exc()
                if target.log_path:
                    append_log(target.log_path, detail)
                else:
                    target.log = _limit(detail, runtime.log_max_chars)
                db.commit()
            except Exception:
                db.rollback()
    finally:
        if target is not None:
            try:
                if target.log_path:
                    append_log(
                        target.log_path,
                        f"执行结束，状态: {target.status}",
                    )
                refresh_task_counts(db, target.task_id)
            except Exception:
                db.rollback()
        db.close()


def run_batch_deploy(task_id: int) -> None:
    db = SessionLocal()
    try:
        task = db.get(BatchDeployTask, task_id)
        if task is None or task.status == "cancelled":
            return
        if task.status != "running":
            task.status = "running"
            task.started_at = task.started_at or utcnow()
            db.commit()

        target_ids = [
            row[0]
            for row in db.query(BatchDeployTarget.id)
            .filter(
                BatchDeployTarget.task_id == task_id,
                BatchDeployTarget.status == "pending",
            )
            .all()
        ]
        if not target_ids:
            refresh_task_counts(db, task_id)
            return

        concurrency = max(1, task.max_concurrency)
        with ThreadPoolExecutor(
            max_workers=concurrency, thread_name_prefix="batch-deploy-" + str(task_id)
        ) as pool:
            futures = [pool.submit(execute_target, tid) for tid in target_ids]
            for future in as_completed(futures):
                try:
                    future.result()
                except Exception:
                    pass
        refresh_task_counts(db, task_id)
    finally:
        db.close()


def cancel_task(db: Session, task: BatchDeployTask) -> BatchDeployTask:
    if task.status in ("success", "failed", "partial", "cancelled"):
        return task
    task.status = "cancelled"
    task.message = "任务已被手动取消"
    task.finished_at = utcnow()
    db.query(BatchDeployTarget).filter(
        BatchDeployTarget.task_id == task.id, BatchDeployTarget.status == "pending"
    ).update(
        {"status": "skipped", "message": "任务已取消", "finished_at": utcnow()},
        synchronize_session=False,
    )
    db.commit()
    db.refresh(task)
    return task


def retry_failed(db: Session, task: BatchDeployTask) -> BatchDeployTask:
    if task.status in ("pending", "running"):
        raise ValueError("任务尚在执行中，无法重试")
    targets = (
        db.query(BatchDeployTarget)
        .filter(
            BatchDeployTarget.task_id == task.id,
            BatchDeployTarget.status.in_(["failed", "skipped"]),
        )
        .all()
    )
    if not targets:
        raise ValueError("没有失败或跳过的设备需要重试")
    for target in targets:
        target.status = "pending"
        target.message = ""
        target.log = ""
        target.rendered_config = ""
        target.log_path = ""
        target.backup_id = None
        target.started_at = None
        target.finished_at = None
    task.status = "pending"
    task.message = ""
    task.started_at = None
    task.finished_at = None
    task.succeeded = 0
    task.failed = 0
    task.skipped = 0
    db.commit()
    db.refresh(task)
    return task
