"""Web 平台登录系统日志单元测试。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from fastapi import HTTPException  # noqa: E402
from fastapi.security import OAuth2PasswordRequestForm  # noqa: E402
from starlette.requests import Request  # noqa: E402
from starlette.responses import Response  # noqa: E402

from app.api import auth  # noqa: E402
from app.core.config import get_settings  # noqa: E402


def _make_request(ip: str = "10.0.0.8", forwarded: str = "") -> Request:
    """构造携带来源 IP 的最小 HTTP 请求，用于登录系统日志测试。"""
    headers = []
    if forwarded:
        headers.append((b"x-forwarded-for", forwarded.encode("utf-8")))
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/auth/login",
            "headers": headers,
            "client": (ip, 12345),
        }
    )


class TestWebLoginSystemLog(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "LOG_DIR": self._tmp.name,
                "NETAUTO_LOG_STDOUT_CAPTURED": "",
                # 仅信任 10.0.0.8 的代理头，用于验证登录来源 IP 记录逻辑
                "TRUSTED_PROXIES": "10.0.0.8",
            },
        )
        self._env_patch.start()
        get_settings.cache_clear()
        # 隔离登录时同步写入 RADIUS 审计日志的依赖
        self._audit_patch = mock.patch.object(auth, "_audit_login")
        self._audit_patch.start()

    def tearDown(self) -> None:
        self._audit_patch.stop()
        self._env_patch.stop()
        get_settings.cache_clear()
        self._tmp.cleanup()

    def _latest_record(self) -> dict:
        path = Path(self._tmp.name) / "system.log" / "system_logs.log"
        self.assertTrue(path.is_file(), "未生成系统日志文件")
        first_line = path.read_text(encoding="utf-8").splitlines()[0]
        return json.loads(first_line)

    def _fake_db(self, user):
        db = mock.MagicMock()
        db.query.return_value.filter.return_value.first.return_value = user
        return db

    def test_failed_login_unknown_user_is_logged(self) -> None:
        db = self._fake_db(None)
        form = OAuth2PasswordRequestForm(username="ghost", password="bad")
        with self.assertRaises(HTTPException) as ctx:
            auth.login(_make_request(forwarded="203.0.113.9"), Response(), form, db)
        self.assertEqual(ctx.exception.status_code, 401)
        record = self._latest_record()
        self.assertEqual(record["action"], "login")
        self.assertEqual(record["username"], "ghost")
        self.assertEqual(record["target_type"], "user")
        self.assertEqual(record["ip"], "203.0.113.9")
        self.assertEqual(record["detail"]["username"], "ghost")
        self.assertFalse(record["detail"]["success"])
        self.assertEqual(record["detail"]["message"], "用户名或密码错误")

    def test_failed_login_wrong_password_is_logged(self) -> None:
        user = SimpleNamespace(
            username="alice",
            source="local",
            hashed_password="hash",
            is_active=True,
            role="admin",
            token_version=0,
        )
        db = self._fake_db(user)
        form = OAuth2PasswordRequestForm(username="alice", password="bad")
        with mock.patch.object(auth, "verify_password", return_value=False):
            with self.assertRaises(HTTPException) as ctx:
                auth.login(_make_request(), Response(), form, db)
        self.assertEqual(ctx.exception.status_code, 401)
        record = self._latest_record()
        self.assertEqual(record["username"], "alice")
        self.assertFalse(record["detail"]["success"])
        self.assertEqual(record["detail"]["message"], "用户名或密码错误")

    def test_disabled_user_login_failure_is_logged(self) -> None:
        user = SimpleNamespace(
            username="disabled",
            source="local",
            hashed_password="hash",
            is_active=False,
            role="viewer",
            token_version=0,
        )
        db = self._fake_db(user)
        form = OAuth2PasswordRequestForm(username="disabled", password="ok")
        with mock.patch.object(auth, "verify_password", return_value=True):
            with self.assertRaises(HTTPException) as ctx:
                auth.login(_make_request(), Response(), form, db)
        self.assertEqual(ctx.exception.status_code, 403)
        record = self._latest_record()
        self.assertEqual(record["username"], "disabled")
        self.assertFalse(record["detail"]["success"])
        self.assertEqual(record["detail"]["message"], "账号已被禁用")

    def test_successful_login_is_logged(self) -> None:
        user = SimpleNamespace(
            username="admin",
            source="local",
            hashed_password="hash",
            is_active=True,
            role="admin",
            token_version=2,
        )
        db = self._fake_db(user)
        form = OAuth2PasswordRequestForm(username="admin", password="ok")
        response = Response()
        with (
            mock.patch.object(auth, "verify_password", return_value=True),
            mock.patch.object(auth, "create_access_token", return_value="token"),
            mock.patch.object(auth, "user_dict", return_value={"username": "admin"}),
            mock.patch.object(
                auth,
                "issue_refresh_session",
                return_value=("refresh-token", __import__("datetime").datetime.now(__import__("datetime").timezone.utc), 12),
            ),
            mock.patch.object(auth, "set_refresh_cookie") as set_cookie,
        ):
            result = auth.login(_make_request(), response, form, db)
        self.assertEqual(result["access_token"], "token")
        set_cookie.assert_called_once()
        # Refresh Token 只下发到 HttpOnly Cookie，响应体不包含原始刷新令牌
        self.assertNotIn("refresh_token", result)
        record = self._latest_record()
        self.assertEqual(record["action"], "login")
        self.assertEqual(record["username"], "admin")
        self.assertEqual(record["target_type"], "user")
        self.assertEqual(record["ip"], "10.0.0.8")
        self.assertTrue(record["detail"]["success"])
        self.assertEqual(record["detail"]["message"], "登录成功")


if __name__ == "__main__":
    unittest.main()
