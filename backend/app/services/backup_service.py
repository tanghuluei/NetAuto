import hashlib
from datetime import timedelta

from sqlalchemy.orm import Session

from app.models import Backup, Device
from app.models.base import utcnow
from app.services.device_service import _fetch_config_unlocked
from app.services.locks import endpoint_lock
from app.services.settings_service import get_runtime_settings

BACKUP_SOURCE_LABELS = {
    "manual": "手动备份",
    "pre_deploy": "下发前备份",
    "scheduled": "定时备份",
}


def store_backup(
    db: Session, device: Device, content: str, source: str, username: str = ""
) -> Backup:
    digest = hashlib.sha256(content.encode("utf-8", errors="ignore")).hexdigest()
    previous = (
        db.query(Backup)
        .filter(Backup.device_id == device.id)
        .order_by(Backup.created_at.desc(), Backup.id.desc())
        .first()
    )
    backup = Backup(
        device_id=device.id,
        device_name=device.name,
        source=source,
        content=content,
        sha256=digest,
        size=len(content.encode("utf-8", errors="ignore")),
        is_changed=previous is None or previous.sha256 != digest,
        created_by=username,
    )
    db.add(backup)
    db.commit()
    db.refresh(backup)
    _enforce_retention(db, device.id, backup.id)
    return backup


def _enforce_retention(db: Session, device_id: int, keep_id: int) -> None:
    runtime = get_runtime_settings(db)
    retention_days = int(getattr(runtime, "backup_retention_days", 0) or 0)
    retention_count = int(getattr(runtime, "backup_retention_count", 0) or 0)

    if retention_days > 0:
        cutoff = utcnow() - timedelta(days=retention_days)
        db.query(Backup).filter(
            Backup.device_id == device_id,
            Backup.id != keep_id,
            Backup.created_at < cutoff,
        ).delete(synchronize_session=False)

    if retention_count > 0:
        keep_ids = [
            row[0]
            for row in db.query(Backup.id)
            .filter(Backup.device_id == device_id)
            .order_by(Backup.created_at.desc(), Backup.id.desc())
            .limit(retention_count)
            .all()
        ]
        if keep_ids:
            db.query(Backup).filter(
                Backup.device_id == device_id,
                Backup.id.notin_(keep_ids),
            ).delete(synchronize_session=False)

    db.commit()


def create_backup(
    db: Session, device: Device, source: str = "manual", username: str = ""
) -> Backup:
    """抓取配置并保存备份；整个抓取+入库+保留策略在设备锁内串行执行，
    避免并发备份导致 is_changed 判断错误或保留策略误删刚生成的记录。"""
    with endpoint_lock(device.host, device.port):
        content = _fetch_config_unlocked(device)
        return store_backup(db, device, content, source, username)
