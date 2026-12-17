import base64
import hashlib
import hmac
import os
from datetime import datetime, timedelta, timezone

import jwt

from app.core.config import get_settings

_ALGORITHM = "HS256"
_HASH_ALGO = "pbkdf2_sha256"
_ITERATIONS = 260_000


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


def validate_password_policy(password: str, min_length: int = 6) -> str | None:
    """校验密码长度和字符类型；返回错误提示，通过时返回 None。"""
    if len(password) < min_length:
        return f"密码长度不能少于 {min_length} 位"
    if password_character_type_count(password) < 2:
        return "密码至少需要包含大写字母、小写字母、数字、特殊符号中的 2 种类型"
    return None


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, _ITERATIONS)
    salt_b64 = base64.b64encode(salt).decode()
    digest_b64 = base64.b64encode(digest).decode()
    return _HASH_ALGO + "$" + str(_ITERATIONS) + "$" + salt_b64 + "$" + digest_b64


def verify_password(password: str, hashed: str) -> bool:
    try:
        algo, iterations, salt_b64, digest_b64 = hashed.split("$")
        if algo != _HASH_ALGO:
            return False
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(digest_b64)
        actual = hashlib.pbkdf2_hmac(
            "sha256", password.encode(), salt, int(iterations)
        )
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False


def create_access_token(subject: str, role: str, token_version: int = 0) -> str:
    settings = get_settings()
    now = datetime.now(timezone.utc)
    payload = {
        "sub": subject,
        "role": role,
        "ver": token_version,
        "iat": now,
        "exp": now + timedelta(minutes=settings.access_token_expire_minutes),
    }
    return jwt.encode(payload, settings.secret_key, algorithm=_ALGORITHM)


def decode_token(token: str) -> dict:
    settings = get_settings()
    return jwt.decode(token, settings.secret_key, algorithms=[_ALGORITHM])
