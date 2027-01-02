import io
import json
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

from sqlalchemy import func, update

from app.core.db import SessionLocal
from app.core.log_setup import (
    append_log,
    collector_log_relpath,
    write_log,
)
from app.core.timeutil import now_local
from app.models import (
    CollectionTask,
    Collector,
    CollectorRun,
    CollectorVariant,
    Device,
)
from app.models.base import utcnow
from app.services.concurrency import clamp_task_concurrency, global_concurrency_slot
from app.services.device_service import open_driver
from app.services.locks import endpoint_lock
from app.services.task_heartbeat import TaskHeartbeat

# 采集并发控制：单任务并发上限 32，进程内所有业务共享全局并发槽位（总上限 64）
# 正则解析器单次匹配输出长度上限与正则长度上限，降低恶意/异常规则触发 ReDoS 的风险
REGEX_PARSE_MAX_LENGTH = 2_000_000
REGEX_PATTERN_MAX_LENGTH = 4096


def _extract_json(text: str) -> Any:
    text = text.strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    for left, right in (("{", "}"), ("[", "]")):
        start = text.find(left)
        end = text.rfind(right)
        if start != -1 and end > start:
            try:
                return json.loads(text[start : end + 1])
            except json.JSONDecodeError:
                continue
    raise ValueError("设备输出不是合法 JSON")


def parse_output(raw: str, spec: dict) -> Any:
    parser = (spec.get("parser") or "raw").lower()
    if parser == "raw":
        return raw
    if parser == "json":
        return _extract_json(raw)
    if parser == "regex":
        pattern = spec.get("pattern") or ""
        if not pattern:
            raise ValueError("regex 解析器必须提供 pattern")
        if len(pattern) > REGEX_PATTERN_MAX_LENGTH:
            raise ValueError(f"regex pattern 长度超过上限 {REGEX_PATTERN_MAX_LENGTH}")
        if len(raw) > REGEX_PARSE_MAX_LENGTH:
            raise ValueError(f"输出长度超过正则解析上限 {REGEX_PARSE_MAX_LENGTH}")
        regex = re.compile(pattern, re.MULTILINE)
        rows: list[Any] = []
        for match in regex.finditer(raw):
            if match.groupdict():
                rows.append(match.groupdict())
            elif len(match.groups()) > 1:
                rows.append(list(match.groups()))
            elif match.groups():
                rows.append(match.group(1))
            else:
                rows.append(match.group(0))
        return rows
    if parser == "textfsm":
        try:
            import textfsm
        except ImportError as exc:  # pragma: no cover
            raise ValueError("服务端未安装 textfsm，请先 pip install textfsm") from exc
        template_text = spec.get("textfsm_template") or ""
        if not template_text.strip():
            raise ValueError("textfsm 解析器必须提供 textfsm_template")
        parser_obj = textfsm.TextFSM(io.StringIO(template_text))
        parsed = parser_obj.ParseText(raw)
        headers = parser_obj.header
        # 按表头中文映射输出字段名；未配置映射或中文名为空时保留原英文字段
        header_cn = spec.get("textfsm_header_cn") or {}
        if not isinstance(header_cn, dict):
            header_cn = {}
        rows: list[dict[str, Any]] = []
        for row in parsed:
            item: dict[str, Any] = {}
            for header, value in zip(headers, row):
                label = str(header_cn.get(header) or "").strip() or header
                item[label] = value
            rows.append(item)
        return rows
    raise ValueError(f"未知的解析器类型: {parser}")


def execute_run(run_id: int) -> None:
    db = SessionLocal()
    run: CollectorRun | None = None
    driver = None
    heartbeat: TaskHeartbeat | None = None
    try:
        run = db.get(CollectorRun, run_id)
        if run is None:
            return
        collector = db.get(Collector, run.collector_id)
        device = db.get(Device, run.device_id)
        if collector is None or device is None:
            raise ValueError("采集模板或目标设备已被删除")
        # 采集日志统一归档到 logs/task/collector/<采集开始时间>/collector_<id>/run_<id>.log
        started_at = utcnow()
        log_path = collector_log_relpath(collector.id, run.id, started_at)
        # 原子抢占：只有 pending 记录能被成功置为 running，Celery 重投/重复派发时只有一方执行
        claimed = (
            db.query(CollectorRun)
            .filter(CollectorRun.id == run_id, CollectorRun.status == "pending")
            .update(
                {
                    CollectorRun.status: "running",
                    CollectorRun.started_at: started_at,
                    CollectorRun.log_path: log_path,
                },
                synchronize_session=False,
            )
        )
        if claimed != 1:
            db.rollback()
            return
        db.commit()
        db.refresh(run)
        heartbeat = TaskHeartbeat(CollectorRun, run_id)
        heartbeat.start()
        run.log_path = log_path
        write_log(
            run.log_path,
            (
                f"采集模板: {collector.name} (#{collector.id})\n"
                f"设备: {run.device_name} (#{run.device_id})\n"
                f"开始时间: {now_local().isoformat(sep=' ', timespec='seconds')}\n"
                f"{'-' * 60}\n"
            ),
            append=False,
        )
        db.commit()

        # 设备级网络操作统一持有设备锁，避免与下发/备份/配置检查并发访问同一设备
        with endpoint_lock(device.host, device.port):
            driver = open_driver(device)
            driver.connect()
            append_log(run.log_path, f"已连接设备 {device.host}:{device.port}")

            outputs: list[dict] = []
            variant = (
                db.query(CollectorVariant)
                .filter(
                    CollectorVariant.collector_id == collector.id,
                    CollectorVariant.vendor == (device.vendor or ""),
                )
                .first()
            )
            if variant is None:
                configured = [
                    row[0]
                    for row in db.query(CollectorVariant.vendor)
                    .filter(CollectorVariant.collector_id == collector.id)
                    .all()
                ]
                raise ValueError(
                    f"采集模板「{collector.name}」未配置厂商 {device.vendor or '(空)'} 的命令，"
                    f"当前已配置厂商: {', '.join(configured) if configured else '无'}"
                )
            append_log(
                run.log_path,
                f"匹配厂商: {variant.vendor}（设备厂商 {device.vendor}）",
            )
            command = (variant.command or "").strip()
            if command:
                raw = driver.send_command(command)
                spec = {
                    "name": collector.name,
                    "command": command,
                    "parser": "textfsm"
                    if (variant.textfsm_template or "").strip()
                    else "raw",
                    "textfsm_template": variant.textfsm_template or "",
                    "textfsm_header_cn": variant.textfsm_header_cn or {},
                }
                try:
                    parsed = parse_output(raw, spec)
                    error = ""
                except Exception as exc:
                    parsed = None
                    error = str(exc)
                outputs.append(
                    {
                        "name": collector.name,
                        "command": command,
                        "parser": spec["parser"],
                        "parsed": parsed,
                        "error": error,
                    }
                )
                append_log(run.log_path, f"执行命令: {command}")
                write_log(run.log_path, "\n### " + command + "\n" + raw + "\n", append=True)
                if error:
                    append_log(run.log_path, f"解析失败: {error}")

        run.status = "success"
        run.result = {"outputs": outputs}
        run.raw = ""
        run.finished_at = utcnow()
        append_log(run.log_path, f"采集完成，共执行 {len(outputs)} 条命令")
        db.commit()
    except Exception as exc:
        if run is not None:
            run.status = "failed"
            run.error = str(exc)
            run.finished_at = utcnow()
            if run.log_path:
                append_log(run.log_path, "采集失败: " + str(exc))
            try:
                db.commit()
            except Exception:
                db.rollback()
    finally:
        if heartbeat is not None:
            heartbeat.stop()
        if driver is not None:
            # 断开连接异常不影响任务结果
            try:
                driver.disconnect()
            except Exception:
                pass
        if run is not None and getattr(run, "collection_task_id", None):
            try:
                refresh_collection_task_status(db, run.collection_task_id)
            except Exception:
                db.rollback()
        db.close()


def refresh_collection_task_status(
    db, task_id: int | None, commit: bool = True
) -> None:
    """根据该任务下全部运行记录刷新 CollectionTask 状态（计数）。

    使用单条 SQL 聚合 + 条件更新（WHERE status != 'cancelled'），
    避免多线程各自读整行后回写互相覆盖、取消状态被回滚。
    commit=False 供僵尸回收由调用方统一提交本类型回收结果。
    """
    if not task_id:
        return
    rows = (
        db.query(CollectorRun.status, func.count(CollectorRun.id))
        .filter(CollectorRun.collection_task_id == task_id)
        .group_by(CollectorRun.status)
        .all()
    )
    if not rows:
        return
    counts = {status: int(count or 0) for status, count in rows}
    if counts.get("pending", 0) or counts.get("running", 0) or counts.get("queued", 0):
        new_status = "running"
    elif counts.get("success", 0) == sum(counts.values()):
        new_status = "success"
    elif counts.get("success", 0) > 0:
        new_status = "partial"
    else:
        new_status = "failed"
    values: dict = {"status": new_status}
    if new_status in ("success", "partial", "failed"):
        values["finished_at"] = func.coalesce(CollectionTask.finished_at, utcnow())
    query = db.query(CollectionTask).filter(CollectionTask.id == task_id)
    if new_status != "running":
        # 已取消的任务不允许被子任务完成结果改回成功/失败/部分成功
        query = query.filter(CollectionTask.status != "cancelled")
    query.update(values, synchronize_session=False)
    if commit:
        db.commit()


def _run_with_global_slot(run_id: int) -> None:
    """在进程内全局并发槽位内执行单个采集运行，单个运行异常不影响其他运行。"""
    with global_concurrency_slot():
        try:
            execute_run(run_id)
        except Exception:
            pass


def execute_runs(run_ids: list[int], concurrency: int | None = None) -> None:
    """执行一批采集运行：集合任务按任务并发数，定时任务等无集合任务的运行按传入并发数。"""
    if not run_ids:
        return
    groups: dict[int | None, list[int]] = {}
    task_concurrency: dict[int, int] = {}
    # 无 collection_task_id 的运行（如定时巡检 / 手工批量采集）使用的并发数
    fallback_concurrency = (
        clamp_task_concurrency(concurrency, default=1) if concurrency is not None else 1
    )
    dbs = SessionLocal()
    try:
        rows = (
            dbs.query(CollectorRun.id, CollectorRun.collection_task_id)
            .filter(CollectorRun.id.in_(run_ids))
            .all()
        )
        for run_id, task_id in rows:
            groups.setdefault(task_id, []).append(run_id)
        for task_id in groups:
            if not task_id:
                continue
            task = dbs.get(CollectionTask, task_id)
            if task is None:
                continue
            task_concurrency[task_id] = clamp_task_concurrency(
                getattr(task, "max_concurrency", None)
            )
    finally:
        dbs.close()

    task_ids = {tid for tid in groups if tid}
    for task_id, ids in groups.items():
        raw_concurrency = (
            task_concurrency.get(task_id, 1) if task_id else fallback_concurrency
        )
        workers = min(raw_concurrency, len(ids))
        # 集合任务状态为 running 时整组执行期间保持心跳，避免长批次任务被僵尸回收
        task_heartbeat = TaskHeartbeat(CollectionTask, task_id) if task_id else None
        if task_heartbeat is not None:
            task_heartbeat.start()
        try:
            if workers <= 1:
                for run_id in ids:
                    _run_with_global_slot(run_id)
                continue
            with ThreadPoolExecutor(
                max_workers=workers, thread_name_prefix="collect-" + str(task_id)
            ) as pool:
                futures = [pool.submit(_run_with_global_slot, run_id) for run_id in ids]
                for future in as_completed(futures):
                    try:
                        future.result()
                    except Exception:
                        continue
        finally:
            if task_heartbeat is not None:
                task_heartbeat.stop()
    db = SessionLocal()
    try:
        for tid in task_ids:
            try:
                refresh_collection_task_status(db, tid)
            except Exception:
                db.rollback()
    finally:
        db.close()


def create_runs(
    db,
    collector: Collector,
    device_ids: list[int],
    username: str = "",
    collection_task_id: int | None = None,
) -> list[CollectorRun]:
    query = db.query(Device)
    if device_ids:
        query = query.filter(Device.id.in_(device_ids))
    devices = query.order_by(Device.id).all()
    vendor_set = {
        row[0]
        for row in db.query(CollectorVariant.vendor)
        .filter(CollectorVariant.collector_id == collector.id)
        .all()
    }
    runs: list[CollectorRun] = []
    for device in devices:
        if vendor_set and (device.vendor or "") not in vendor_set:
            continue
        run = CollectorRun(
            collection_task_id=collection_task_id,
            collector_id=collector.id,
            collector_name=collector.name,
            device_id=device.id,
            device_name=device.name,
            status="pending",
            created_by=username,
        )
        db.add(run)
        runs.append(run)
    db.commit()
    for run in runs:
        db.refresh(run)
    return runs
