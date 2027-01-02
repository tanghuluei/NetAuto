from datetime import datetime, timezone
from typing import Any

from sqlalchemy import DateTime
from sqlalchemy.engine import Dialect
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import TypeDecorator


def utcnow() -> datetime:
    """返回当前 UTC 时间（带时区信息），统一作为数据库时间字段默认值。"""
    return datetime.now(timezone.utc)


class UTCDateTime(TypeDecorator):
    """统一 UTC 时间类型，保证 ORM 读写的时间始终带时区信息。

    - 写入：统一规范化为 UTC；SQLite 不保存时区，落库时转为无时区 UTC，
      与历史数据格式保持兼容；
    - 读取：SQLite 返回的无时区时间统一补回 UTC 时区，PostgreSQL 等
      TIMESTAMPTZ 数据库统一转换为 UTC；
    - 这样 ORM 对象和接口响应中的时间都带时区偏移，前端可正确转换为本地时间，
      不再把 UTC 时间误当本地时间展示。
    """

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> Any:
        if value is None or not isinstance(value, datetime):
            return value
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        else:
            value = value.astimezone(timezone.utc)
        if dialect.name == "sqlite":
            # SQLite DATETIME 以文本存储，统一保存无时区 UTC，与历史数据保持一致
            return value.replace(tzinfo=None)
        return value

    def process_result_value(self, value: Any, dialect: Dialect) -> Any:
        if value is None or not isinstance(value, datetime):
            return value
        if value.tzinfo is None:
            # SQLite 不保存时区，数据库内时间统一按 UTC 解释并补回时区
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), default=utcnow, onupdate=utcnow, nullable=False
    )
