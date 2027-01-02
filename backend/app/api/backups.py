import difflib
import re
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy.orm import Session

from app.api.serializers import backup_dict
from app.core.timeutil import format_local
from app.core.system_log import write_system_log
from app.core.db import get_db
from app.core.deps import get_current_user, get_or_404, require_admin
from app.models import Backup, User

from app.core.pagination import paginate
router = APIRouter(prefix="/backups", tags=["设备管理-配置备份"])

MAX_DIFF_ROWS = 20000


def _inline_segments(left: str, right: str) -> tuple[list[dict], list[dict]]:
    matcher = difflib.SequenceMatcher(None, left, right, autojunk=False)
    left_segments: list[dict] = []
    right_segments: list[dict] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            if i2 > i1:
                left_segments.append({"text": left[i1:i2], "changed": False})
            if j2 > j1:
                right_segments.append({"text": right[j1:j2], "changed": False})
            continue
        if i2 > i1:
            left_segments.append({"text": left[i1:i2], "changed": True})
        if j2 > j1:
            right_segments.append({"text": right[j1:j2], "changed": True})
    return left_segments, right_segments


def build_structured_diff(left_text: str, right_text: str) -> dict:
    left_lines = (left_text or "").splitlines()
    right_lines = (right_text or "").splitlines()
    matcher = difflib.SequenceMatcher(
        None, left_lines, right_lines, autojunk=False
    )
    rows: list[dict] = []
    stats = {"added": 0, "removed": 0, "changed": 0, "unchanged": 0}

    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            for offset in range(i2 - i1):
                rows.append(
                    {
                        "type": "equal",
                        "left_no": i1 + offset + 1,
                        "right_no": j1 + offset + 1,
                        "left_text": left_lines[i1 + offset],
                        "right_text": right_lines[j1 + offset],
                    }
                )
                stats["unchanged"] += 1
            continue

        if tag == "delete":
            for offset in range(i1, i2):
                rows.append(
                    {
                        "type": "delete",
                        "left_no": offset + 1,
                        "right_no": None,
                        "left_text": left_lines[offset],
                        "right_text": "",
                    }
                )
                stats["removed"] += 1
            continue

        if tag == "insert":
            for offset in range(j1, j2):
                rows.append(
                    {
                        "type": "insert",
                        "left_no": None,
                        "right_no": offset + 1,
                        "left_text": "",
                        "right_text": right_lines[offset],
                    }
                )
                stats["added"] += 1
            continue

        # replace：先按行配对，再做行内字符级差异
        left_block = left_lines[i1:i2]
        right_block = right_lines[j1:j2]
        paired = min(len(left_block), len(right_block))
        for offset in range(paired):
            left_segments, right_segments = _inline_segments(
                left_block[offset], right_block[offset]
            )
            rows.append(
                {
                    "type": "replace",
                    "left_no": i1 + offset + 1,
                    "right_no": j1 + offset + 1,
                    "left_text": left_block[offset],
                    "right_text": right_block[offset],
                    "left_segments": left_segments,
                    "right_segments": right_segments,
                }
            )
            stats["changed"] += 1
        for offset in range(paired, len(left_block)):
            rows.append(
                {
                    "type": "delete",
                    "left_no": i1 + offset + 1,
                    "right_no": None,
                    "left_text": left_block[offset],
                    "right_text": "",
                }
            )
            stats["removed"] += 1
        for offset in range(paired, len(right_block)):
            rows.append(
                {
                    "type": "insert",
                    "left_no": None,
                    "right_no": j1 + offset + 1,
                    "left_text": "",
                    "right_text": right_block[offset],
                }
            )
            stats["added"] += 1

    truncated = len(rows) > MAX_DIFF_ROWS
    if truncated:
        rows = rows[:MAX_DIFF_ROWS]
    return {"rows": rows, "stats": stats, "truncated": truncated}


def _backup_meta(backup: Backup) -> dict:
    data = backup_dict(backup)
    data.pop("content", None)
    return data


@router.get("")
def list_backups(
    device_id: int | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=500),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    query = db.query(Backup)
    if device_id:
        query = query.filter(Backup.device_id == device_id)
    total = query.count()
    items = paginate(query.order_by(Backup.created_at.desc(), Backup.id.desc()), page, page_size).all()
    return {"items": [backup_dict(b) for b in items], "total": total}


@router.get("/diff")
def diff_backups(
    left_id: int,
    right_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    left = get_or_404(db, Backup, left_id, "备份记录不存在")
    right = get_or_404(db, Backup, right_id, "备份记录不存在")
    if left.id == right.id:
        raise HTTPException(status_code=400, detail="请选择两份不同的备份")

    structured = build_structured_diff(left.content or "", right.content or "")
    unified = list(
        difflib.unified_diff(
            (left.content or "").splitlines(),
            (right.content or "").splitlines(),
            fromfile=f"#{left.id} {format_local(left.created_at, '%Y-%m-%d %H:%M:%S %z')}",
            tofile=f"#{right.id} {format_local(right.created_at, '%Y-%m-%d %H:%M:%S %z')}",
            lineterm="",
            n=3,
        )
    )
    if len(unified) > 3000:
        unified = unified[:3000] + ["...（差异过多，已截断）"]

    return {
        "left": _backup_meta(left),
        "right": _backup_meta(right),
        "left_id": left.id,
        "right_id": right.id,
        "same_device": left.device_id == right.device_id,
        "stats": structured["stats"],
        "rows": structured["rows"],
        "truncated": structured["truncated"],
        "diff": "\n".join(unified) or "两份配置没有差异",
        "left_created_at": backup_dict(left)["created_at"],
        "right_created_at": backup_dict(right)["created_at"],
    }


@router.get("/{backup_id}/download")
def download_backup(
    backup_id: int,
    request: Request,
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    backup = get_or_404(db, Backup, backup_id, "备份记录不存在")

    safe_device = re.sub(r"[^A-Za-z0-9_.-]+", "_", backup.device_name or "device")
    timestamp = format_local(backup.created_at, "%Y%m%d_%H%M%S") or str(backup.id)
    filename = f"{safe_device}_{timestamp}.cfg"
    ascii_fallback = f"backup_{backup.id}.cfg"
    disposition = (
        f'attachment; filename="{ascii_fallback}"; '
        f"filename*=UTF-8''{quote(filename)}"
    )
    write_system_log(
        user,
        "backup.download",
        "backup",
        {"device_id": backup.device_id, "size": backup.size},
        request,
    )
    return Response(
        content=backup.content or "",
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": disposition},
    )
