"""时间与时区工具：数据库统一按 UTC 存储，面向用户展示/导出时转换为配置时区。"""

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from croniter import croniter

from app.core.config import get_settings


def local_tz() -> ZoneInfo:
    return ZoneInfo(get_settings().timezone)


def now_local() -> datetime:
    """当前时间（系统配置时区，带时区信息）。"""
    return datetime.now(local_tz())


def to_local(value: datetime | None) -> datetime | None:
    """把数据库/接口中的 UTC 时间转换为系统配置时区的本地时间。"""
    if value is None:
        return None
    if value.tzinfo is None:
        # SQLite 不保存时区，统一按 UTC 解释
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(local_tz())


def as_utc(value: datetime | None) -> datetime | None:
    """将数据库或接口返回的时间统一转换为带 UTC 时区的 datetime，None 原样返回。

    SQLite 读取的时间可能不带时区信息，统一按 UTC 解释，避免与其他时区时间比较时报错。
    """
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def format_local(value: datetime | None, fmt: str = "%Y-%m-%d %H:%M:%S") -> str:
    """按系统配置时区格式化时间，用于文件名、导出文件等非 JSON 场景。"""
    local = to_local(value)
    return local.strftime(fmt) if local is not None else ""


def next_cron_run(cron: str, base: datetime | None = None) -> datetime:
    """按系统配置时区解释 cron 表达式，返回对应的 UTC 时间用于入库。"""
    start = to_local(base) if base is not None else now_local()
    return croniter(cron, start).get_next(datetime).astimezone(timezone.utc)
