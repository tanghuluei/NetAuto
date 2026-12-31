"""初始管理员随机一次性口令、后端强制改密与传输作业鉴权单元测试。"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from fastapi import HTTPException  # noqa: E402
from fastapi.routing import APIRoute  # noqa: E402
from fastapi.security import OAuth2PasswordRequestForm  # noqa: E402
from starlette.requests import Request  # noqa: E402

from app.api import auth, transfers  # noqa: E402
from app.core import deps  # noqa: E402
from app.core.config import get_settings  # noqa: E402
from app.core.security import validate_password_policy  # noqa: E402
from app.services import bootstrap  # noqa: E402


def _make_request(route_path: str) -> Request:
    """构造带路由模板的最小请求，供 get_current_user 白名单判断测试。"""
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": route_path,
            "route": SimpleNamespace(path=route_path),
            "headers": [],
            "query_string": b"",
            "scheme": "http",
            "server": ("testserver", 80),
            "client": ("127.0.0.1", 12345),
        }
    )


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

    def test_no_hardcoded_default_admin_password(self) -> None:
        self.assertEqual(bootstrap.INITIAL_ADMIN_USERNAME, "admin")
        self.assertFalse(hasattr(bootstrap, "DEFAULT_INITIAL_ADMIN_PASSWORD"))
        self.assertFalse(hasattr(get_settings(), "initial_admin_password"))
        first = bootstrap.generate_initial_admin_password()
        second = bootstrap.generate_initial_admin_password()
        self.assertNotEqual(first, "admin")
        self.assertNotEqual(first, second)
        self.assertIsNone(validate_password_policy(first))
        self.assertIsNone(validate_password_policy(second))
        with self.assertRaises(ValueError):
            bootstrap.generate_initial_admin_password(4)

    def test_ensure_admin_generates_random_password_and_marks_change(self) -> None:
        initial_password = "TmpPass123!abcdEFGHijkl"
        db = mock.MagicMock()
        db.query.return_value.filter.return_value.first.return_value = None
        with (
            mock.patch.object(bootstrap, "SessionLocal", return_value=db),
            mock.patch.object(bootstrap, "_migrate_legacy_roles"),
            mock.patch.object(bootstrap, "_migrate_ldap_sync_schedule"),
            mock.patch.object(
                bootstrap,
                "generate_initial_admin_password",
                return_value=initial_password,
            ) as generator,
            mock.patch.object(bootstrap, "hash_password", return_value="hashed") as hashed,
            self.assertLogs(bootstrap.logger, level="WARNING") as logs,
        ):
            bootstrap.ensure_admin()
        generator.assert_called_once_with()
        hashed.assert_called_once_with(initial_password)
        added = db.add.call_args.args[0]
        self.assertEqual(added.username, "admin")
        self.assertTrue(added.is_active)
        self.assertEqual(added.role, "admin")
        self.assertTrue(added.must_change_password)
        db.commit.assert_called_once()
        # 随机初始口令仅在首次创建时写入启动日志
        output = "\n".join(logs.output)
        self.assertIn("admin", output)
        self.assertIn(initial_password, output)

    def test_existing_admin_is_not_recreated_or_logged(self) -> None:
        existing = SimpleNamespace(username="admin", must_change_password=True)
        db = mock.MagicMock()
        db.query.return_value.filter.return_value.first.return_value = existing
        with (
            mock.patch.object(bootstrap, "SessionLocal", return_value=db),
            mock.patch.object(bootstrap, "_migrate_legacy_roles"),
            mock.patch.object(bootstrap, "_migrate_ldap_sync_schedule"),
            mock.patch.object(bootstrap, "generate_initial_admin_password") as generator,
        ):
            bootstrap.ensure_admin()
        generator.assert_not_called()
        db.add.assert_not_called()
        db.commit.assert_not_called()

    def test_login_no_longer_treats_default_password_specially(self) -> None:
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
        form = OAuth2PasswordRequestForm(
            username="admin",
            password="admin",
        )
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
            mock.patch.object(auth, "set_refresh_cookie"),
        ):
            body = auth.login(
                request=mock.MagicMock(), response=mock.MagicMock(), form=form, db=db
            )
        # 登录仅校验账号哈希，不再把固定默认口令作为强制改密触发条件
        self.assertFalse(user.must_change_password)
        self.assertEqual(body["access_token"], "token")
        self.assertNotIn("refresh_token", body)

    def test_wrong_password_with_former_default_value_is_rejected(self) -> None:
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
            mock.patch.object(auth, "verify_password", return_value=False),
            mock.patch.object(auth, "_audit_login"),
            mock.patch.object(auth, "_write_web_login_log"),
        ):
            with self.assertRaises(HTTPException) as ctx:
                auth.login(
                    request=mock.MagicMock(),
                    response=mock.MagicMock(),
                    form=form,
                    db=db,
                )
        self.assertEqual(ctx.exception.status_code, 401)


class TestForcedPasswordChangeEnforcement(unittest.TestCase):
    def _user(self, **overrides):
        data = dict(
            username="alice",
            source="local",
            hashed_password="hash",
            is_active=True,
            role="admin",
            token_version=0,
            must_change_password=True,
        )
        data.update(overrides)
        return SimpleNamespace(**data)

    def _call_get_current_user(self, user, route_path: str):
        db = mock.MagicMock()
        db.query.return_value.filter.return_value.first.return_value = user
        with mock.patch.object(
            deps,
            "decode_token",
            return_value={
                "sub": user.username,
                "ver": user.token_version,
                "type": "access",
            },
        ):
            return deps.get_current_user(
                _make_request(route_path), token="token", db=db
            )

    def test_pending_user_is_blocked_on_business_endpoints(self) -> None:
        user = self._user()
        for path in (
            "/api/automation/devices",
            "/api/config/transfers",
            "/api/system/settings/public",
            "/api/auth/profile",
        ):
            with self.subTest(path=path):
                with self.assertRaises(HTTPException) as ctx:
                    self._call_get_current_user(user, path)
                self.assertEqual(ctx.exception.status_code, 403)

    def test_pending_user_can_only_use_whitelisted_auth_endpoints(self) -> None:
        user = self._user()
        # 覆盖完整请求路径与路由模板路径（真实 Request.scope["route"].path 可能不含 /api 前缀）
        for path in (
            "/api/auth/me",
            "/api/auth/change-password",
            "/api/auth/change-password/",
            "/auth/me",
            "/auth/change-password",
        ):
            with self.subTest(path=path):
                result = self._call_get_current_user(user, path)
                self.assertIs(result, user)

    def test_ldap_user_and_normal_user_are_not_blocked(self) -> None:
        ldap_user = self._user(source="ldap")
        self.assertIs(
            self._call_get_current_user(ldap_user, "/api/automation/devices"),
            ldap_user,
        )
        normal_user = self._user(must_change_password=False)
        self.assertIs(
            self._call_get_current_user(normal_user, "/api/automation/devices"),
            normal_user,
        )


class TestTransferAuthorization(unittest.TestCase):
    def test_all_transfer_routes_require_admin_dependency(self) -> None:
        def collect_dependencies(dependant) -> set:
            found = set()
            for sub in dependant.dependencies:
                if sub.call is not None:
                    found.add(sub.call)
                found.update(collect_dependencies(sub))
            return found

        routes = [r for r in transfers.router.routes if isinstance(r, APIRoute)]
        self.assertTrue(routes)
        for route in routes:
            with self.subTest(route=route.path, methods=sorted(route.methods)):
                dependencies = collect_dependencies(route.dependant)
                self.assertIn(transfers.require_admin, dependencies)

    def test_require_admin_rejects_non_admin_roles(self) -> None:
        for role in ("viewer", "approver"):
            with self.subTest(role=role):
                with self.assertRaises(HTTPException) as ctx:
                    transfers.require_admin(user=SimpleNamespace(role=role))
                self.assertEqual(ctx.exception.status_code, 403)
        admin = SimpleNamespace(role="admin")
        self.assertIs(transfers.require_admin(user=admin), admin)


if __name__ == "__main__":
    unittest.main()
