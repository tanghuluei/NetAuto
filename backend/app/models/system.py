from typing import Any

from sqlalchemy import JSON, String
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base
from app.models.base import TimestampMixin


class SystemSetting(Base, TimestampMixin):
    """运行期可修改的系统配置，按 key/value 存储。"""

    __tablename__ = "system_settings"

    key: Mapped[str] = mapped_column(String(96), primary_key=True)
    value: Mapped[Any] = mapped_column(JSON, nullable=True)
    group_name: Mapped[str] = mapped_column(String(32), default="general", index=True)
    updated_by: Mapped[str] = mapped_column(String(64), default="")
