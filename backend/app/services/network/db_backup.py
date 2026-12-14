"""整库备份与还原（仅 SQLite）。

按用户明确要求实现真正的全库备份：导出 NetAuto 应用管理的所有表（用户、系统设置、
自动化设备/任务、业务工单相关数据表等），而不是只导出 6 张业务工单表。

安全约束：
- 仅 SQLite 支持：使用原始 SQL 读写，依赖 SQLite 的列类型。
- 还原前自动把当前全库写入 logs/db_backups/，便于回滚。
- 校验表名与列名必须来自当前数据库，禁止快照中出现未知表/列。
- 备份文件保留加密后的密码字段（login_password_enc / password_enc 等），
  还原时必须使用相同的 SECRET_KEY / CREDENTIAL_KEY，否则凭据无法解密。
"""

from __future__ import annotations

import base64
import datetime
import json
from decimal import Decimal
from typing import Any

from fastapi import HTTPException
from sqlalchemy import inspect, text
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.db import Base, engine
from app.services.settings_service import invalidate_runtime_cache

APP_MARKER = "netauto"
BACKUP_VERSION = 1


def _json_safe(value: Any) -> Any:
    if isinstance(value, (datetime.datetime, datetime.date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (bytes, bytearray)):
        return {"__b64__": base64.b64encode(bytes(value)).decode("ascii")}
    return value


def _decode_value(value: Any) -> Any:
    if isinstance(value, dict) and set(value.keys()) == {"__b64__"}:
        return base64.b64decode(value["__b64__"])
    return value


def _app_tables() -> list[str]:
    """应用管理的表，按外键依赖顺序（父表在前）。"""
    return [table.name for table in Base.metadata.sorted_tables]


def assert_sqlite() -> None:
    if engine.dialect.name != "sqlite":
        raise HTTPException(
            status_code=400,
            detail="整库备份还原当前仅支持 SQLite 数据库。",
        )


def dump_database(db: Session) -> dict[str, Any]:
    assert_sqlite()
    tables: dict[str, list[dict[str, Any]]] = {}
    for table in _app_tables():
        rows = []
        result = db.execute(text(f'SELECT * FROM "{table}"'))
        for row in result:
            item = {key: _json_safe(value) for key, value in dict(row._mapping).items()}
            rows.append(item)
        tables[table] = rows
    return {
        "app": APP_MARKER,
        "version": BACKUP_VERSION,
        "database": engine.dialect.name,
        "exported_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "tables": tables,
    }


def _backup_dir():
    path = get_settings().log_path / "db_backups"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _write_pre_restore_backup(db: Session) -> str:
    snapshot = dump_database(db)
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    path = _backup_dir() / f"db_backup_before_restore_{stamp}.json"
    try:
        with path.open("w", encoding="utf-8") as handle:
            json.dump(snapshot, handle, ensure_ascii=False, indent=2, default=str)
    except OSError as exc:
        raise HTTPException(
            status_code=500,
            detail=f"还原前自动备份失败, 已中止还原以保护现有数据: {exc}",
        ) from exc
    return path.name


def restore_database(db: Session, snapshot: dict[str, Any]) -> dict[str, Any]:
    """按快照清空并恢复全库数据。调用方负责写审计日志。"""
    assert_sqlite()

    if not isinstance(snapshot, dict) or snapshot.get("app") != APP_MARKER:
        raise HTTPException(
            status_code=400,
            detail="备份文件格式不正确（缺少 app=netauto 标识），仅支持 NetAuto 整库备份。",
        )
    if "tables" not in snapshot or not isinstance(snapshot["tables"], dict):
        raise HTTPException(status_code=400, detail="备份文件缺少 tables 数据。")

    known_tables = set(_app_tables())
    tables = snapshot["tables"]
    unknown_tables = sorted(set(tables.keys()) - known_tables)
    if unknown_tables:
        raise HTTPException(
            status_code=400,
            detail=f"备份文件包含未知表: {', '.join(unknown_tables)}",
        )

    # 先校验列名，避免动态 SQL 写入脏数据
    inspector = inspect(db.connection())
    allowed_columns: dict[str, set[str]] = {}
    for table in known_tables:
        allowed_columns[table] = {column["name"] for column in inspector.get_columns(table)}
    for table, rows in tables.items():
        if not isinstance(rows, list):
            raise HTTPException(status_code=400, detail=f"备份文件表 {table} 的数据格式不正确。")
        for index, row in enumerate(rows):
            if not isinstance(row, dict):
                raise HTTPException(
                    status_code=400,
                    detail=f"备份文件表 {table} 第 {index + 1} 行格式不正确。",
                )
            unknown_columns = sorted(set(row.keys()) - allowed_columns.get(table, set()))
            if unknown_columns:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"备份文件表 {table} 第 {index + 1} 行包含未知列: "
                        f"{', '.join(unknown_columns)}"
                    ),
                )

    backup_name = _write_pre_restore_backup(db)

    table_order = [table for table in _app_tables() if table in known_tables]
    total_rows = 0
    try:
        # 按依赖反序清空，再按依赖顺序插入；SQLite 外键约束在提交时仍然有效
        for table in reversed(table_order):
            db.execute(text(f'DELETE FROM "{table}"'))
        db.flush()

        for table in table_order:
            for row in tables.get(table) or []:
                if not row:
                    continue
                columns = list(row.keys())
                column_sql = ", ".join(f'"{column}"' for column in columns)
                placeholder_sql = ", ".join(f":{column}" for column in columns)
                params = {column: _decode_value(row[column]) for column in columns}
                db.execute(
                    text(f'INSERT INTO "{table}" ({column_sql}) VALUES ({placeholder_sql})'),
                    params,
                )
                total_rows += 1
        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except Exception as exc:
        db.rollback()
        raise HTTPException(
            status_code=500, detail=f"数据库还原失败已回滚: {exc}"
        ) from exc

    invalidate_runtime_cache()
    return {
        "message": "数据库还原成功，请重新登录以加载最新账号与权限",
        "restored_rows": total_rows,
        "tables": {table: len(tables.get(table) or []) for table in table_order},
        "backup_before_restore": backup_name,
    }
