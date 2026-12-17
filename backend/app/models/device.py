from sqlalchemy import String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base
from app.models.base import TimestampMixin


class Device(Base, TimestampMixin):
    __tablename__ = "devices"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    host: Mapped[str] = mapped_column(String(128), index=True)
    port: Mapped[int] = mapped_column(default=22)
    vendor: Mapped[str] = mapped_column(String(32), index=True)
    # 设备区域 / 设备类型：选项由环境变量配置，旧设备升级后为空串，保存时需补选
    region: Mapped[str] = mapped_column(String(32), default="")
    device_type: Mapped[str] = mapped_column(String(32), default="")
    protocol: Mapped[str] = mapped_column(String(16), default="ssh")
    # 设备来源：manual=手动创建/导入，discovery=自动发现加入（名称与型号均可编辑）
    source: Mapped[str] = mapped_column(String(16), default="manual")

    # 每台设备独立保存登录凭据，密码使用 Fernet 加密存储
    username: Mapped[str] = mapped_column(String(128), default="")
    password_enc: Mapped[str] = mapped_column(Text, default="")
    enable_password_enc: Mapped[str] = mapped_column(Text, default="")

    model: Mapped[str] = mapped_column(String(128), default="")
    description: Mapped[str] = mapped_column(Text, default="")
