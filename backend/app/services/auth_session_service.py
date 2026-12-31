from __future__ import annotations

import logging
import math
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import Request, Response
from sqlalchemy import delete, update
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.proxy import is_https_request
from app.core.security import generate_refresh_token, hash_refresh_token
from app.models import RefreshToken, User
from app.services.settings_service import get_runtime_settings

logger = logging.getLogger(__name__)

# 刷新凭证 Cookie：仅随 /api/auth/* 请求发送，前端脚本无法读取（HttpOnly）
REFRESH_COOKIE_NAME = "netauto_refresh_token"
REFRESH_COOKIE_PATH = "/api/auth"
# 已撤销 / 已过期记录保留一段时间再清理，便于排查重放与审计
_STALE_TOKEN_RETENTION = timedelta(days=1)
# 轮换后短暂宽限窗口：多标签页可能同时携带旧 Cookie 发起刷新，
# 窗口内视为并发竞争（拒绝旧令牌但不撤销会话族），窗口外视为重放攻击。
ROTATION_GRACE_SECONDS = 30


class RefreshSessionError(Exception):
    """刷新会话无效、过期、被撤销或检测到重放。"""

    def __init__(
        self, message: str = "登录状态无效或已过期", *, reuse_detected: bool = False
    ) -> None:
        super().__init__(message)
        self.message = message
        self.reuse_detected = reuse_detected


class RefreshConcurrencyError(RefreshSessionError):
    """多标签页并发刷新导致的短暂冲突：旧令牌已被其他请求轮换，稍后重试即可。"""

    def __init__(
        self,
        message: str = "登录凭证正在更新，请稍后重试",
        *,
        retry_after_seconds: int = 1,
    ) -> None:
        super().__init__(message)
        # 告知客户端距离宽限窗口结束还有多少秒（Retry-After），避免不同设备时钟偏差导致过早/无限重试
        self.retry_after_seconds = max(1, int(retry_after_seconds))


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(value: datetime | None) -> datetime | None:
    """SQLite 可能返回无时区时间，统一按 UTC 处理后再比较。"""
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def login_idle_hours(db: Session) -> int:
    """登录保持时长（小时）：优先取系统设置 timeout.login_idle_hours。"""
    try:
        raw = get_runtime_settings(db).refresh_token_expire_hours
        hours = 12 if raw is None else int(raw)
    except (TypeError, ValueError):
        hours = 12
    return max(1, min(hours, 168))


def _cookie_path() -> str:
    # 跟随 API 前缀，默认 /api/auth；只让认证接口收到刷新 Cookie
    prefix = (get_settings().api_prefix or "/api").rstrip("/")
    return f"{prefix}/auth" or REFRESH_COOKIE_PATH


def _cookie_secure(request: Request | None) -> bool:
    """Cookie Secure 策略：auto 按请求是否 HTTPS 决定，true/false 强制开关。"""
    mode = (get_settings().auth_cookie_secure or "auto").strip().lower()
    if mode == "true":
        return True
    if mode == "false":
        return False
    if request is None:
        return False
    # 仅当直连来源命中 TRUSTED_PROXIES 时才采信 X-Forwarded-Proto，避免客户端伪造协议
    return is_https_request(request)


def set_refresh_cookie(
    response: Response,
    request: Request | None,
    raw_token: str,
    max_age_seconds: int,
) -> None:
    response.set_cookie(
        key=REFRESH_COOKIE_NAME,
        value=raw_token,
        max_age=max_age_seconds,
        path=_cookie_path(),
        secure=_cookie_secure(request),
        httponly=True,
        samesite="lax",
    )


def clear_refresh_cookie(response: Response, request: Request | None) -> None:
    response.delete_cookie(
        key=REFRESH_COOKIE_NAME,
        path=_cookie_path(),
        secure=_cookie_secure(request),
        httponly=True,
        samesite="lax",
    )


def _purge_stale_tokens(db: Session, user_id: int, now: datetime) -> None:
    """清理该用户已过期或已撤销超过保留期的刷新记录，避免表无限增长。"""
    cutoff = now - _STALE_TOKEN_RETENTION
    db.execute(
        delete(RefreshToken)
        .where(
            RefreshToken.user_id == user_id,
            (
                (RefreshToken.expires_at < cutoff)
                | (RefreshToken.revoked_at < cutoff)
            ),
        )
        # SQLite 返回的时间无时区，关闭会话内评估同步，避免 Python 侧 naive/aware 比较异常
        .execution_options(synchronize_session=False)
    )


def _new_refresh_record(
    db: Session,
    user: User,
    family_id: str,
    raw_token: str,
    expires_at: datetime,
) -> RefreshToken:
    record = RefreshToken(
        user_id=user.id,
        token_hash=hash_refresh_token(raw_token),
        family_id=family_id,
        token_version=int(user.token_version or 0),
        expires_at=expires_at,
    )
    db.add(record)
    db.flush()
    return record


def issue_refresh_session(db: Session, user: User) -> tuple[str, datetime, int]:
    """登录成功后创建新的 Refresh Token 会话并返回原始令牌、过期时间与保持小时数。"""
    now = _utcnow()
    hours = login_idle_hours(db)
    expires_at = now + timedelta(hours=hours)
    raw_token = generate_refresh_token()
    family_id = uuid.uuid4().hex
    _purge_stale_tokens(db, user.id, now)
    _new_refresh_record(db, user, family_id, raw_token, expires_at)
    return raw_token, expires_at, hours


def revoke_refresh_family(db: Session, family_id: str) -> None:
    """撤销同一次登录轮换链上的全部 Refresh Token。"""
    now = _utcnow()
    db.execute(
        update(RefreshToken)
        .where(
            RefreshToken.family_id == family_id,
            RefreshToken.revoked_at.is_(None),
        )
        .values(revoked_at=now)
    )


def revoke_all_user_refresh_tokens(db: Session, user_id: int) -> None:
    """撤销指定用户全部设备的 Refresh Token（改密、禁用、删除、重置密码时调用）。"""
    now = _utcnow()
    db.execute(
        update(RefreshToken)
        .where(
            RefreshToken.user_id == user_id,
            RefreshToken.revoked_at.is_(None),
        )
        .values(revoked_at=now)
    )


def revoke_current_refresh_token(db: Session, raw_token: str | None) -> User | None:
    """退出登录：撤销当前 Cookie 所属会话族并返回对应账号（用于系统日志）。"""
    if not raw_token:
        return None
    record = (
        db.query(RefreshToken)
        .filter(RefreshToken.token_hash == hash_refresh_token(raw_token))
        .first()
    )
    if record is None:
        return None
    user = db.get(User, record.user_id)
    revoke_refresh_family(db, record.family_id)
    return user


def rotate_refresh_session(
    db: Session, raw_token: str | None
) -> tuple[User, str, datetime, int]:
    """校验并轮换 Refresh Token：旧令牌立即作废，同时生成新令牌并滑动顺延有效期。"""
    if not raw_token:
        raise RefreshSessionError()
    record = (
        db.query(RefreshToken)
        .filter(RefreshToken.token_hash == hash_refresh_token(raw_token))
        .first()
    )
    if record is None:
        raise RefreshSessionError()

    now = _utcnow()
    revoked_at = _as_utc(record.revoked_at)
    if revoked_at is not None:
        # 宽限窗口内的旧令牌重放：多标签页并发刷新的常见竞争，拒绝旧令牌但不撤销会话
        elapsed = now - revoked_at
        if (
            record.replaced_by_id is not None
            and timedelta(0) <= elapsed <= timedelta(seconds=ROTATION_GRACE_SECONDS)
        ):
            remaining = max(
                1, math.ceil(ROTATION_GRACE_SECONDS - elapsed.total_seconds())
            )
            raise RefreshConcurrencyError(retry_after_seconds=remaining)
        # 已轮换 / 已撤销的旧令牌在窗口外再次出现，按令牌窃取处理：撤销整组会话
        family_id = record.family_id
        db.rollback()
        revoke_refresh_family(db, family_id)
        db.commit()
        logger.warning("检测到 Refresh Token 重放，已撤销会话族 %s", family_id)
        raise RefreshSessionError(reuse_detected=True)

    expires_at = _as_utc(record.expires_at)
    if expires_at is None or expires_at <= now:
        # 已超过保持时长：撤销整组会话，防止旧令牌被反复尝试
        family_id = record.family_id
        db.rollback()
        revoke_refresh_family(db, family_id)
        db.commit()
        raise RefreshSessionError()

    # 超过闲置时长后访问：先撤销整组会话，防止旧令牌被反复尝试
    latest_expires_at = (
        db.query(RefreshToken.expires_at)
        .filter(
            RefreshToken.family_id == record.family_id,
            RefreshToken.revoked_at.is_(None),
        )
        .order_by(RefreshToken.expires_at.desc())
        .limit(1)
        .scalar()
    )
    if (_as_utc(latest_expires_at) or expires_at) <= now:
        family_id = record.family_id
        db.rollback()
        revoke_refresh_family(db, family_id)
        db.commit()
        raise RefreshSessionError()

    user = db.get(User, record.user_id)
    # 账号已删除 / 被禁用 / 改密后 token_version 变化：撤销整组会话，避免旧 Cookie 被反复尝试
    if (
        user is None
        or not user.is_active
        or int(record.token_version or 0) != int(user.token_version or 0)
    ):
        family_id = record.family_id
        db.rollback()
        revoke_refresh_family(db, family_id)
        db.commit()
        raise RefreshSessionError()

    hours = login_idle_hours(db)
    new_expires_at = now + timedelta(hours=hours)
    raw_new = generate_refresh_token()
    new_record = _new_refresh_record(
        db, user, record.family_id, raw_new, new_expires_at
    )
    # 条件更新保证并发刷新只有一次能成功轮换旧令牌
    result = db.execute(
        update(RefreshToken)
        .where(
            RefreshToken.id == record.id,
            RefreshToken.revoked_at.is_(None),
        )
        .values(revoked_at=now, replaced_by_id=new_record.id)
        .execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:
        # 并发请求已抢先轮换同一令牌：回滚本次新记录，不撤销会话族；
        # 抢先在事务内刚完成轮换，宽限窗口刚开启，返回完整宽限秒数供前端等待共享 Cookie 更新
        db.rollback()
        raise RefreshConcurrencyError(retry_after_seconds=ROTATION_GRACE_SECONDS)

    _purge_stale_tokens(db, user.id, now)
    db.commit()
    db.refresh(user)
    return user, raw_new, new_expires_at, hours
