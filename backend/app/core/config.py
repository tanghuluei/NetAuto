from functools import lru_cache
from pathlib import Path

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# config.py 位于 backend/app/core/，向上四级即项目根目录
PROJECT_ROOT = Path(__file__).resolve().parents[3]


def _resolve_project_path(value: str | Path) -> Path:
    path = Path(value)
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    return path.resolve()


class Settings(BaseSettings):
    # 全项目只使用根目录 .env，与启动时的工作目录无关
    model_config = SettingsConfigDict(
        env_file=str(PROJECT_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "NetAuto 网络自动化平台"
    app_env: str = "development"  # development | production | test
    api_prefix: str = "/api"
    timezone: str = "Asia/Shanghai"
    debug: bool = False
    secret_key: str = "dev-secret-change-me-0123456789abcdef0123456789abcdef"
    access_token_expire_minutes: int = 12 * 60

    database_url: str = f"sqlite:///{(PROJECT_ROOT / 'backend' / 'data' / 'netauto.db').as_posix()}"
    redis_url: str = "redis://localhost:6379/0"
    task_mode: str = "eager"  # eager | celery
    data_dir: str = "./backend/data"

    credential_key: str = ""
    auto_create_tables: bool = True
    cors_origins: str = "http://localhost:5173,http://127.0.0.1:5173"

    # 日志文件目录：应用日志、任务日志、采集日志都放在这里
    log_dir: str = "./logs"
    # time = 按时间轮转，size = 按大小轮转，time+size = 同时
    log_rotation: str = "time"
    log_when: str = "midnight"
    log_max_bytes: int = 10 * 1024 * 1024
    log_backup_count: int = 14

    admin_username: str = "admin"
    admin_password: str = "admin123"

    device_connect_timeout: int = 10
    # 老固件设备只支持 SHA-1 系列 SSH 算法，paramiko 4+ 默认已移除，需显式补回
    ssh_legacy_algorithms: bool = True
    command_timeout: int = 60
    config_timeout: int = 180
    config_backup_on_deploy: bool = True
    log_max_chars: int = 20000
    backup_retention_days: int = 0
    backup_retention_count: int = 0
    password_min_length: int = 6
    force_change_on_first_login: bool = True
    danger_check_enabled: bool = True

    # Mock 驱动仅用于本地测试，生产默认关闭
    enable_mock_driver: bool = False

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
