import logging

from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.db import SessionLocal
from app.core.security import hash_password
from app.models import User

logger = logging.getLogger(__name__)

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
    if settings.admin_password in {"", "admin123", "change-me", "password"}:
        problems.append("ADMIN_PASSWORD 不能使用默认密码")
    if "*" in settings.cors_origins:
        problems.append("生产环境不能使用通配符 CORS_ORIGINS")
    if settings.enable_mock_driver:
        problems.append("生产环境不能启用 ENABLE_MOCK_DRIVER")
    if problems:
        raise RuntimeError("生产环境配置不安全：\n- " + "\n- ".join(problems))


def _should_force_password_change(password: str) -> bool:
    settings = get_settings()
    if settings.app_env.lower() == "production":
        return True
    return password in {"", "admin123", "change-me", "password"}


def _migrate_legacy_roles(db: Session) -> None:
    """operator 角色已移除：历史 operator 账号统一迁移为普通用户 viewer。"""
    migrated = db.query(User).filter(User.role == "operator").update({"role": "viewer"})
    if migrated:
        db.commit()
        logger.warning("已将 %s 个历史 operator 账号迁移为 viewer（普通用户）", migrated)


def ensure_admin() -> None:
    settings = get_settings()
    db = SessionLocal()
    try:
        _migrate_legacy_roles(db)
        exists = (
            db.query(User)
            .filter(User.username == settings.admin_username)
            .first()
        )
        if exists is None:
            force_change = _should_force_password_change(settings.admin_password)
            db.add(
                User(
                    username=settings.admin_username,
                    full_name="系统管理员",
                    hashed_password=hash_password(settings.admin_password),
                    role="admin",
                    is_active=True,
                    must_change_password=force_change,
                )
            )
            db.commit()
            logger.warning(
                "已创建初始管理员 %s%s",
                settings.admin_username,
                "，首次登录后必须修改密码" if force_change else "",
            )
    finally:
        db.close()
