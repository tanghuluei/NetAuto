import io
import json
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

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
from app.services.device_service import open_driver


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
    try:
        run = db.get(CollectorRun, run_id)
        if run is None or run.status != "pending":
            return
        collector = db.get(Collector, run.collector_id)
        device = db.get(Device, run.device_id)
        if collector is None or device is None:
            raise ValueError("采集模板或目标设备已被删除")

        run.status = "running"
        run.started_at = utcnow()
        run.log_path = collector_log_relpath(collector.id, run.id)
        write_log(
            run.log_path,
            (
                f"采集模板: {collector.name} (#{collector.id})\n"
                f"设备: {run.device_name} (#{run.device_id})\n"
                f"开始时间: {now_local():%Y-%m-%d %H:%M:%S}\n"
                f"{'-' * 60}\n"
            ),
            append=False,
        )
        db.commit()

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

        run.result = {"outputs": outputs}
        run.raw = ""
        run.status = "success"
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
        if driver is not None:
            driver.disconnect()
        if run is not None and getattr(run, "collection_task_id", None):
            try:
                refresh_collection_task_status(db, run.collection_task_id)
            except Exception:
                db.rollback()
        db.close()


def refresh_collection_task_status(db, task_id: int | None) -> None:
    """根据该任务下全部运行记录刷新 CollectionTask 状态（计数）。"""
    if not task_id:
        return
    runs = (
        db.query(CollectorRun.status)
        .filter(CollectorRun.collection_task_id == task_id)
        .all()
    )
    if not runs:
        return
    statuses = [row[0] for row in runs]
    task = db.get(CollectionTask, task_id)
    if task is None:
        return
    if any(status in ("pending", "running", "queued") for status in statuses):
        new_status = "running"
    elif all(status == "success" for status in statuses):
        new_status = "success"
    elif any(status == "success" for status in statuses):
        new_status = "partial"
    else:
        new_status = "failed"
    if new_status in ("success", "partial", "failed") and task.status != "cancelled":
        task.finished_at = task.finished_at or utcnow()
    if task.status != "cancelled":
        task.status = new_status
    db.commit()


def execute_runs(run_ids: list[int]) -> None:
    if not run_ids:
        return
    groups: dict[int | None, list[int]] = {}
    task_concurrency: dict[int, int] = {}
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
            concurrency = int(getattr(task, "max_concurrency", 20) or 20)
            task_concurrency[task_id] = concurrency
    finally:
        dbs.close()

    task_ids = {tid for tid in groups if tid}
    for task_id, ids in groups.items():
        concurrency = task_concurrency.get(task_id, 1)
        workers = min(max(1, concurrency), len(ids))
        if workers <= 1:
            for run_id in ids:
                try:
                    execute_run(run_id)
                except Exception:
                    continue
            continue
        with ThreadPoolExecutor(
            max_workers=workers, thread_name_prefix="collect-" + str(task_id)
        ) as pool:
            futures = [pool.submit(execute_run, run_id) for run_id in ids]
            for future in as_completed(futures):
                try:
                    future.result()
                except Exception:
                    continue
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
