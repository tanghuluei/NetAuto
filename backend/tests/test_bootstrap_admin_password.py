"""初始管理员默认密码与强制改密逻辑单元测试。"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from fastapi.security import OAuth2PasswordRequestForm  # noqa: E402

from app.api import auth  # noqa: E402
from app.core.config import get_settings  # noqa: E402
from app.services import bootstrap  # noqa: E402


class TestBootstrapAdminPassword(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._env_patch = mock.patch.dict(
            os.environ,
            {"LOG_DIR": self._tmp.name, "NETAUTO_LOG_STDOUT_CAPTURED": ""},
        )
        self._env_patch.start()
        get_settings.cache_clear()

    def tearDown(self) -> None:
        self._env_patch.stop()
        get_settings.cache_clear()
        self._tmp.cleanup()

    def test_default_admin_password_is_admin(self) -> None:
        # 初始管理员账号密码固定为 admin/admin，且不再提供环境变量覆盖
        self.assertEqual(bootstrap.INITIAL_ADMIN_USERNAME, "admin")
        self.assertEqual(bootstrap.DEFAULT_INITIAL_ADMIN_PASSWORD, "admin")
        self.assertFalse(hasattr(get_settings(), "initial_admin_password"))

    def test_ensure_admin_marks_must_change_password(self) -> None:
        db = mock.MagicMock()
        db.query.return_value.filter.return_value.first.return_value = None
        with (
            mock.patch.object(bootstrap, "SessionLocal", return_value=db),
            mock.patch.object(bootstrap, "_migrate_legacy_roles"),
            mock.patch.object(bootstrap, "_migrate_ldap_sync_schedule"),
            mock.patch.object(bootstrap, "hash_password", return_value="hashed") as hashed,
        ):
            bootstrap.ensure_admin()
        hashed.assert_called_once_with("admin")
        added = db.add.call_args.args[0]
        self.assertEqual(added.username, "admin")
        self.assertTrue(added.must_change_password)
        db.commit.assert_called_once()

    def test_login_with_default_password_forces_change_in_any_env(self) -> None:
        user = SimpleNamespace(
            username="admin",
            source="local",
            hashed_password="hash",
            is_active=True,
            role="admin",
            token_version=0,
            must_change_password=False,
        )
        db = mock.MagicMock()
        db.query.return_value.filter.return_value.first.return_value = user
        form = OAuth2PasswordRequestForm(username="admin", password="admin")
        with (
            mock.patch.object(auth, "verify_password", return_value=True),
            mock.patch.object(auth, "_audit_login"),
            mock.patch.object(auth, "_write_web_login_log"),
            mock.patch.object(auth, "create_access_token", return_value="token"),
            mock.patch.object(auth, "user_dict", return_value={"username": "admin"}),
            mock.patch.object(auth, "access_token_expire_seconds", return_value=900),
            mock.patch.object(
                auth,
                "issue_refresh_session",
                return_value=("raw-refresh", datetime.now(timezone.utc), 12),
            ),
            mock.patch.object(auth, "set_refresh_cookie") as set_cookie,
        ):
            body = auth.login(
                request=mock.MagicMock(), response=mock.MagicMock(), form=form, db=db
            )
        self.assertTrue(user.must_change_password)
        self.assertGreaterEqual(db.commit.call_count, 1)
        # 响应体只返回短效 Access Token 与 Refresh 过期时间，不返回 Refresh Token 原文
        self.assertEqual(body["access_token"], "token")
        self.assertNotIn("refresh_token", body)
        self.assertIn("refresh_expires_at", body)
        set_cookie.assert_called_once()
        self.assertEqual(set_cookie.call_args.args[2], "raw-refresh")


if __name__ == "__main__":
    unittest.main()
