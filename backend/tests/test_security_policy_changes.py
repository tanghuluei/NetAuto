"""内置密码策略、用户首次登录改密开关、安全设置清理与高危命令检查测试。"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.config import get_settings  # noqa: E402
from app.core.security import (  # noqa: E402
    PASSWORD_MIN_CHARACTER_TYPES,
    PASSWORD_MIN_LENGTH,
    validate_password_policy,
)
from app.schemas import (  # noqa: E402
    CommandCheckIn,
    ConfigCheckIn,
    LdapConfigUpdate,
    UserCreate,
    UserUpdate,
)
from app.services import settings_service  # noqa: E402


class TestBuiltInPasswordPolicy(unittest.TestCase):
    def test_policy_constants_are_fixed(self) -> None:
        self.assertEqual(PASSWORD_MIN_LENGTH, 8)
        self.assertEqual(PASSWORD_MIN_CHARACTER_TYPES, 3)

    def test_policy_requires_length_and_three_character_types(self) -> None:
        self.assertIn("8", validate_password_policy("Abcd123") or "")
        self.assertIsNotNone(validate_password_policy("abcd1234"))
        self.assertIsNone(validate_password_policy("Abcd1234"))
        self.assertIsNone(validate_password_policy("Ab1!2345"))


class TestUserPasswordSwitchAndEmailRemoval(unittest.TestCase):
    def test_user_create_defaults_to_must_change_password(self) -> None:
        payload = UserCreate(username="alice", password="Abcd1234")
        self.assertTrue(payload.must_change_password)
        payload_off = UserCreate(
            username="alice", password="Abcd1234", must_change_password=False
        )
        self.assertFalse(payload_off.must_change_password)

    def test_user_update_keeps_must_change_password_optional(self) -> None:
        self.assertIsNone(UserUpdate().must_change_password)
        self.assertTrue(
            UserUpdate(must_change_password=True).must_change_password
        )

    def test_ldap_schema_has_no_email_attribute(self) -> None:
        self.assertNotIn("email_attribute", LdapConfigUpdate.model_fields)


class TestSecuritySettingsRemoval(unittest.TestCase):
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

    def test_removed_security_keys_are_gone(self) -> None:
        keys = {item["key"] for item in settings_service.SETTING_DEFINITIONS}
        for removed in (
            "security.password_min_length",
            "security.force_change_on_first_login",
            "security.danger_check_enabled",
        ):
            self.assertNotIn(removed, keys)
        security_keys = [
            item["key"]
            for item in settings_service.SETTING_DEFINITIONS
            if item.get("group") == "security"
        ]
        self.assertEqual(security_keys, ["security.login_idle_hours"])

    def test_public_settings_only_returns_network(self) -> None:
        with (
            mock.patch.object(settings_service, "_read_values", return_value={}),
            mock.patch(
                "app.services.network.config.network_public_settings",
                return_value={"mac_whitelist_require_approval": False},
            ),
        ):
            result = settings_service.get_public_settings(None)
        self.assertEqual(
            result, {"network": {"mac_whitelist_require_approval": False}}
        )


class TestDangerCheckAlwaysEnabled(unittest.TestCase):
    def test_device_command_check_always_returns_findings(self) -> None:
        from app.api import devices

        result = devices.check_commands(CommandCheckIn(commands=["reload"]), None)
        self.assertNotIn("enabled", result)
        self.assertTrue(result["findings"])

    def test_batch_deploy_check_always_returns_findings(self) -> None:
        from app.api import batch_deploy

        result = batch_deploy.check_batch_deploy(
            ConfigCheckIn(raw_config="reload\n"), None
        )
        self.assertNotIn("enabled", result)
        self.assertEqual(result["rendered"], "reload")
        self.assertTrue(result["findings"])


if __name__ == "__main__":
    unittest.main()
