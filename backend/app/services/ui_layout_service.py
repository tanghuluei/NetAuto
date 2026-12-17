"""前端表格列宽 / 分页大小的全局默认布局配置。

配置保存在数据目录的 ui_layout_defaults.json 文件（默认 backend/data），
项目启动时读取并缓存在内存中，保存时同步落盘并更新缓存，不再写入数据库。
"""

from __future__ import annotations

import copy
import json
import logging
import os
import threading
import time
from datetime import datetime, timezone
from typing import Any

from app.core.config import get_settings

logger = logging.getLogger(__name__)

LAYOUT_DEFAULTS_FILENAME = "ui_layout_defaults.json"
MAX_PAGE_SIZE_KEY_LENGTH = 200
MAX_TABLE_KEY_LENGTH = 2000
MAX_COLUMN_KEY_LENGTH = 300
MAX_PAGE_SIZE = 1000
MAX_COLUMN_WIDTH = 5000

# 进程内缓存：启动时由 load_layout_defaults() 从文件加载
_cache_lock = threading.RLock()
_cached_layout: dict[str, Any] | None = None


def _clean_page_sizes(raw: Any) -> dict[str, int]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("分页大小配置必须是对象")
    result: dict[str, int] = {}
    for raw_key, raw_value in raw.items():
        key = str(raw_key).strip()
        if not key or len(key) > MAX_PAGE_SIZE_KEY_LENGTH:
            raise ValueError("分页大小配置的页面键不合法")
        if isinstance(raw_value, bool):
            raise ValueError(f"分页大小 {key} 必须是整数")
        try:
            value = int(raw_value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"分页大小 {key} 必须是整数") from exc
        if value < 1 or value > MAX_PAGE_SIZE:
            raise ValueError(f"分页大小 {key} 必须在 1~{MAX_PAGE_SIZE} 之间")
        result[key] = value
    return result


def _clean_table_widths(raw: Any) -> dict[str, dict[str, int]]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("表格列宽配置必须是对象")
    result: dict[str, dict[str, int]] = {}
    for raw_table_key, raw_columns in raw.items():
        table_key = str(raw_table_key).strip()
        if not table_key or len(table_key) > MAX_TABLE_KEY_LENGTH:
            raise ValueError("表格标识不合法")
        if not isinstance(raw_columns, dict):
            raise ValueError(f"表格 {table_key} 的列宽配置必须是对象")
        columns: dict[str, int] = {}
        for raw_column_key, raw_width in raw_columns.items():
            column_key = str(raw_column_key).strip()
            if not column_key or len(column_key) > MAX_COLUMN_KEY_LENGTH:
                raise ValueError(f"表格 {table_key} 的列标识不合法")
            if isinstance(raw_width, bool):
                raise ValueError(f"表格 {table_key} 列 {column_key} 的宽度必须是整数")
            try:
                width = int(raw_width)
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    f"表格 {table_key} 列 {column_key} 的宽度必须是整数"
                ) from exc
            if width < 1 or width > MAX_COLUMN_WIDTH:
                raise ValueError(
                    f"表格 {table_key} 列 {column_key} 的宽度必须在 1~{MAX_COLUMN_WIDTH} 之间"
                )
            columns[column_key] = width
        if columns:
            result[table_key] = columns
    return result


def _default_layout() -> dict[str, Any]:
    """未配置时返回 version=0，前端不会覆盖个人本地记录。"""
    return {
        "version": 0,
        "page_sizes": {},
        "table_widths": {},
        "updated_by": "",
        "updated_at": "",
    }


def _layout_file_path():
    return get_settings().data_path / LAYOUT_DEFAULTS_FILENAME


def _normalize_layout(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return _default_layout()
    try:
        page_sizes = _clean_page_sizes(raw.get("page_sizes") or {})
        table_widths = _clean_table_widths(raw.get("table_widths") or {})
    except ValueError:
        # 历史脏数据不影响页面读取，按空配置返回
        page_sizes = {}
        table_widths = {}
    try:
        version = int(raw.get("version") or 0)
    except (TypeError, ValueError):
        version = 0
    return {
        "version": version,
        "page_sizes": page_sizes,
        "table_widths": table_widths,
        "updated_by": str(raw.get("updated_by") or ""),
        "updated_at": str(raw.get("updated_at") or ""),
    }


def _read_layout_file() -> dict[str, Any]:
    path = _layout_file_path()
    if not path.exists():
        return _default_layout()
    try:
        with path.open("r", encoding="utf-8") as handle:
            return _normalize_layout(json.load(handle))
    except (OSError, ValueError) as exc:
        logger.warning("读取全局默认布局文件 %s 失败，按空配置处理：%s", path, exc)
        return _default_layout()


def load_layout_defaults() -> dict[str, Any]:
    """启动时从数据目录读取全局默认布局并加载到内存缓存。"""
    layout = _read_layout_file()
    with _cache_lock:
        global _cached_layout
        _cached_layout = layout
    return copy.deepcopy(layout)


def _current_layout() -> dict[str, Any]:
    with _cache_lock:
        if _cached_layout is None:
            # 未经过启动加载时（如脚本直接调用）按需读取文件
            return load_layout_defaults()
        return copy.deepcopy(_cached_layout)


def get_layout_defaults() -> dict[str, Any]:
    """读取内存中的全局默认布局配置。"""
    return _current_layout()


def _write_layout_file(layout: dict[str, Any]) -> None:
    path = _layout_file_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with tmp_path.open("w", encoding="utf-8") as handle:
            json.dump(layout, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        # 同目录临时文件替换，避免写入中途异常导致配置文件损坏
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def save_layout_defaults(
    page_sizes: Any,
    table_widths: Any,
    username: str = "",
) -> dict[str, Any]:
    """保存全局默认布局到文件并递增版本号，前端按版本号强制覆盖本地记录。"""
    cleaned_pages = _clean_page_sizes(page_sizes)
    cleaned_tables = _clean_table_widths(table_widths)
    with _cache_lock:
        global _cached_layout
        current = _cached_layout if _cached_layout is not None else _read_layout_file()
        current_version = int(current.get("version") or 0)
        # 毫秒时间戳保证跨进程大致递增，+1 防止同一毫秒内连续保存版本不变
        version = max(int(time.time() * 1000), current_version + 1)
        layout = {
            "version": version,
            "page_sizes": cleaned_pages,
            "table_widths": cleaned_tables,
            "updated_by": username,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        _write_layout_file(layout)
        _cached_layout = layout
        return copy.deepcopy(layout)
