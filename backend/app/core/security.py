import base64
import binascii
import hashlib
import hmac
import os
import secrets
from datetime import datetime, timedelta, timezone

import jwt

from app.core.config import get_settings

_ALGORITHM = "HS256"
_HASH_ALGO = "pbkdf2_sha256"
_ITERATIONS = 260_000
# 校验历史哈希时限制迭代次数上下限，防止异常数据导致 CPU 长时间占用
_MIN_ITERATIONS = 10_000
_MAX_ITERATIONS = 2_000_000
# 内置密码策略：最小 8 位且至少包含 3 种不同字符类型（不再通过系统设置调整）
PASSWORD_MIN_LENGTH = 8
PASSWORD_MIN_CHARACTER_TYPES = 3


def password_character_type_count(password: str) -> int:
    """统计密码命中的字符类型数：大写字母 / 小写字母 / 数字 / 特殊符号。"""
    if not password:
        return 0
    count = 0
    if any("A" <= ch <= "Z" for ch in password):
        count += 1
    if any("a" <= ch <= "z" for ch in password):
        count += 1
    if any("0" <= ch <= "9" for ch in password):
        count += 1
    # 除 ASCII 字母和数字外的字符（标点、符号、空格等）都按特殊符号统计
    if any(not ("A" <= ch <= "Z" or "a" <= ch <= "z" or "0" <= ch <= "9") for ch in password):
        count += 1
    return count


def validate_password_policy(password: str) -> str | None:
    """按内置密码策略校验长度和字符类型；返回错误提示，通过时返回 None。"""
    if len(password) < PASSWORD_MIN_LENGTH:
        return f"密码长度不能少于 {PASSWORD_MIN_LENGTH} 位"
    if password_character_type_count(password) < PASSWORD_MIN_CHARACTER_TYPES:
        return (
            "密码至少需要包含大写字母、小写字母、数字、特殊符号中的 "
            f"{PASSWORD_MIN_CHARACTER_TYPES} 种类型"
        )
    return None


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, _ITERATIONS)
    salt_b64 = base64.b64encode(salt).decode()
    digest_b64 = base64.b64encode(digest).decode()
    return _HASH_ALGO + "$" + str(_ITERATIONS) + "$" + salt_b64 + "$" + digest_b64


def verify_password(password: str, hashed: str | None) -> bool:
    if not hashed or not isinstance(hashed, str):
        return False
    try:
        parts = hashed.split("$")
        if len(parts) != 4:
            return False
        algo, iterations_raw, salt_b64, digest_b64 = parts
        if algo != _HASH_ALGO:
            return False
        iterations = int(iterations_raw)
        if iterations < _MIN_ITERATIONS or iterations > _MAX_ITERATIONS:
            return False
        salt = base64.b64decode(salt_b64, validate=True)
        expected = base64.b64decode(digest_b64, validate=True)
        if not salt or not expected:
            return False
        actual = hashlib.pbkdf2_hmac(
            "sha256", password.encode(), salt, iterations
        )
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError, binascii.Error):
        return False


def access_token_expire_seconds() -> int:
    """返回 Access Token 有效期（秒），用于登录 / 刷新接口下发给前端做提前续期。"""
    settings = get_settings()
    return max(1, int(settings.access_token_expire_minutes)) * 60


def create_access_token(subject: str, role: str, token_version: int = 0) -> str:
    settings = get_settings()
    now = datetime.now(timezone.utc)
    payload = {
        "sub": subject,
        "role": role,
        "ver": token_version,
        # 显式标记为访问令牌，避免与刷新凭证混用
        "type": "access",
        "iat": now,
        "exp": now + timedelta(minutes=settings.access_token_expire_minutes),
    }
    return jwt.encode(payload, settings.secret_key, algorithm=_ALGORITHM)


def decode_token(token: str) -> dict:
    settings = get_settings()
    return jwt.decode(token, settings.secret_key, algorithms=[_ALGORITHM])


def generate_refresh_token() -> str:
    """生成不透明 Refresh Token（仅通过 HttpOnly Cookie 下发，不进入响应 JSON）。"""
    return secrets.token_urlsafe(48)


def hash_refresh_token(raw_token: str) -> str:
    """数据库只保存 Refresh Token 的 SHA-256 哈希，降低拖库后被直接重放的风险。"""
    return hashlib.sha256((raw_token or "").encode("utf-8")).hexdigest()
