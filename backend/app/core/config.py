from functools import lru_cache
from pathlib import Path

from pydantic import AliasChoices, Field, field_validator
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

# config.py 位于 backend/app/core/，向上四级即项目根目录
PROJECT_ROOT = Path(__file__).resolve().parents[3]

# 设备区域会作为 Excel 文件名，设备类型会作为 Excel sheet 名，统一限制非法字符与长度
_DEVICE_OPTION_INVALID_CHARS = set('\\/*?:[]<>"|')
_WINDOWS_RESERVED_NAMES = {"CON", "PRN", "AUX", "NUL"} | {
    f"{prefix}{index}" for prefix in ("COM", "LPT") for index in range(1, 10)
}


def _parse_device_option_list(raw: str, env_name: str, *, filename: bool) -> list[str]:
    """解析并校验环境变量中的设备下拉选项，校验失败直接拒绝启动。"""
    items = [
        item.strip()
        for item in (raw or "").replace("，", ",").split(",")
        if item.strip()
    ]
    if not items:
        raise ValueError(f"{env_name} 至少需要配置一个选项")
    seen: set[str] = set()
    for item in items:
        if len(item) > 31:
            raise ValueError(f"{env_name} 选项「{item}」不能超过 31 个字符")
        if any(ch in _DEVICE_OPTION_INVALID_CHARS or ord(ch) < 32 for ch in item):
            raise ValueError(f"{env_name} 选项「{item}」包含 Excel 不允许的字符")
        if item.startswith("'") or item.endswith("'"):
            raise ValueError(f"{env_name} 选项「{item}」不能以单引号开头或结尾")
        if filename:
            if item.endswith("."):
                raise ValueError(f"{env_name} 选项「{item}」不能以英文句号结尾")
            if item.split(".", 1)[0].upper() in _WINDOWS_RESERVED_NAMES:
                raise ValueError(f"{env_name} 选项「{item}」不能使用 Windows 保留文件名")
        key = item.lower()
        if key in seen:
            raise ValueError(f"{env_name} 存在重复选项：{item}")
        seen.add(key)
    return items


def _resolve_project_path(value: str | Path) -> Path:
    path = Path(value)
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    return path.resolve()


# 设备超时和日志保留天数统一在系统设置页面维护，
# Settings 中只保留代码默认值，忽略环境变量 / .env 的同名项。
_RUNTIME_MANAGED_FIELDS = frozenset(
    {
        "log_retention_days",
        "ssh_connect_timeout",
        "telnet_connect_timeout",
        "command_timeout",
        "transfer_io_timeout",
        "discover_max_duration_hours",
    }
)


class _IgnoreRuntimeFieldsSource(PydanticBaseSettingsSource):
    """过滤环境变量来源中由系统设置管理的字段。"""

    def __init__(self, source: PydanticBaseSettingsSource) -> None:
        self._source = source

    def get_field_value(self, field, field_name):
        return None, field_name, False

    def __call__(self) -> dict:
        data = self._source()
        return {
            key: value
            for key, value in data.items()
            if key not in _RUNTIME_MANAGED_FIELDS
        }


class Settings(BaseSettings):
    # 全项目只使用根目录 .env，与启动时的工作目录无关
    model_config = SettingsConfigDict(
        env_file=str(PROJECT_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls,
        init_settings,
        env_settings,
        dotenv_settings,
        file_secret_settings,
    ):
        return (
            init_settings,
            _IgnoreRuntimeFieldsSource(env_settings),
            _IgnoreRuntimeFieldsSource(dotenv_settings),
            file_secret_settings,
        )

    app_name: str = "NetAuto 网络自动化平台"
    app_env: str = "development"  # development | production | test
    api_prefix: str = "/api"
    timezone: str = "Asia/Shanghai"
    debug: bool = False
    secret_key: str = "dev-secret-change-me-0123456789abcdef0123456789abcdef"
    # 短效 Access Token（分钟）：过期后由前端用 HttpOnly Refresh Cookie 自动换取新令牌
    access_token_expire_minutes: int = 15
    # Refresh Token 默认闲置超时（小时）：有活动则滑动顺延，连续无活动超过该时长才失效；
    # 实际值可由系统设置 timeout.login_idle_hours 覆盖
    refresh_token_expire_hours: int = 12
    # Refresh Cookie 的 Secure 策略：auto=按请求是否 HTTPS 自动决定，true=始终 Secure，false=关闭
    auth_cookie_secure: str = "auto"

    database_url: str = f"sqlite:///{(PROJECT_ROOT / 'backend' / 'data' / 'netauto.db').as_posix()}"
    redis_url: str = "redis://localhost:6379/0"
    # 实时推送（SSE）跨进程事件是否通过 Redis Pub/Sub 广播；无 Redis 时可关闭，仅保留进程内推送
    realtime_redis_enabled: bool = True
    # 运行模式：eager（本地回退 runner）/ celery（Worker + Beat）；兼容旧环境变量 TASK_MODE
    runtime_mode: str = Field(
        default="eager",
        validation_alias=AliasChoices("RUNTIME_MODE", "TASK_MODE"),
    )
    # Celery 运行中失联时，设备锁为在途任务保留的宽限期（秒），0 表示立即降级
    celery_degrade_grace_seconds: int = 60
    data_dir: str = "./backend/data"

    credential_key: str = ""
    auto_create_tables: bool = True
    cors_origins: str = "http://localhost:5173,http://127.0.0.1:5173"
    # 受信任的反向代理地址（逗号分隔，支持单个 IP、CIDR 网段与主机名）；
    # 仅当直连来源命中这些地址时才采信 X-Forwarded-For / X-Forwarded-Proto
    trusted_proxies: str = ""

    # 日志文件目录：部署路径，可由环境变量覆盖（Docker 中为 /app/logs）
    log_dir: str = "./logs"
    # 以下为系统设置默认值，不读取环境变量；实际值由系统设置页面保存到数据库
    # 所有日志固定每天 00:00 按天轮转，仅保留日志天数可配置（默认 90 天，范围 90~720）
    log_retention_days: int = 90

    # 设备交互默认值，不读取环境变量；实际值由系统设置页面保存到数据库
    # SSH 与 Telnet 连接超时分开配置：SSH 默认 16 秒，Telnet 默认 2 秒
    ssh_connect_timeout: int = 16
    telnet_connect_timeout: int = 2
    command_timeout: int = 60
    # SCP / SFTP 通道空闲超时（秒），不读取环境变量
    transfer_io_timeout: int = 10
    # 自动发现单次执行最长时长（小时），0 表示不限制，不读取环境变量
    discover_max_duration_hours: int = 12
    log_max_chars: int = 20000
    # 备份保留默认 90 天、每台设备 20 份
    backup_retention_days: int = 90
    backup_retention_count: int = 20

    # Mock 驱动仅用于本地测试，生产默认关闭
    enable_mock_driver: bool = False

    # 设备管理下拉选项：英文逗号分隔，区域用于分区域导出文件名，类型用于 sheet 名
    device_regions: str = "华东,华南,华北"
    device_types: str = "核心交换机,接入交换机,路由器"

    @field_validator("runtime_mode", mode="after")
    @classmethod
    def _normalize_runtime_mode(cls, value: str) -> str:
        """运行模式统一小写去空格，避免大小写差异导致误判为 eager。"""
        return (value or "eager").strip().lower()

    @field_validator("device_regions", mode="after")
    @classmethod
    def _validate_device_regions(cls, value: str) -> str:
        return ",".join(_parse_device_option_list(value, "DEVICE_REGIONS", filename=True))

    @field_validator("device_types", mode="after")
    @classmethod
    def _validate_device_types(cls, value: str) -> str:
        return ",".join(_parse_device_option_list(value, "DEVICE_TYPES", filename=False))

    @field_validator("celery_degrade_grace_seconds", mode="after")
    @classmethod
    def _clamp_degrade_grace(cls, value: int) -> int:
        # 宽限期过长会让设备锁在 Redis 故障后长时间不可用，限制在 0~3600 秒
        return max(0, min(int(value), 3600))

    @field_validator("auth_cookie_secure", mode="after")
    @classmethod
    def _normalize_cookie_secure(cls, value: str) -> str:
        normalized = (value or "auto").strip().lower()
        if normalized not in {"auto", "true", "false"}:
            raise ValueError("AUTH_COOKIE_SECURE 只能是 auto、true 或 false")
        return normalized

    @field_validator("database_url", mode="after")
    @classmethod
    def _normalize_sqlite_url(cls, value: str) -> str:
        prefix = "sqlite:///"
        if not value.startswith(prefix) or value.startswith("sqlite:////"):
            return value
        raw = value[len(prefix) :]
        if raw.startswith("./"):
            raw = raw[2:]
        path = Path(raw)
        if not path.is_absolute():
            path = PROJECT_ROOT / path
        return prefix + path.resolve().as_posix()

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def device_region_list(self) -> list[str]:
        return [item for item in self.device_regions.split(",") if item]

    @property
    def device_type_list(self) -> list[str]:
        return [item for item in self.device_types.split(",") if item]

    @property
    def data_path(self) -> Path:
        path = _resolve_project_path(self.data_dir)
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def log_path(self) -> Path:
        path = _resolve_project_path(self.log_dir)
        path.mkdir(parents=True, exist_ok=True)
        return path


@lru_cache
def get_settings() -> Settings:
    return Settings()
