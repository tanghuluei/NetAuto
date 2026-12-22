import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.db import SessionLocal
from app.core.log_setup import append_log, append_raw_log, task_log_relpath, write_log
from app.drivers import DriverError
from app.models import BatchDeployTarget, BatchDeployTask, Device
from app.models.base import utcnow
from app.services.backup_service import store_backup
from app.services.concurrency import clamp_task_concurrency, global_concurrency_slot
from app.services.device_service import _safe_disconnect, open_driver, run_commands
from app.services.locks import endpoint_lock
from app.services.settings_service import get_runtime_settings
from app.services.task_heartbeat import TaskHeartbeat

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
        max_concurrency=clamp_task_concurrency(payload.max_concurrency),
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
                device_ip=device.host,
                status="pending",
            )
        )
    db.commit()
    db.refresh(task)
    return task


def refresh_task_counts(db: Session, task_id: int, commit: bool = True) -> None:
    """按目标状态聚合刷新任务计数与终态。

    使用聚合查询 + 单条条件更新，避免多线程各自读取整行后提交相互覆盖；
    任务已取消时不会把状态改回成功/失败。
    commit=False 供僵尸回收由调用方统一提交本类型回收结果。
    """
    rows = (
        db.query(BatchDeployTarget.status, func.count(BatchDeployTarget.id))
        .filter(BatchDeployTarget.task_id == task_id)
        .group_by(BatchDeployTarget.status)
        .all()
    )
    if not rows:
        return
    counts = {status: int(count or 0) for status, count in rows}
    succeeded = counts.get("success", 0)
    failed = counts.get("failed", 0)
    skipped = counts.get("skipped", 0)
    pending = counts.get("pending", 0)
    running = counts.get("running", 0)

    values: dict = {
        "succeeded": succeeded,
        "failed": failed,
        "skipped": skipped,
        "total": sum(counts.values()),
    }
    completed = pending == 0 and running == 0
    if completed:
        if failed > 0 and succeeded > 0:
            new_status = "partial"
        elif failed > 0:
            new_status = "failed"
        elif succeeded > 0:
            new_status = "success"
        else:
            new_status = "failed"
        values["status"] = new_status
        values["finished_at"] = func.coalesce(BatchDeployTask.finished_at, utcnow())

    query = db.query(BatchDeployTask).filter(BatchDeployTask.id == task_id)
    if completed:
        # 已取消任务保持 cancelled，不回写终态与完成时间
        query = query.filter(BatchDeployTask.status != "cancelled")
    query.update(values, synchronize_session=False)
    if commit:
        db.commit()


def execute_target(target_id: int) -> None:
    db = SessionLocal()
    runtime = get_runtime_settings(db)
    target: BatchDeployTarget | None = None
    claimed = False
    driver = None
    heartbeat: TaskHeartbeat | None = None
    try:
        target = db.get(BatchDeployTarget, target_id)
        if target is None:
            return
        task = db.get(BatchDeployTask, target.task_id)
        if task is None:
            # 任务已删除而目标仍存在时直接标记失败，避免目标长期停留在 pending
            db.query(BatchDeployTarget).filter(
                BatchDeployTarget.id == target_id,
                BatchDeployTarget.status == "pending",
            ).update(
                {"status": "failed", "message": "下发任务不存在或已删除", "finished_at": utcnow()},
                synchronize_session=False,
            )
            db.commit()
            return
        if task.status == "cancelled":
            # 原子跳过 pending 目标，避免被并发执行者继续下发
            db.query(BatchDeployTarget).filter(
                BatchDeployTarget.id == target_id,
                BatchDeployTarget.status == "pending",
            ).update(
                {"status": "skipped", "message": "任务已取消"},
                synchronize_session=False,
            )
            db.commit()
            return

        device = db.get(Device, target.device_id)
        if device is None:
            raise DriverError("目标设备不存在或已被删除")

        # 任务日志统一归档到 logs/task/batch_deploy/<任务时间>/task_<id>/target_<id>.log：
        # 优先使用任务开始时间，尚未写入时（任务刚抢占或旧数据缺失）回退当前时间
        log_path = task_log_relpath(task.id, target.id, task.started_at or utcnow())
        # 原子抢占目标：仅 pending -> running 成功的一方允许访问设备，防止重复派发并发下发
        claimed = (
            db.query(BatchDeployTarget)
            .filter(
                BatchDeployTarget.id == target_id,
                BatchDeployTarget.status == "pending",
            )
            .update(
                {
                    BatchDeployTarget.status: "running",
                    BatchDeployTarget.started_at: utcnow(),
                    BatchDeployTarget.log: "",
                    BatchDeployTarget.log_path: log_path,
                },
                synchronize_session=False,
            )
            == 1
        )
        db.commit()
        if not claimed:
            return
        db.refresh(target)
        heartbeat = TaskHeartbeat(BatchDeployTarget, target_id)
        heartbeat.start()
        # 执行日志只保留执行过程（不再写任务 / 设备 / 开始时间等头部信息）
        write_log(log_path, "", append=False)

        rendered = task.raw_config or ""
        backup_before_deploy = bool(task.backup_before_deploy)
        stop_on_error = bool(task.stop_on_error)
        created_by = task.created_by
        stop_notice = False
        final_status = "failed"
        final_message = ""
        backup_id = target.backup_id

        try:
            # 仅在设备网络操作期间持有设备锁，数据库更新与日志收尾放在锁外
            with endpoint_lock(device.host, device.port):
                driver = open_driver(device)
                driver.connect()
                append_log(log_path, f"已连接设备 {device.host}:{device.port}")

                # 按任务开关在下发前保存现网配置；不再生成配置差异对比
                if backup_before_deploy:
                    try:
                        current = driver.get_config()
                    except Exception as exc:
                        current = ""
                        append_log(
                            log_path,
                            f"读取当前配置失败，跳过下发前备份：{exc}",
                        )
                    if current:
                        backup = store_backup(
                            db, device, current, "pre_deploy", created_by
                        )
                        backup_id = backup.id
                        append_log(log_path, f"已创建下发前备份 #{backup.id}")

                # 与设备管理「执行命令」保持同一逻辑：逐行原样下发并检测报错/超时
                commands = [
                    line.rstrip()
                    for line in rendered.splitlines()
                    if line.strip() and not line.strip().startswith(("!", "#"))
                ]
                if not commands:
                    append_log(log_path, "没有可下发的配置行")
                    final_status = "success"
                    final_message = "没有可下发的配置行"
                else:
                    append_log(
                        log_path,
                        f"开始下发配置，共 {len(commands)} 条命令",
                    )

                    def _log_command(_index, _total, command, output):
                        # 下发命令带时间戳并供前端高亮；设备回显原样写入，不添加时间戳
                        append_log(log_path, f"> {command}")
                        append_raw_log(
                            log_path,
                            f"{(output or '').strip() or '(无输出)'}\n",
                        )

                    _, failures = run_commands(
                        driver,
                        commands,
                        stop_on_error=stop_on_error,
                        on_output=_log_command,
                    )
                    if failures:
                        first = failures[0]
                        if stop_on_error:
                            message = (
                                f"第 {first['index']}/{first['total']} 条命令报错或超时"
                                f"（{first['error']}），错误命令：{first['command']}"
                            )
                        else:
                            message = (
                                f"共 {len(failures)} 条命令报错或超时，首个错误"
                                f"（第 {first['index']}/{first['total']} 条）："
                                f"{first['command']}（{first['error']}）"
                            )
                        final_status = "failed"
                        final_message = message
                        # 仅开启失败即停且确实因命令报错停止时，结束日志追加说明
                        stop_notice = bool(stop_on_error)
                        append_log(log_path, f"执行失败：{message}")
                    else:
                        final_status = "success"
                        final_message = "下发成功"
                        append_log(log_path, "下发完成")
        except DriverError as exc:
            final_status = "failed"
            final_message = str(exc)
            append_log(log_path, f"执行失败：{exc}")
        except Exception as exc:
            final_status = "failed"
            final_message = str(exc)
            append_log(log_path, "执行异常：\n" + traceback.format_exc())

        values: dict = {
            "status": final_status,
            "message": final_message,
            "finished_at": utcnow(),
        }
        if backup_id:
            values["backup_id"] = backup_id
        db.query(BatchDeployTarget).filter(
            BatchDeployTarget.id == target_id
        ).update(values, synchronize_session=False)
        db.commit()
        target = db.get(BatchDeployTarget, target_id)
        if target is not None:
            db.refresh(target)
    except Exception as exc:
        if target is not None and claimed:
            try:
                detail = (
                    f"执行失败：{exc}"
                    if isinstance(exc, DriverError)
                    else "执行异常：\n" + traceback.format_exc()
                )
                log_path = target.log_path
                if log_path:
                    append_log(log_path, detail)
                values = {
                    "status": "failed",
                    "message": str(exc),
                    "finished_at": utcnow(),
                }
                if not log_path:
                    values["log"] = _limit(detail, runtime.log_max_chars)
                db.query(BatchDeployTarget).filter(
                    BatchDeployTarget.id == target_id
                ).update(values, synchronize_session=False)
                db.commit()
            except Exception:
                db.rollback()
        elif target is not None:
            # 未成功抢占（设备不存在等前置失败）时也要落库失败状态，避免目标卡在 pending
            try:
                db.query(BatchDeployTarget).filter(
                    BatchDeployTarget.id == target_id,
                    BatchDeployTarget.status == "pending",
                ).update(
                    {
                        "status": "failed",
                        "message": str(exc),
                        "finished_at": utcnow(),
                    },
                    synchronize_session=False,
                )
                db.commit()
            except Exception:
                db.rollback()
    finally:
        if heartbeat is not None:
            heartbeat.stop()
        # 断开连接异常不影响下发结果
        _safe_disconnect(driver)
        if target is not None:
            try:
                if claimed and target.log_path and target.status in ("success", "failed"):
                    end_line = f"执行结束，状态: {target.status}"
                    if stop_notice:
                        end_line += "。由于开启了失败即停，后续命令不会执行。"
                    append_log(target.log_path, end_line)
                refresh_task_counts(db, target.task_id)
            except Exception:
                db.rollback()
        db.close()


def _execute_target_with_global_slot(target_id: int) -> None:
    """在进程内全局并发槽位内执行单个下发目标，异常仍由 execute_target 内部记录。"""
    with global_concurrency_slot():
        execute_target(target_id)


def run_batch_deploy(task_id: int) -> None:
    db = SessionLocal()
    heartbeat: TaskHeartbeat | None = None
    try:
        task = db.get(BatchDeployTask, task_id)
        if task is None:
            return
        # 原子抢占任务：pending/queued -> running；重复派发不会重置任务状态与开始时间
        claimed = (
            db.query(BatchDeployTask)
            .filter(
                BatchDeployTask.id == task_id,
                BatchDeployTask.status.in_(("pending", "queued")),
            )
            .update(
                {
                    BatchDeployTask.status: "running",
                    BatchDeployTask.started_at: func.coalesce(
                        BatchDeployTask.started_at, utcnow()
                    ),
                },
                synchronize_session=False,
            )
            == 1
        )
        db.commit()
        db.refresh(task)
        if not claimed:
            # 非 pending/queued 的任务（运行中/已完成/失败/已取消）不重复执行
            return
        heartbeat = TaskHeartbeat(BatchDeployTask, task_id)
        heartbeat.start()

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

        concurrency = clamp_task_concurrency(task.max_concurrency)
        with ThreadPoolExecutor(
            max_workers=min(concurrency, len(target_ids)),
            thread_name_prefix="batch-deploy-" + str(task_id),
        ) as pool:
            futures = [
                pool.submit(_execute_target_with_global_slot, tid) for tid in target_ids
            ]
            for future in as_completed(futures):
                try:
                    future.result()
                except Exception:
                    # 记录未被 future 内部捕获的异常，不再静默 pass
                    import logging

                    logging.getLogger(__name__).exception(
                        "批量下发目标线程异常: task=%s", task_id
                    )
        refresh_task_counts(db, task_id)
    finally:
        if heartbeat is not None:
            heartbeat.stop()
        db.close()
