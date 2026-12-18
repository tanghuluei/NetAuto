import io
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.api.serializers import collection_task_dict, collector_dict, run_dict
from app.core.db import get_db
from app.core.deps import get_current_user, get_or_404, require_admin
from app.core.log_setup import read_log
from app.core.system_log import write_system_log
from app.core.timeutil import now_local
from app.drivers import VENDORS
from app.models import (
    CollectionTask,
    Collector,
    CollectorRun,
    CollectorVariant,
    Device,
    User,
)
from app.models.base import utcnow
from app.schemas import (
    CollectorBatchRunIn,
    CollectionTaskIn,
    CollectorIn,
    CollectorRunIn,
    CollectorUpdate,
    HeaderMappingIn,
    TextFSMValidateIn,
)
from app.services.collector_service import create_runs
from app.services.task_runner import dispatch_collector_runs

router = APIRouter(prefix="/collectors", tags=["网络自动化-信息采集"])


def _get_collector(db: Session, collector_id: int) -> Collector:
    collector = db.get(Collector, collector_id)
    if collector is None:
        raise HTTPException(status_code=404, detail="采集模板不存在")
    return collector


def _extract_textfsm_headers(text: str) -> list[str]:
    """解析 TextFSM 模板并返回表头字段；模板需非空且至少包含一条解析规则。"""
    if not (text or "").strip():
        raise HTTPException(status_code=400, detail="TextFSM 模板不能为空")
    import textfsm

    try:
        parser = textfsm.TextFSM(io.StringIO(text))
        # TextFSM 解析器允许只有 Value/State 而没有任何规则的模板，但此类模板无法解析出结果，按无效模板处理
        if not any(parser.states.values()):
            raise ValueError("模板未定义任何解析规则")
        headers = list(parser.header or [])
        parser.Reset()
        return headers
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"TextFSM 模板无效: {exc}") from exc


def _validate_textfsm_template(text: str) -> list[str]:
    """校验 TextFSM 模板非空且语法合法；校验不通过无法保存。"""
    return _extract_textfsm_headers(text)


def _normalize_header_cn(raw_mapping, headers: list[str]) -> dict[str, str]:
    """仅保留当前 TextFSM 模板实际存在的表头字段，中文名去空白并忽略空值。"""
    if not isinstance(raw_mapping, dict):
        return {}
    header_cn: dict[str, str] = {}
    for header in headers:
        value = raw_mapping.get(header)
        if value is None:
            continue
        label = str(value).strip()
        if label:
            header_cn[header] = label
    return header_cn


def _merge_header_mapping(db: Session) -> dict:
    """汇总所有采集模板变体的 TextFSM 表头字段与已保存的中文映射。"""
    variants = db.query(CollectorVariant).order_by(CollectorVariant.id).all()
    headers: list[str] = []
    seen: set[str] = set()
    saved: dict[str, str] = {}
    for variant in variants:
        template = (variant.textfsm_template or "").strip()
        if template:
            try:
                variant_headers = _extract_textfsm_headers(template)
            except HTTPException:
                variant_headers = []
            for header in variant_headers:
                if header not in seen:
                    seen.add(header)
                    headers.append(header)
        for key, value in (variant.textfsm_header_cn or {}).items():
            label = str(value or "").strip()
            if label and str(key) not in saved:
                saved[str(key)] = label
    return {
        "headers": headers,
        "textfsm_header_cn": {h: saved[h] for h in headers if h in saved},
    }


def _apply_variants(
    db: Session, collector: Collector, variants: list, request: Request
) -> None:
    seen: set[str] = set()
    for item in variants:
        vendor = (item.vendor or "").strip()
        if not vendor:
            raise HTTPException(status_code=400, detail="厂商不能为空")
        if vendor not in VENDORS:
            raise HTTPException(status_code=400, detail=f"不支持的厂商类型: {vendor}")
        if vendor in seen:
            raise HTTPException(status_code=400, detail=f"厂商 {vendor} 重复配置")
        seen.add(vendor)
    collector.variants.clear()
    db.flush()
    for item in variants:
        template = (item.textfsm_template or "").strip()
        # 采集命令与 TextFSM 均为必填项，空模板不允许保存
        headers = _validate_textfsm_template(template)
        # 表头中文映射随 TextFSM 表头字段自动对应，只保留当前模板中存在的字段
        header_cn = _normalize_header_cn(
            getattr(item, "textfsm_header_cn", None) or {}, headers
        )
        collector.variants.append(
            CollectorVariant(
                vendor=item.vendor.strip(),
                command=item.command or "",
                textfsm_template=item.textfsm_template or "",
                textfsm_header_cn=header_cn,
            )
        )


@router.get("")
def list_collectors(
    _: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    items = db.query(Collector).order_by(Collector.id.desc()).all()
    return {"items": [collector_dict(c) for c in items], "total": len(items)}


@router.get("/vendors")
def list_vendors(_: User = Depends(get_current_user)):
    return {"items": sorted(VENDORS.keys())}


@router.post("/validate-textfsm")
def validate_textfsm(
    payload: TextFSMValidateIn,
    _: User = Depends(require_admin),
):
    """保存前校验 TextFSM 模板非空与语法，前端据此在对应文本域内联报错。"""
    template = (payload.textfsm_template or "").strip()
    _validate_textfsm_template(template)
    return {"valid": True}


@router.post("/extract-textfsm-headers")
def extract_textfsm_headers(
    payload: TextFSMValidateIn,
    _: User = Depends(require_admin),
):
    """解析 TextFSM 模板并返回表头字段列表，前端据此生成中英映射表单。"""
    template = (payload.textfsm_template or "").strip()
    if not template:
        return {"headers": []}
    return {"headers": _validate_textfsm_template(template)}


@router.get("/header-mapping")
def get_collector_header_mapping(
    _: User = Depends(require_admin), db: Session = Depends(get_db)
):
    """读取所有采集模板的 TextFSM 表头字段及已配置的中文映射。"""
    return _merge_header_mapping(db)


@router.put("/header-mapping")
def update_collector_header_mapping(
    payload: HeaderMappingIn,
    request: Request,
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """保存全局中英映射，并同步写入所有包含对应表头字段的厂商变体。"""
    mapping = {
        str(key): str(value).strip()
        for key, value in (payload.textfsm_header_cn or {}).items()
        if value is not None and str(value).strip()
    }
    for variant in db.query(CollectorVariant).all():
        try:
            headers = _extract_textfsm_headers(variant.textfsm_template or "")
        except HTTPException:
            headers = []
        variant.textfsm_header_cn = {
            header: mapping[header] for header in headers if header in mapping
        }
    db.commit()
    write_system_log(
        user,
        "collector.header_mapping",
        "collector",
        {"count": len(mapping)},
        request,
    )
    return _merge_header_mapping(db)


@router.post("")
def create_collector(
    payload: CollectorIn,
    request: Request,
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    if db.query(Collector).filter(Collector.name == payload.name).first():
        raise HTTPException(status_code=409, detail="采集模板名称已存在")
    if not payload.variants:
        raise HTTPException(status_code=400, detail="请至少配置一个厂商的命令")
    collector = Collector(name=payload.name, description=payload.description)
    db.add(collector)
    db.flush()
    _apply_variants(db, collector, payload.variants, request)
    db.commit()
    db.refresh(collector)
    write_system_log(
        user, "collector.create", "collector", {"name": collector.name}, request
    )
    return collector_dict(collector)


@router.put("/{collector_id}")
def update_collector(
    collector_id: int,
    payload: CollectorUpdate,
    request: Request,
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    collector = _get_collector(db, collector_id)
    if payload.name is not None and payload.name != collector.name:
        if db.query(Collector).filter(Collector.name == payload.name).first():
            raise HTTPException(status_code=409, detail="采集模板名称已存在")
        collector.name = payload.name
    if payload.description is not None:
        collector.description = payload.description
    if payload.variants is not None:
        if not payload.variants:
            raise HTTPException(status_code=400, detail="请至少配置一个厂商的命令")
        _apply_variants(db, collector, payload.variants, request)
    db.commit()
    db.refresh(collector)
    write_system_log(user, "collector.update", "collector", {}, request)
    return collector_dict(collector)


@router.delete("/{collector_id}")
def delete_collector(
    collector_id: int,
    request: Request,
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    collector = _get_collector(db, collector_id)
    name = collector.name
    db.delete(collector)
    db.commit()
    write_system_log(user, "collector.delete", "collector", {"name": name}, request)
    return {"ok": True}


@router.post("/run")
def run_collectors_batch(
    payload: CollectorBatchRunIn,
    request: Request,
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """一次选择多个采集模板和目标设备，批量创建采集运行记录。"""
    if not payload.collector_ids:
        raise HTTPException(status_code=400, detail="请至少选择一个采集模板")
    if not payload.device_ids:
        raise HTTPException(status_code=400, detail="请至少选择一台目标设备")
    collectors = (
        db.query(Collector)
        .filter(Collector.id.in_(payload.collector_ids))
        .order_by(Collector.id)
        .all()
    )
    if not collectors:
        raise HTTPException(status_code=404, detail="采集模板不存在")
    runs = []
    for collector in collectors:
        runs.extend(create_runs(db, collector, payload.device_ids, user.username))
    if not runs:
        raise HTTPException(status_code=400, detail="没有匹配的目标设备")
    dispatch_collector_runs([r.id for r in runs])
    write_system_log(
        user,
        "collector.run.batch",
        "collector",
        {
            "collector_ids": [c.id for c in collectors],
            "device_ids": payload.device_ids,
            "count": len(runs),
        },
        request,
    )
    return {"run_ids": [r.id for r in runs], "count": len(runs)}


@router.post("/{collector_id}/run")
def run_collector(
    collector_id: int,
    payload: CollectorRunIn,
    request: Request,
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    collector = _get_collector(db, collector_id)
    runs = create_runs(
        db,
        collector,
        payload.device_ids,
        user.username,
    )
    if not runs:
        raise HTTPException(status_code=400, detail="没有匹配的目标设备")
    dispatch_collector_runs([r.id for r in runs])
    write_system_log(
        user,
        "collector.run",
        "collector",
        {"count": len(runs)},
        request,
    )
    return {"run_ids": [r.id for r in runs], "count": len(runs)}


@router.get("/{collector_id}/runs")
def list_runs(
    collector_id: int,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=500),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _get_collector(db, collector_id)
    query = db.query(CollectorRun).filter(CollectorRun.collector_id == collector_id)
    total = query.count()
    runs = (
        query.order_by(CollectorRun.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    return {"items": [run_dict(r, with_result=True) for r in runs], "total": total}


@router.get("/runs")
def list_all_runs(
    collector_id: int | None = None,
    device_id: int | None = None,
    status: str = "",
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=500),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    query = db.query(CollectorRun)
    if collector_id:
        query = query.filter(CollectorRun.collector_id == collector_id)
    if device_id:
        query = query.filter(CollectorRun.device_id == device_id)
    if status:
        query = query.filter(CollectorRun.status == status)
    total = query.count()
    runs = (
        query.order_by(CollectorRun.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    return {"items": [run_dict(r, with_result=True) for r in runs], "total": total}


@router.get("/runs/{run_id}")
def get_run(
    run_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    run = get_or_404(db, CollectorRun, run_id, "采集记录不存在")
    return run_dict(run, with_result=True)


def _get_collection_task(db: Session, task_id: int) -> CollectionTask:
    return get_or_404(db, CollectionTask, task_id, "采集记录不存在")


def _collection_task_stats(db: Session, task_ids: list[int]) -> dict[int, dict[str, int]]:
    """按记录聚合运行数量，供列表展示进度。"""
    if not task_ids:
        return {}
    rows = (
        db.query(
            CollectorRun.collection_task_id,
            CollectorRun.status,
            func.count(CollectorRun.id),
        )
        .filter(CollectorRun.collection_task_id.in_(task_ids))
        .group_by(CollectorRun.collection_task_id, CollectorRun.status)
        .all()
    )
    stats: dict[int, dict[str, int]] = {}
    for task_id, status, count in rows:
        bucket = stats.setdefault(
            int(task_id),
            {"total": 0, "succeeded": 0, "failed": 0, "skipped": 0, "running": 0},
        )
        bucket["total"] += int(count)
        if status == "success":
            bucket["succeeded"] += int(count)
        elif status == "failed":
            bucket["failed"] += int(count)
        elif status == "skipped":
            bucket["skipped"] += int(count)
        elif status in ("running", "queued"):
            bucket["running"] += int(count)
    return stats


def _launch_task(db: Session, task: CollectionTask, username: str) -> list[CollectorRun]:
    collectors = (
        db.query(Collector)
        .filter(Collector.id.in_(task.collector_ids or []))
        .order_by(Collector.id)
        .all()
    )
    runs: list[CollectorRun] = []
    for collector in collectors:
        runs.extend(
            create_runs(
                db,
                collector,
                task.device_ids or [],
                username,
                collection_task_id=task.id,
            )
        )
    return runs


@router.post("/tasks")
def create_collection_task(
    payload: CollectionTaskIn,
    request: Request,
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """创建即执行：直接生成运行记录并开始采集。"""
    if not payload.collector_ids:
        raise HTTPException(status_code=400, detail="请至少选择一个采集模板")
    if not payload.device_ids:
        raise HTTPException(status_code=400, detail="请至少选择一台目标设备")
    collectors = (
        db.query(Collector)
        .filter(Collector.id.in_(payload.collector_ids))
        .order_by(Collector.id)
        .all()
    )
    if len(collectors) != len(set(payload.collector_ids)):
        raise HTTPException(status_code=404, detail="部分采集模板不存在")
    devices = db.query(Device).filter(Device.id.in_(payload.device_ids)).all()
    if len(devices) != len(set(payload.device_ids)):
        raise HTTPException(status_code=404, detail="部分目标设备不存在")
    name = payload.name.strip() or "采集记录 " + "、".join(c.name for c in collectors)
    task = CollectionTask(
        name=name[:128],
        status="running",
        collector_ids=[c.id for c in collectors],
        device_ids=payload.device_ids,
        max_concurrency=payload.max_concurrency,
        created_by=user.username,
        started_at=utcnow(),
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    runs = _launch_task(db, task, user.username)
    if not runs:
        task.status = "failed"
        task.finished_at = utcnow()
        db.commit()
        raise HTTPException(status_code=400, detail="没有匹配的目标设备（请检查设备厂商是否已配置）")
    write_system_log(
        user,
        "collection.create",
        "collection_task",
        {
            "name": task.name,
            "collector_ids": task.collector_ids,
            "device_ids": task.device_ids,
            "count": len(runs),
        },
        request,
    )
    dispatch_collector_runs([r.id for r in runs])
    task_runs = (
        db.query(CollectorRun)
        .filter(CollectorRun.collection_task_id == task.id)
        .order_by(CollectorRun.id.desc())
        .all()
    )
    stats = _collection_task_stats(db, [task.id])
    return collection_task_dict(
        task, runs=task_runs, with_runs=True, stats=stats.get(task.id)
    )


@router.get("/tasks")
def list_collection_tasks(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=500),
    status: str = "",
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    query = db.query(CollectionTask)
    if status:
        query = query.filter(CollectionTask.status == status)
    total = query.count()
    items = (
        query.order_by(CollectionTask.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    stats = _collection_task_stats(db, [t.id for t in items])
    return {
        "items": [collection_task_dict(t, stats=stats.get(t.id)) for t in items],
        "total": total,
    }


@router.get("/tasks/{task_id}")
def get_collection_task(
    task_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    task = _get_collection_task(db, task_id)
    runs = (
        db.query(CollectorRun)
        .filter(CollectorRun.collection_task_id == task_id)
        .order_by(CollectorRun.id.desc())
        .all()
    )
    stats = _collection_task_stats(db, [task.id])
    return collection_task_dict(
        task, runs=runs, with_runs=True, stats=stats.get(task.id)
    )


def _export_rows(db: Session, task: CollectionTask) -> tuple[list[str], list[list]]:
    runs = (
        db.query(CollectorRun)
        .filter(CollectorRun.collection_task_id == task.id)
        .order_by(CollectorRun.id)
        .all()
    )
    devices = {
        d.id: d
        for d in db.query(Device)
        .filter(Device.id.in_([r.device_id for r in runs if r.device_id]))
        .all()
    }
    collector_ids = {r.collector_id for r in runs if r.collector_id}
    header_maps: dict[tuple[int, str], dict] = {}
    if collector_ids:
        for variant in (
            db.query(CollectorVariant)
            .filter(CollectorVariant.collector_id.in_(collector_ids))
            .all()
        ):
            header_maps[(variant.collector_id, variant.vendor or "")] = (
                variant.textfsm_header_cn or {}
            )
    records: list[dict] = []
    field_order: list[str] = []
    for run in runs:
        device = devices.get(run.device_id)
        # 兼容历史采集结果：旧记录以英文字段保存，导出时按当前映射转成中文列名
        header_map = header_maps.get(
            (run.collector_id, getattr(device, "vendor", "") or ""), {}
        )
        outputs = (run.result or {}).get("outputs") or []
        if not outputs:
            records.append(
                {
                    "设备名称": run.device_name,
                    "设备地址": getattr(device, "host", "") or "",
                    "采集模板": run.collector_name,
                    "命令": "",
                    "状态": run.status,
                    "说明": run.error or "",
                }
            )
            continue
        for output in outputs:
            base = {
                "设备名称": run.device_name,
                "设备地址": getattr(device, "host", "") or "",
                "采集模板": run.collector_name,
                "命令": output.get("command") or "",
            }
            parsed = output.get("parsed")
            if isinstance(parsed, list) and parsed and isinstance(parsed[0], dict):
                for item in parsed:
                    row = dict(base)
                    for key, value in item.items():
                        raw_key = str(key)
                        label = raw_key
                        if raw_key in header_map:
                            label = str(header_map.get(raw_key) or "").strip() or raw_key
                        row[label] = value
                        if label not in field_order:
                            field_order.append(label)
                    records.append(row)
            elif isinstance(parsed, list) and parsed:
                for item in parsed:
                    row = dict(base)
                    row["结果"] = item if not isinstance(item, list) else " | ".join(map(str, item))
                    if "结果" not in field_order:
                        field_order.append("结果")
                    records.append(row)
            else:
                row = dict(base)
                row["结果"] = parsed if isinstance(parsed, str) else (output.get("error") or "")
                if "结果" not in field_order:
                    field_order.append("结果")
                records.append(row)
    headers = ["设备名称", "设备地址", "采集模板", "命令", *field_order]
    rows = [[record.get(h, "") for h in headers] for record in records]
    return headers, rows


@router.get("/tasks/{task_id}/export")
def export_collection_task(
    task_id: int,
    request: Request,
    fmt: str = Query("xlsx", alias="format"),
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    task = _get_collection_task(db, task_id)
    headers, rows = _export_rows(db, task)
    stamp = now_local().strftime("%Y%m%d_%H%M%S")
    safe_name = "".join(
        ch if ch.isalnum() or ch in "-_" else "_" for ch in (task.name or "collect")
    )[:40]
    if fmt.lower() == "csv":
        buffer = io.StringIO()
        buffer.write(",".join('"' + str(h).replace('"', '""') + '"' for h in headers) + "\n")
        for row in rows:
            buffer.write(
                ",".join('"' + str(v).replace('"', '""') + '"' for v in row) + "\n"
            )
        content = buffer.getvalue().encode("utf-8-sig")
        media_type = "text/csv; charset=utf-8"
        filename = f"{safe_name}_{stamp}.csv"
    else:
        from openpyxl import Workbook

        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "采集结果"
        sheet.append(headers)
        for row in rows:
            sheet.append(["" if v is None else v for v in row])
        stream = io.BytesIO()
        workbook.save(stream)
        content = stream.getvalue()
        media_type = (
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        )
        filename = f"{safe_name}_{stamp}.xlsx"
    write_system_log(
        user,
        "collection.export",
        "collection_task",
        {"format": fmt, "rows": len(rows)},
        request,
    )
    ascii_fallback = f"collect_{task.id}.{ 'csv' if fmt.lower() == 'csv' else 'xlsx'}"
    disposition = (
        f'attachment; filename="{ascii_fallback}"; '
        f"filename*=UTF-8''{quote(filename)}"
    )
    return Response(
        content=content, media_type=media_type, headers={"Content-Disposition": disposition}
    )


@router.put("/tasks/{task_id}")
def update_collection_task(
    task_id: int,
    payload: CollectionTaskIn,
    request: Request,
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    task = _get_collection_task(db, task_id)
    if task.status in ("running", "queued"):
        raise HTTPException(
            status_code=400,
            detail="任务正在执行中，不允许编辑；请等待执行结束或先取消任务。",
        )
    if not payload.collector_ids:
        raise HTTPException(status_code=400, detail="请至少选择一个采集模板")
    if not payload.device_ids:
        raise HTTPException(status_code=400, detail="请至少选择一台目标设备")
    collectors = (
        db.query(Collector)
        .filter(Collector.id.in_(payload.collector_ids))
        .order_by(Collector.id)
        .all()
    )
    if len(collectors) != len(set(payload.collector_ids)):
        raise HTTPException(status_code=404, detail="部分采集模板不存在")
    devices = db.query(Device).filter(Device.id.in_(payload.device_ids)).all()
    if len(devices) != len(set(payload.device_ids)):
        raise HTTPException(status_code=404, detail="部分目标设备不存在")
    task.name = payload.name.strip() or task.name
    task.collector_ids = [c.id for c in collectors]
    task.device_ids = payload.device_ids
    task.max_concurrency = payload.max_concurrency
    task.status = "running"
    task.started_at = utcnow()
    task.finished_at = None
    db.query(CollectorRun).filter(
        CollectorRun.collection_task_id == task_id
    ).delete(synchronize_session=False)
    db.commit()
    db.refresh(task)
    runs = _launch_task(db, task, user.username)
    write_system_log(
        user,
        "collection.edit",
        "collection_task",
        {"name": task.name, "count": len(runs)},
        request,
    )
    if runs:
        dispatch_collector_runs([r.id for r in runs])
    task_runs = (
        db.query(CollectorRun)
        .filter(CollectorRun.collection_task_id == task_id)
        .order_by(CollectorRun.id.desc())
        .all()
    )
    stats = _collection_task_stats(db, [task.id])
    return collection_task_dict(
        task, runs=task_runs, with_runs=True, stats=stats.get(task.id)
    )


@router.post("/tasks/{task_id}/retry")
def retry_collection_task(
    task_id: int,
    request: Request,
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """重试：把失败记录重置后立即重新执行。"""
    task = _get_collection_task(db, task_id)
    if task.status not in ("failed", "partial", "cancelled"):
        raise HTTPException(status_code=400, detail="只有失败或已取消的记录可以重试")
    db.query(CollectorRun).filter(
        CollectorRun.collection_task_id == task_id
    ).delete(synchronize_session=False)
    task.status = "running"
    task.started_at = utcnow()
    task.finished_at = None
    db.commit()
    db.refresh(task)
    runs = _launch_task(db, task, user.username)
    write_system_log(
        user, "collection.retry", "collection_task", {"name": task.name}, request
    )
    if runs:
        dispatch_collector_runs([r.id for r in runs])
    task_runs = (
        db.query(CollectorRun)
        .filter(CollectorRun.collection_task_id == task_id)
        .order_by(CollectorRun.id.desc())
        .all()
    )
    stats = _collection_task_stats(db, [task.id])
    return collection_task_dict(
        task, runs=task_runs, with_runs=True, stats=stats.get(task.id)
    )


@router.post("/tasks/{task_id}/cancel")
def cancel_collection_task(
    task_id: int,
    request: Request,
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """取消：把未完成的运行记录标记为已取消。"""
    task = _get_collection_task(db, task_id)
    if task.status not in ("pending", "running", "queued"):
        raise HTTPException(status_code=400, detail="只有等待中或采集中记录可以取消")
    runs = (
        db.query(CollectorRun)
        .filter(
            CollectorRun.collection_task_id == task_id,
            CollectorRun.status.in_(("pending", "queued", "running")),
        )
        .all()
    )
    for run in runs:
        run.status = "cancelled"
    task.status = "cancelled"
    db.commit()
    db.refresh(task)
    write_system_log(user, "collection.cancel", "collection_task", {"name": task.name}, request)
    return collection_task_dict(task)


@router.get("/{collector_id}/runs/{run_id}/log")
def download_run_log(
    collector_id: int,
    run_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    run = get_or_404(db, CollectorRun, run_id, "采集记录不存在")
    if run.collector_id != collector_id:
        raise HTTPException(status_code=404, detail="采集记录不存在")
    content = read_log(getattr(run, "log_path", "") or "") or run.raw or ""
    filename = f"collector_{collector_id}_run_{run_id}.log"
    return Response(
        content=content,
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
