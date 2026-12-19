from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.deps import require_admin
from app.core.system_log import write_system_log
from app.models import ReportRecord, User
from app.schemas import ReportIn
from app.services.report_service import (
    REPORT_TYPE_LABELS,
    build_report_excel,
    serialize_report,
)
from app.services.task_runner import dispatch_report_generation

router = APIRouter(prefix="/reports", tags=["报表中心"])


@router.get("")
def list_reports(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=500),
    q: str = "",
    report_type: str = "",
    status: str = "",
    _: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    query = db.query(ReportRecord)
    if q:
        query = query.filter(ReportRecord.name.ilike(f"%{q}%"))
    if report_type:
        query = query.filter(ReportRecord.report_type == report_type)
    if status:
        query = query.filter(ReportRecord.status == status)
    total = query.count()
    records = (
        query.order_by(ReportRecord.created_at.desc(), ReportRecord.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    return {"items": [serialize_report(item) for item in records], "total": total}


@router.post("")
def create_report(
    payload: ReportIn,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    "创建报表记录并派发后台生成任务，列表可实时查看生成状态。"
    report_type = payload.report_type
    name = payload.name.strip() or f"{REPORT_TYPE_LABELS.get(report_type, report_type)}"
    record = ReportRecord(
        name=name,
        report_type=report_type,
        status="pending",
        params=payload.params or {},
        summary={},
        content={},
        created_by=admin.username,
    )
    db.add(record)
    db.commit()
    db.refresh(record)
    dispatch_report_generation(record.id)
    write_system_log(
        admin,
        "report.create",
        "report",
        {"id": record.id, "name": record.name, "report_type": report_type},
        request,
    )
    return serialize_report(record)


@router.get("/{report_id}")
def get_report(
    report_id: int,
    _: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    record = db.get(ReportRecord, report_id)
    if record is None:
        raise HTTPException(status_code=404, detail="报表不存在")
    return serialize_report(record, include_content=True)


@router.delete("/{report_id}")
def delete_report(
    report_id: int,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    record = db.get(ReportRecord, report_id)
    if record is None:
        raise HTTPException(status_code=404, detail="报表不存在")
    name = record.name
    db.delete(record)
    db.commit()
    write_system_log(
        admin, "report.delete", "report", {"id": report_id, "name": name}, request
    )
    return {"ok": True}


@router.get("/{report_id}/export")
def export_report(
    report_id: int,
    _: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    "导出已生成完成的报表为 Excel 文件。"
    record = db.get(ReportRecord, report_id)
    if record is None:
        raise HTTPException(status_code=404, detail="报表不存在")
    if record.status != "success":
        raise HTTPException(status_code=400, detail="报表尚未生成完成，无法导出")
    data = build_report_excel(record)
    filename = f"{record.name or 'report'}_{record.id}.xlsx"
    headers = {
        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"
    }
    return Response(
        content=data,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers=headers,
    )
