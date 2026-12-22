"""内置密码策略、用户首次登录改密开关、安全设置清理与高危命令检查测试。"""

from __future__ import annotations

import json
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

    def test_removed_security_and_log_rotation_configs_are_gone(self) -> None:
        keys = {item["key"] for item in settings_service.SETTING_DEFINITIONS}
        for removed in (
            "security.password_min_length",
            "security.force_change_on_first_login",
            "security.danger_check_enabled",
            "security.login_idle_hours",
            "log.rotation",
            "log.when",
            "log.max_bytes",
            "log.backup_count",
        ):
            self.assertNotIn(removed, keys)
        security_keys = [
            item["key"]
            for item in settings_service.SETTING_DEFINITIONS
            if item.get("group") == "security"
        ]
        self.assertEqual(security_keys, [])
        group_labels = {
            item["group"]: item["group_label"]
            for item in settings_service.SETTING_DEFINITIONS
        }
        # 原「设备连接」「备份保留」更名，「安全」「日志轮转」分组删除
        self.assertEqual(
            group_labels,
            {
                "timeout": "超时设置",
                "log_backup": "日志和备份",
                "network": "业务工单",
            },
        )

    def test_login_idle_hours_moved_to_timeout_group(self) -> None:
        by_key = {
            item["key"]: item for item in settings_service.SETTING_DEFINITIONS
        }
        login_item = by_key["timeout.login_idle_hours"]
        self.assertEqual(login_item["group"], "timeout")
        self.assertEqual(login_item["group_label"], "超时设置")
        self.assertEqual(login_item["label"], "登录保持时长（小时）")
        self.assertEqual((login_item["min"], login_item["max"]), (1, 168))
        self.assertEqual(
            settings_service._ATTR_MAP["timeout.login_idle_hours"],
            "refresh_token_expire_hours",
        )

    def test_log_retention_days_in_log_backup_group_with_90_to_720_range(self) -> None:
        by_key = {
            item["key"]: item for item in settings_service.SETTING_DEFINITIONS
        }
        retention = by_key["log.retention_days"]
        self.assertEqual(retention["group"], "log_backup")
        self.assertEqual(retention["group_label"], "日志和备份")
        self.assertEqual(retention["label"], "保留日志天数")
        self.assertEqual(retention["default"], 90)
        self.assertEqual((retention["min"], retention["max"]), (90, 720))
        self.assertEqual(
            settings_service._ATTR_MAP["log.retention_days"], "log_retention_days"
        )
        self.assertEqual(
            settings_service._coerce_value(retention, 90), 90
        )
        self.assertEqual(
            settings_service._coerce_value(retention, 720), 720
        )
        for invalid in (0, 89, 721, 3650):
            with self.assertRaises(ValueError):
                settings_service._coerce_value(retention, invalid)

    def _migrate_legacy_rows(self, legacy_rows: list[tuple[str, str, str]]):
        """在内存 SQLite 中构造旧版 system_settings 行并执行设置迁移。"""
        from sqlalchemy import create_engine, text

        from app.core.db import _migrate_system_settings

        engine = create_engine("sqlite://")
        with engine.begin() as connection:
            connection.execute(
                text(
                    "CREATE TABLE system_settings ("
                    "key VARCHAR(96) PRIMARY KEY, value JSON, "
                    "group_name VARCHAR(32), updated_by VARCHAR(64))"
                )
            )
            for key, value, group_name in legacy_rows:
                connection.execute(
                    text(
                        "INSERT INTO system_settings (key, value, group_name) "
                        "VALUES (:key, :value, :group_name)"
                    ),
                    {"key": key, "value": value, "group_name": group_name},
                )
            _migrate_system_settings(connection)
            rows = {
                row[0]: (row[1], row[2])
                for row in connection.execute(
                    text("SELECT key, value, group_name FROM system_settings")
                ).all()
            }
        engine.dispose()
        return rows

    @staticmethod
    def _as_int(value) -> int:
        parsed = json.loads(value) if isinstance(value, str) else value
        return int(parsed)

    def test_system_settings_migration_moves_legacy_keys_and_groups(self) -> None:
        rows = self._migrate_legacy_rows(
            [
                ("log.rotation", '"time"', "log"),
                ("log.when", '"daily"', "log"),
                ("log.max_bytes", "1048576", "log"),
                ("log.backup_count", "180", "log"),
                ("backup.retention_days", "90", "backup"),
                ("backup.retention_count", "20", "backup"),
                ("security.login_idle_hours", "24", "security"),
                ("device.ssh_connect_timeout", "16", "device"),
            ]
        )
        for removed in ("log.rotation", "log.when", "log.max_bytes", "log.backup_count"):
            self.assertNotIn(removed, rows)
        self.assertNotIn("security.login_idle_hours", rows)
        self.assertEqual(self._as_int(rows["log.retention_days"][0]), 180)
        self.assertEqual(rows["log.retention_days"][1], "log_backup")
        self.assertEqual(self._as_int(rows["timeout.login_idle_hours"][0]), 24)
        self.assertEqual(rows["timeout.login_idle_hours"][1], "timeout")
        self.assertEqual(rows["backup.retention_days"][1], "log_backup")
        self.assertEqual(rows["backup.retention_count"][1], "log_backup")
        self.assertEqual(rows["device.ssh_connect_timeout"][1], "timeout")

    def test_system_settings_migration_drops_out_of_range_retention_days(self) -> None:
        rows = self._migrate_legacy_rows(
            [("log.backup_count", "3650", "log")]
        )
        self.assertNotIn("log.backup_count", rows)
        self.assertNotIn("log.retention_days", rows)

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
