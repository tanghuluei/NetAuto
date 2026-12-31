import logging
import secrets
import string

from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.db import SessionLocal
from app.core.security import hash_password
from app.core.timeutil import next_cron_run
from app.models import ScheduledTask, SystemSetting, User

logger = logging.getLogger(__name__)

# 初始管理员账号仅首次初始化且账号不存在时创建；
# 初始口令随机生成且只输出一次，首次登录必须强制改密（不区分运行环境）
INITIAL_ADMIN_USERNAME = "admin"
_INITIAL_PASSWORD_LENGTH = 24
_INITIAL_PASSWORD_CLASSES = (
    string.ascii_uppercase,
    string.ascii_lowercase,
    string.digits,
    "!@#$%^&*-_=+",
)


def generate_initial_admin_password(length: int = _INITIAL_PASSWORD_LENGTH) -> str:
    """生成满足内置密码策略的高强度随机初始口令（至少包含四类字符）。"""
    if length < len(_INITIAL_PASSWORD_CLASSES) + 8:
        raise ValueError("初始口令长度不足")
    alphabet = "".join(_INITIAL_PASSWORD_CLASSES)
    chars = [secrets.choice(cls) for cls in _INITIAL_PASSWORD_CLASSES]
    chars.extend(secrets.choice(alphabet) for _ in range(length - len(chars)))
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


_INSECURE_SECRETS = {
    "",
    "dev-secret-change-me-0123456789abcdef0123456789abcdef",
    "please-change-this-to-a-random-64-char-string",
    "change-me-in-production-please-0123456789abcdef",
}


def validate_production_settings() -> None:
    """生产环境启动前的硬性检查，避免带着默认密钥上线。"""
    settings = get_settings()
    if settings.app_env.lower() != "production":
        return
    problems: list[str] = []
    if settings.secret_key in _INSECURE_SECRETS or len(settings.secret_key) < 32:
        problems.append("SECRET_KEY 必须替换为至少 32 位的随机字符串")
    if not settings.credential_key:
        problems.append("CREDENTIAL_KEY 必须显式配置，不能由默认 SECRET_KEY 派生")
    if "*" in settings.cors_origins:
        problems.append("生产环境不能使用通配符 CORS_ORIGINS")
    if settings.enable_mock_driver:
        problems.append("生产环境不能启用 ENABLE_MOCK_DRIVER")
    if problems:
        raise RuntimeError("生产环境配置不安全：\n- " + "\n- ".join(problems))


def _migrate_legacy_roles(db: Session) -> None:
    """operator 角色已移除：历史 operator 账号统一迁移为普通用户 viewer。"""
    migrated = db.query(User).filter(User.role == "operator").update({"role": "viewer"})
    if migrated:
        db.commit()
        logger.warning("已将 %s 个历史 operator 账号迁移为 viewer（普通用户）", migrated)


def _setting_bool(value: object) -> bool:
    """兼容 JSON 布尔值及历史字符串写法，避免 "false" 被 bool() 误判为 True。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return False


def _migrate_ldap_sync_schedule(db: Session) -> None:
    """将旧版 AD 域配置中的自动同步 Cron 迁移为「AD 域同步」定时任务。

    定时任务页统一管理 Cron 与启停，迁移后删除旧配置键，避免两套调度并存；
    启用状态沿用旧版 AD 域同步开关，关闭时不会按旧 Cron 执行同步。
    """
    setting = db.get(SystemSetting, "ldap.sync_cron")
    if setting is None:
        return
    sync_cron = str(setting.value or "").strip()
    if sync_cron:
        exists = (
            db.query(ScheduledTask)
            .filter(ScheduledTask.kind == "ldap_sync")
            .first()
        )
        if exists is not None:
            logger.warning("已存在 AD 域同步定时任务，跳过旧自动同步 Cron 迁移")
        else:
            try:
                next_run = next_cron_run(sync_cron)
            except Exception:
                logger.warning("旧 AD 域自动同步 Cron 表达式不合法，未迁移: %s", sync_cron)
            else:
                enabled_setting = db.get(SystemSetting, "ldap.enabled")
                ldap_enabled = (
                    _setting_bool(enabled_setting.value)
                    if enabled_setting is not None
                    else False
                )
                db.add(
                    ScheduledTask(
                        name="AD 域用户同步",
                        kind="ldap_sync",
                        cron=sync_cron,
                        enabled=ldap_enabled,
                        next_run_at=next_run,
                    )
                )
                logger.warning(
                    "已将 AD 域自动同步 Cron %s 迁移为定时任务「AD 域用户同步」",
                    sync_cron,
                )
    db.delete(setting)
    db.commit()


def ensure_admin() -> None:
    db = SessionLocal()
    try:
        _migrate_legacy_roles(db)
        _migrate_ldap_sync_schedule(db)
        exists = (
            db.query(User)
            .filter(User.username == INITIAL_ADMIN_USERNAME)
            .first()
        )
        if exists is None:
            # 初始管理员首次创建时生成随机一次性口令，仅本次启动日志输出一次，首次登录必须改密
            initial_password = generate_initial_admin_password()
            db.add(
                User(
                    username=INITIAL_ADMIN_USERNAME,
                    full_name="系统管理员",
                    hashed_password=hash_password(initial_password),
                    role="admin",
                    is_active=True,
                    must_change_password=True,
                )
            )
            db.commit()
            logger.warning(
                "已创建初始管理员 %s，随机初始密码：%s（该口令仅本次输出一次，首次登录后必须立即修改）",
                INITIAL_ADMIN_USERNAME,
                initial_password,
            )
    finally:
        db.close()
