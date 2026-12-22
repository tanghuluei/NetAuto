"""Refresh Token 会话与刷新机制单元测试。"""

from __future__ import annotations

import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from app.core.db import Base  # noqa: E402
from app.models import RefreshToken, User  # noqa: E402
from app.services import auth_session_service as session_service  # noqa: E402


class TestAuthSessionService(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine("sqlite:///:memory:", future=True)
        Base.metadata.create_all(self.engine)
        self.SessionLocal = sessionmaker(
            bind=self.engine, autoflush=False, expire_on_commit=False
        )
        self.db = self.SessionLocal()
        self.user = User(
            username="alice",
            full_name="Alice",
            hashed_password="hash",
            role="admin",
            is_active=True,
            token_version=0,
        )
        self.db.add(self.user)
        self.db.commit()
        self.db.refresh(self.user)
        # 本测试不依赖系统设置表数据，固定按 12 小时计算保持时长
        self._hours_patch = mock.patch.object(
            session_service, "login_idle_hours", return_value=12
        )
        self._hours_patch.start()

    def tearDown(self) -> None:
        self._hours_patch.stop()
        self.db.close()
        self.engine.dispose()

    def _issue(self) -> tuple[str, datetime]:
        raw, expires_at, hours = session_service.issue_refresh_session(self.db, self.user)
        self.db.commit()
        self.assertEqual(hours, 12)
        return raw, expires_at

    def test_issue_stores_hash_only_and_sets_expiry(self) -> None:
        raw, expires_at = self._issue()
        records = self.db.query(RefreshToken).all()
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertNotEqual(record.token_hash, raw)
        self.assertEqual(record.token_hash, session_service.hash_refresh_token(raw))
        self.assertEqual(record.user_id, self.user.id)
        self.assertIsNotNone(record.expires_at)
        delta = session_service._as_utc(record.expires_at) - datetime.now(timezone.utc)
        self.assertGreater(delta, timedelta(hours=11))
        self.assertLessEqual(delta, timedelta(hours=12, seconds=5))

    def test_rotate_issues_new_token_and_slides_expiry(self) -> None:
        raw_old, _ = self._issue()
        before = datetime.now(timezone.utc)
        user, raw_new, expires_at, hours = session_service.rotate_refresh_session(
            self.db, raw_old
        )
        self.assertEqual(user.id, self.user.id)
        self.assertNotEqual(raw_new, raw_old)
        self.assertEqual(hours, 12)
        self.assertGreater(expires_at, before + timedelta(hours=11, minutes=59))
        # 旧记录标记撤销并指向新记录，新记录同 family_id 且有效
        records = (
            self.db.query(RefreshToken)
            .order_by(RefreshToken.id.asc())
            .all()
        )
        self.assertEqual(len(records), 2)
        self.assertIsNotNone(records[0].revoked_at)
        self.assertEqual(records[0].replaced_by_id, records[1].id)
        self.assertEqual(records[0].family_id, records[1].family_id)
        self.assertIsNone(records[1].revoked_at)
        self.assertEqual(records[1].token_hash, session_service.hash_refresh_token(raw_new))

    def test_rotation_grace_window_rejects_without_revoking_family(self) -> None:
        raw_old, _ = self._issue()
        _user, raw_new, _expires, _hours = session_service.rotate_refresh_session(
            self.db, raw_old
        )
        # 宽限期内旧令牌并发重放：仅返回并发冲突（附带剩余宽限秒数供 Retry-After），不撤销新令牌
        with self.assertRaises(session_service.RefreshConcurrencyError) as ctx:
            session_service.rotate_refresh_session(self.db, raw_old)
        self.assertGreaterEqual(ctx.exception.retry_after_seconds, 1)
        self.assertLessEqual(
            ctx.exception.retry_after_seconds,
            session_service.ROTATION_GRACE_SECONDS,
        )
        family = self.db.query(RefreshToken).order_by(RefreshToken.id.asc()).all()
        self.assertIsNone(family[-1].revoked_at)
        # 新令牌仍可正常轮换
        _user, raw_newer, _expires, _hours = session_service.rotate_refresh_session(
            self.db, raw_new
        )
        self.assertNotEqual(raw_newer, raw_new)

    def test_reuse_outside_grace_window_revokes_whole_family(self) -> None:
        raw_old, _ = self._issue()
        _user, raw_new, _expires, _hours = session_service.rotate_refresh_session(
            self.db, raw_old
        )
        old_record = (
            self.db.query(RefreshToken)
            .filter(RefreshToken.token_hash == session_service.hash_refresh_token(raw_old))
            .first()
        )
        old_record.revoked_at = datetime.now(timezone.utc) - timedelta(
            seconds=session_service.ROTATION_GRACE_SECONDS + 5
        )
        self.db.commit()
        with self.assertRaises(session_service.RefreshSessionError) as ctx:
            session_service.rotate_refresh_session(self.db, raw_old)
        self.assertTrue(ctx.exception.reuse_detected)
        # 整组会话（含新令牌）都被撤销
        active = (
            self.db.query(RefreshToken)
            .filter(
                RefreshToken.family_id == old_record.family_id,
                RefreshToken.revoked_at.is_(None),
            )
            .count()
        )
        self.assertEqual(active, 0)
        with self.assertRaises(session_service.RefreshSessionError):
            session_service.rotate_refresh_session(self.db, raw_new)

    def test_expired_idle_session_is_rejected_and_revoked(self) -> None:
        raw, _ = self._issue()
        record = self.db.query(RefreshToken).first()
        record.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        self.db.commit()
        with self.assertRaises(session_service.RefreshSessionError):
            session_service.rotate_refresh_session(self.db, raw)
        self.assertIsNotNone(self.db.query(RefreshToken).first().revoked_at)

    def test_token_version_mismatch_and_disabled_user_are_rejected(self) -> None:
        raw, _ = self._issue()
        self.user.token_version = 1
        self.db.commit()
        with self.assertRaises(session_service.RefreshSessionError):
            session_service.rotate_refresh_session(self.db, raw)
        # 版本不一致时同时撤销该会话族
        self.assertEqual(
            self.db.query(RefreshToken).filter(RefreshToken.revoked_at.is_(None)).count(), 0
        )

        raw2, _ = self._issue()
        self.user.is_active = False
        self.db.commit()
        with self.assertRaises(session_service.RefreshSessionError):
            session_service.rotate_refresh_session(self.db, raw2)
        # 账号被禁用时同样撤销会话族，旧 Cookie 不能继续重试
        self.assertEqual(
            self.db.query(RefreshToken).filter(RefreshToken.revoked_at.is_(None)).count(), 0
        )

    def test_revoke_all_and_logout(self) -> None:
        raw, _ = self._issue()
        user = session_service.revoke_current_refresh_token(self.db, raw)
        self.db.commit()
        self.assertIsNotNone(user)
        self.assertEqual(
            self.db.query(RefreshToken).filter(RefreshToken.revoked_at.is_(None)).count(),
            0,
        )
        raw2, _ = self._issue()
        self.db.commit()
        session_service.revoke_all_user_refresh_tokens(self.db, self.user.id)
        self.db.commit()
        with self.assertRaises(session_service.RefreshSessionError):
            session_service.rotate_refresh_session(self.db, raw2)

    def test_cookie_flags_are_httponly_lax_and_path_scoped(self) -> None:
        from starlette.responses import Response

        response = Response()
        session_service.set_refresh_cookie(response, None, "raw-refresh", 3600)
        header = response.headers.get("set-cookie", "")
        self.assertIn(f"{session_service.REFRESH_COOKIE_NAME}=raw-refresh", header)
        self.assertIn("HttpOnly", header)
        self.assertIn("SameSite=lax", header)
        self.assertIn("Path=/api/auth", header)
        self.assertIn("Max-Age=3600", header)

    def test_cookie_secure_auto_uses_request_scheme(self) -> None:
        from starlette.responses import Response

        https_request = SimpleNamespace(url=SimpleNamespace(scheme="https"))
        http_request = SimpleNamespace(url=SimpleNamespace(scheme="http"))
        settings = SimpleNamespace(api_prefix="/api", auth_cookie_secure="auto")
        with mock.patch.object(session_service, "get_settings", return_value=settings):
            response = Response()
            session_service.set_refresh_cookie(response, https_request, "raw", 60)
            self.assertIn("Secure", response.headers.get("set-cookie", ""))

            response = Response()
            session_service.set_refresh_cookie(response, http_request, "raw", 60)
            self.assertNotIn("Secure", response.headers.get("set-cookie", ""))

    def test_cookie_secure_true_false_override(self) -> None:
        from starlette.responses import Response

        https_request = SimpleNamespace(url=SimpleNamespace(scheme="https"))
        http_request = SimpleNamespace(url=SimpleNamespace(scheme="http"))
        settings = SimpleNamespace(api_prefix="/api", auth_cookie_secure="true")
        with mock.patch.object(session_service, "get_settings", return_value=settings):
            response = Response()
            session_service.set_refresh_cookie(response, http_request, "raw", 60)
            self.assertIn("Secure", response.headers.get("set-cookie", ""))

        settings = SimpleNamespace(api_prefix="/api", auth_cookie_secure="false")
        with mock.patch.object(session_service, "get_settings", return_value=settings):
            response = Response()
            session_service.set_refresh_cookie(response, https_request, "raw", 60)
            self.assertNotIn("Secure", response.headers.get("set-cookie", ""))


class TestRefreshEndpointErrorHeaders(unittest.TestCase):
    """刷新接口异常响应头测试：409 带 Retry-After，401 必须真正下发删除旧 Refresh Cookie 的 Set-Cookie。"""

    def _make_request(self) -> "object":
        from starlette.requests import Request

        return Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/api/auth/refresh",
                "headers": [(b"cookie", b"netauto_refresh_token=stale-refresh-token")],
                "client": ("127.0.0.1", 12345),
            }
        )

    def test_refresh_error_clears_cookie_in_exception_headers(self) -> None:
        from fastapi import HTTPException
        from starlette.responses import Response

        from app.api import auth

        request = self._make_request()
        with mock.patch.object(
            auth,
            "rotate_refresh_session",
            side_effect=session_service.RefreshSessionError("登录状态已失效"),
        ):
            with self.assertRaises(HTTPException) as ctx:
                auth.refresh(request, Response(), None)  # type: ignore[arg-type]
        self.assertEqual(ctx.exception.status_code, 401)
        headers = ctx.exception.headers or {}
        self.assertEqual(headers.get("WWW-Authenticate"), "Bearer")
        set_cookie = headers.get("Set-Cookie", "")
        self.assertIn(f"{session_service.REFRESH_COOKIE_NAME}=", set_cookie)
        self.assertIn("Max-Age=0", set_cookie)
        self.assertIn("Path=/api/auth", set_cookie)
        self.assertIn("HttpOnly", set_cookie)

    def test_refresh_conflict_exposes_retry_after_header(self) -> None:
        from fastapi import HTTPException
        from starlette.responses import Response

        from app.api import auth

        request = self._make_request()
        with mock.patch.object(
            auth,
            "rotate_refresh_session",
            side_effect=session_service.RefreshConcurrencyError(
                retry_after_seconds=7
            ),
        ):
            with self.assertRaises(HTTPException) as ctx:
                auth.refresh(request, Response(), None)  # type: ignore[arg-type]
        self.assertEqual(ctx.exception.status_code, 409)
        headers = ctx.exception.headers or {}
        self.assertEqual(headers.get("Retry-After"), "7")
        self.assertNotIn("Set-Cookie", headers)


class TestLoginIdleHoursSetting(unittest.TestCase):
    def test_setting_definition_and_attr_mapping(self) -> None:
        from app.services import settings_service

        definition = next(
            item
            for item in settings_service.SETTING_DEFINITIONS
            if item["key"] == "timeout.login_idle_hours"
        )
        self.assertEqual(definition["group"], "timeout")
        self.assertEqual(definition["group_label"], "超时设置")
        self.assertEqual(definition["label"], "登录保持时长（小时）")
        self.assertEqual(definition["default"], 12)
        self.assertEqual((definition["min"], definition["max"]), (1, 168))
        self.assertEqual(
            settings_service._ATTR_MAP["timeout.login_idle_hours"],
            "refresh_token_expire_hours",
        )

    def test_login_idle_hours_reads_runtime_setting_and_clamps(self) -> None:
        with mock.patch.object(
            session_service,
            "get_runtime_settings",
            return_value=SimpleNamespace(refresh_token_expire_hours=24),
        ):
            self.assertEqual(session_service.login_idle_hours(None), 24)
        with mock.patch.object(
            session_service,
            "get_runtime_settings",
            return_value=SimpleNamespace(refresh_token_expire_hours=999),
        ):
            self.assertEqual(session_service.login_idle_hours(None), 168)
        with mock.patch.object(
            session_service,
            "get_runtime_settings",
            return_value=SimpleNamespace(refresh_token_expire_hours=0),
        ):
            self.assertEqual(session_service.login_idle_hours(None), 1)


if __name__ == "__main__":
    unittest.main()
