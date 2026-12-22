"""自动发现分类策略：条件解析、校验、匹配、迁移与预览测试。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

from sqlalchemy import create_engine, text

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.db import _migrate_discover_policies, _table_columns  # noqa: E402
from app.schemas import ScheduledTaskIn  # noqa: E402
from app.services.discovery_service import (  # noqa: E402
    MAX_DISCOVER_POLICY_REGEX_LENGTH,
    build_discover_policy_matchers,
    match_discover_policies,
    normalize_discover_policies,
    preview_discover_policy_match,
)


def make_settings():
    """构造与服务层一致的运行时配置替身，避免依赖环境变量。"""
    return SimpleNamespace(
        device_region_list=["核心区", "接入区"],
        device_type_list=["交换机", "路由器"],
    )


def make_policy(**overrides):
    base = {
        "name": "默认策略",
        "enabled": True,
        "match_all": False,
        "match_mode": "any",
        "ip_operator": "",
        "ip_value": "",
        "name_operator": "",
        "name_value": "",
        "vendor_operator": "",
        "vendor_value": "",
        "model_operator": "",
        "model_value": "",
        "region": "核心区",
        "device_type": "交换机",
    }
    base.update(overrides)
    return base


class TestDiscoverPolicyValidation(unittest.TestCase):
    def setUp(self):
        self.settings = make_settings()

    def test_requires_at_least_one_enabled_policy(self):
        with self.assertRaisesRegex(ValueError, "至少需要配置一条启用的策略"):
            normalize_discover_policies([], self.settings)
        with self.assertRaisesRegex(ValueError, "至少需要配置一条启用的策略"):
            normalize_discover_policies(
                [make_policy(enabled=False, match_all=True)], self.settings
            )

    def test_fallback_must_be_last_enabled_policy(self):
        fallback = make_policy(name="兜底", match_all=True)
        normal = make_policy(
            name="网段", ip_operator="in_network", ip_value="192.168.1.0/24"
        )
        with self.assertRaisesRegex(ValueError, "兜底"):
            normalize_discover_policies(
                [fallback, normal, make_policy(name="停用", enabled=False, match_all=True)],
                self.settings,
            )
        # 兜底之后仅存在停用策略时允许保存
        result = normalize_discover_policies(
            [normal, fallback, make_policy(name="停用", enabled=False, match_all=True)],
            self.settings,
        )
        self.assertTrue(result[1]["match_all"])

    def test_match_all_cannot_include_conditions(self):
        with self.assertRaisesRegex(ValueError, "匹配全部"):
            normalize_discover_policies(
                [
                    make_policy(
                        match_all=True,
                        ip_operator="eq",
                        ip_value="10.0.0.1",
                    )
                ],
                self.settings,
            )

    def test_non_fallback_requires_condition(self):
        with self.assertRaisesRegex(ValueError, "至少配置一个匹配条件"):
            normalize_discover_policies([make_policy()], self.settings)

    def test_ip_equals_only_accepts_single_ipv4(self):
        for operator in ("eq", "ne"):
            normalized = normalize_discover_policies(
                [make_policy(ip_operator=operator, ip_value=" 10.0.0.1 ")],
                self.settings,
            )
            self.assertEqual(normalized[0]["ip_value"], "10.0.0.1")
            with self.assertRaisesRegex(ValueError, "单个 IPv4"):
                normalize_discover_policies(
                    [make_policy(ip_operator=operator, ip_value="10.0.0.0/24")],
                    self.settings,
                )

    def test_ip_network_accepts_cidr_and_short_range(self):
        normalized = normalize_discover_policies(
            [
                make_policy(name="网段", ip_operator="in_network", ip_value="192.168.1.5/24"),
                make_policy(name="范围", ip_operator="not_in_network", ip_value="192.168.1.1-250"),
                make_policy(name="完整范围", ip_operator="in_network", ip_value="10.0.0.1-10.0.0.20"),
            ],
            self.settings,
        )
        self.assertEqual(normalized[0]["ip_value"], "192.168.1.0/24")
        self.assertEqual(normalized[1]["ip_value"], "192.168.1.1-192.168.1.250")
        self.assertEqual(normalized[2]["ip_value"], "10.0.0.1-10.0.0.20")

    def test_ip_rejects_invalid_or_reversed_range(self):
        for value in ("192.168.1.0/33", "192.168.1.300/24", "192.168.1.20-10", "abc"):
            with self.assertRaises(ValueError):
                normalize_discover_policies(
                    [make_policy(ip_operator="in_network", ip_value=value)],
                    self.settings,
                )

    def test_operator_and_value_must_pair(self):
        with self.assertRaisesRegex(ValueError, "请填写目标 IP"):
            normalize_discover_policies(
                [make_policy(ip_operator="eq")], self.settings
            )
        with self.assertRaisesRegex(ValueError, "请选择目标 IP"):
            normalize_discover_policies(
                [make_policy(ip_value="10.0.0.1")], self.settings
            )
        with self.assertRaisesRegex(ValueError, "请选择设备名称条件"):
            normalize_discover_policies(
                [make_policy(name_value="core")], self.settings
            )
        with self.assertRaisesRegex(ValueError, "请选择厂商条件"):
            normalize_discover_policies(
                [make_policy(vendor_value="huawei_vrp")], self.settings
            )

    def test_vendor_must_be_registered(self):
        with self.assertRaisesRegex(ValueError, "不支持的设备厂商"):
            normalize_discover_policies(
                [
                    make_policy(
                        vendor_operator="eq", vendor_value="not_exists_vendor"
                    )
                ],
                self.settings,
            )
        normalized = normalize_discover_policies(
            [make_policy(vendor_operator="ne", vendor_value="cisco_ios")],
            self.settings,
        )
        self.assertEqual(normalized[0]["vendor_value"], "cisco_ios")

    def test_region_and_type_must_be_allowed(self):
        with self.assertRaisesRegex(ValueError, "设备区域"):
            normalize_discover_policies(
                [make_policy(match_all=True, region="")], self.settings
            )
        with self.assertRaisesRegex(ValueError, "设备区域不在可选范围内"):
            normalize_discover_policies(
                [make_policy(match_all=True, region="未知区域")], self.settings
            )
        with self.assertRaisesRegex(ValueError, "设备类型不在可选范围内"):
            normalize_discover_policies(
                [make_policy(match_all=True, device_type="未知类型")], self.settings
            )

    def test_regex_length_and_dangerous_constructs_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "不能超过"):
            normalize_discover_policies(
                [
                    make_policy(
                        name_operator="regex",
                        name_value="a" * (MAX_DISCOVER_POLICY_REGEX_LENGTH + 1),
                    )
                ],
                self.settings,
            )
        dangerous = [
            "(a+)+$",
            "^core-(?=sw)",
            "(?<=x)y",
            "(a)\\1",
            "(a|a)*b",
            "[",
        ]
        for pattern in dangerous:
            with self.subTest(pattern=pattern):
                with self.assertRaisesRegex(ValueError, "正则"):
                    normalize_discover_policies(
                        [
                            make_policy(
                                name_operator="regex", name_value=pattern
                            )
                        ],
                        self.settings,
                    )
        normalized = normalize_discover_policies(
            [
                make_policy(
                    name_operator="regex",
                    name_value="^core-[0-9]+-(sw|rt)$",
                ),
                make_policy(
                    name="型号",
                    model_operator="regex",
                    model_value="^(S|CE)\\d+",
                ),
            ],
            self.settings,
        )
        self.assertEqual(normalized[0]["name_value"], "^core-[0-9]+-(sw|rt)$")

    def test_legacy_fixed_fields_removed_from_schema(self):
        fields = ScheduledTaskIn.model_fields
        self.assertIn("discover_policies", fields)
        self.assertNotIn("discover_region", fields)
        self.assertNotIn("discover_device_type", fields)


class TestDiscoverPolicyMatching(unittest.TestCase):
    def setUp(self):
        self.settings = make_settings()

    def test_ip_operators_and_range_not_expanded(self):
        policies = [
            make_policy(
                name="不在大网段",
                ip_operator="not_in_network",
                ip_value="10.0.0.0/8",
                region="核心区",
            ),
            make_policy(
                name="等于",
                ip_operator="eq",
                ip_value="10.1.2.3",
                region="核心区",
                device_type="路由器",
            ),
            make_policy(
                name="不是 10.0.0.5",
                ip_operator="ne",
                ip_value="10.0.0.5",
                region="接入区",
            ),
        ]
        matchers = build_discover_policy_matchers(policies, self.settings)
        self.assertEqual(match_discover_policies(matchers, "192.168.1.1", "", "", "").name, "不在大网段")
        self.assertEqual(match_discover_policies(matchers, "10.0.0.4", "", "", "").name, "不是 10.0.0.5")
        self.assertIsNone(match_discover_policies(matchers, "10.0.0.5", "", "", ""))
        self.assertEqual(match_discover_policies(matchers, "10.1.2.3", "", "", "").name, "等于")
        self.assertEqual(match_discover_policies(matchers, "10.1.2.3", "", "", "").device_type, "路由器")
        # 非法 IP 不命中正向/范围条件，也不因“不等于”而误命中
        self.assertIsNone(match_discover_policies(matchers, "not-an-ip", "", "", ""))

    def test_cidr_and_range_matching(self):
        matchers = build_discover_policy_matchers(
            [
                make_policy(
                    name="范围",
                    ip_operator="in_network",
                    ip_value="192.168.1.10-20",
                )
            ],
            self.settings,
        )
        self.assertIsNotNone(match_discover_policies(matchers, "192.168.1.10", "", "", ""))
        self.assertIsNotNone(match_discover_policies(matchers, "192.168.1.20", "", "", ""))
        self.assertIsNone(match_discover_policies(matchers, "192.168.1.21", "", "", ""))

    def test_name_model_and_vendor_conditions_case_insensitive(self):
        matchers = build_discover_policy_matchers(
            [
                make_policy(
                    name="名称型号",
                    match_mode="all",
                    name_operator="contains",
                    name_value="CORE",
                    model_operator="eq",
                    model_value="S5735-L48T4X-A1",
                    vendor_operator="eq",
                    vendor_value="huawei_vrp",
                )
            ],
            self.settings,
        )
        matched = match_discover_policies(
            matchers,
            "10.0.0.1",
            "  core-sw-01 ",
            "HUAWEI_VRP",
            "s5735-l48t4x-a1",
        )
        self.assertIsNotNone(matched)
        self.assertIsNone(
            match_discover_policies(
                matchers,
                "10.0.0.1",
                "core-sw-01",
                "cisco_ios",
                "s5735-l48t4x-a1",
            )
        )
        self.assertIsNone(
            match_discover_policies(
                matchers,
                "10.0.0.1",
                "core-sw-01",
                "huawei_vrp",
                "",
            )
        )

    def test_name_operator_variants(self):
        cases = [
            ("eq", "Core-SW-01", "core-sw-01", True),
            ("eq", "Core-SW-01", "core-sw-02", False),
            ("not_contains", "CORE", "edge-sw-01", True),
            ("not_contains", "CORE", "core-sw-01", False),
            ("regex", "^core-[0-9]+$", "CORE-12", True),
            ("regex", "^core-[0-9]+$", "edge-12", False),
        ]
        for operator, expected, actual, should_match in cases:
            with self.subTest(operator=operator, actual=actual):
                matchers = build_discover_policy_matchers(
                    [
                        make_policy(
                            name_operator=operator,
                            name_value=expected,
                        )
                    ],
                    self.settings,
                )
                matched = match_discover_policies(matchers, "10.0.0.1", actual, "", "")
                self.assertEqual(matched is not None, should_match)

    def test_any_and_all_match_modes(self):
        any_matchers = build_discover_policy_matchers(
            [
                make_policy(
                    match_mode="any",
                    ip_operator="in_network",
                    ip_value="192.168.1.0/24",
                    name_operator="contains",
                    name_value="core",
                )
            ],
            self.settings,
        )
        self.assertIsNotNone(
            match_discover_policies(any_matchers, "192.168.1.5", "edge", "", "")
        )
        self.assertIsNotNone(
            match_discover_policies(any_matchers, "10.0.0.5", "core-sw", "", "")
        )
        self.assertIsNone(
            match_discover_policies(any_matchers, "10.0.0.5", "edge", "", "")
        )

        all_matchers = build_discover_policy_matchers(
            [
                make_policy(
                    match_mode="all",
                    ip_operator="in_network",
                    ip_value="192.168.1.0/24",
                    name_operator="contains",
                    name_value="core",
                )
            ],
            self.settings,
        )
        self.assertIsNotNone(
            match_discover_policies(all_matchers, "192.168.1.5", "core-sw", "", "")
        )
        self.assertIsNone(
            match_discover_policies(all_matchers, "192.168.1.5", "edge", "", "")
        )

    def test_first_enabled_match_wins_and_disabled_skipped(self):
        matchers = build_discover_policy_matchers(
            [
                make_policy(
                    name="停用优先",
                    enabled=False,
                    ip_operator="in_network",
                    ip_value="10.0.0.0/8",
                    region="接入区",
                ),
                make_policy(
                    name="第一条启用",
                    ip_operator="in_network",
                    ip_value="10.0.0.0/8",
                    region="核心区",
                ),
                make_policy(
                    name="第二条启用",
                    ip_operator="in_network",
                    ip_value="10.0.0.0/8",
                    device_type="路由器",
                ),
            ],
            self.settings,
        )
        matched = match_discover_policies(matchers, "10.1.1.1", "", "", "")
        self.assertEqual(matched.name, "第一条启用")
        self.assertEqual(matched.region, "核心区")

    def test_fallback_matches_unmatched_device(self):
        matchers = build_discover_policy_matchers(
            [
                make_policy(
                    name="核心网段",
                    ip_operator="in_network",
                    ip_value="10.0.0.0/24",
                ),
                make_policy(
                    name="兜底",
                    match_all=True,
                    region="接入区",
                    device_type="路由器",
                ),
            ],
            self.settings,
        )
        matched = match_discover_policies(matchers, "172.16.0.1", "any", "", "")
        self.assertEqual(matched.name, "兜底")
        self.assertEqual(matched.region, "接入区")
        self.assertEqual(matched.device_type, "路由器")

    def test_preview_returns_match_and_unmatched_message(self):
        policies = [
            make_policy(
                name="核心网段",
                ip_operator="in_network",
                ip_value="192.168.1.0/24",
            )
        ]
        result = preview_discover_policy_match(
            policies, "192.168.1.66", "core", "huawei_vrp", "", self.settings
        )
        self.assertTrue(result["matched"])
        self.assertEqual(result["policy_index"], 0)
        self.assertEqual(result["policy_name"], "核心网段")
        unmatched = preview_discover_policy_match(
            policies, "10.0.0.1", "edge", "huawei_vrp", "", self.settings
        )
        self.assertFalse(unmatched["matched"])
        self.assertIn("未命中任何启用策略", unmatched["message"])


class TestDiscoverPolicyMigration(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://")
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "CREATE TABLE scheduled_tasks ("
                    "id INTEGER PRIMARY KEY, kind VARCHAR(16), name VARCHAR(128), "
                    "discover_region VARCHAR(32) NOT NULL DEFAULT '', "
                    "discover_device_type VARCHAR(32) NOT NULL DEFAULT '')"
                )
            )
            conn.execute(
                text(
                    "CREATE TABLE scheduled_task_discover_policies ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "scheduled_task_id INTEGER NOT NULL, "
                    "name VARCHAR(128) NOT NULL DEFAULT '', "
                    "enabled BOOLEAN NOT NULL DEFAULT 1, "
                    "sort_order INTEGER NOT NULL DEFAULT 0, "
                    "match_all BOOLEAN NOT NULL DEFAULT 0, "
                    "match_mode VARCHAR(8) NOT NULL DEFAULT 'any', "
                    "ip_operator VARCHAR(16) NOT NULL DEFAULT '', "
                    "ip_value VARCHAR(64) NOT NULL DEFAULT '', "
                    "name_operator VARCHAR(16) NOT NULL DEFAULT '', "
                    "name_value VARCHAR(128) NOT NULL DEFAULT '', "
                    "vendor_operator VARCHAR(8) NOT NULL DEFAULT '', "
                    "vendor_value VARCHAR(64) NOT NULL DEFAULT '', "
                    "model_operator VARCHAR(16) NOT NULL DEFAULT '', "
                    "model_value VARCHAR(128) NOT NULL DEFAULT '', "
                    "region VARCHAR(32) NOT NULL DEFAULT '', "
                    "device_type VARCHAR(32) NOT NULL DEFAULT '', "
                    "created_at DATETIME NOT NULL, "
                    "updated_at DATETIME NOT NULL)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO scheduled_tasks (id, kind, name, discover_region, discover_device_type) "
                    "VALUES (1, 'discover', '旧自动发现', '核心区', '交换机'), "
                    "(2, 'backup', '备份任务', '核心区', '交换机'), "
                    "(3, 'discover', '缺少类型', '接入区', '')"
                )
            )

    def test_migrates_legacy_task_to_fallback_and_drops_old_columns(self):
        with self.engine.begin() as conn:
            _migrate_discover_policies(conn)
        with self.engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT scheduled_task_id, name, enabled, sort_order, match_all, "
                    "match_mode, region, device_type "
                    "FROM scheduled_task_discover_policies"
                )
            ).fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(tuple(rows[0]), (1, "历史默认策略", 1, 0, 1, "any", "核心区", "交换机"))
            columns = _table_columns(conn, "scheduled_tasks")
            self.assertNotIn("discover_region", columns)
            self.assertNotIn("discover_device_type", columns)

    def test_migration_is_idempotent(self):
        with self.engine.begin() as conn:
            _migrate_discover_policies(conn)
        with self.engine.begin() as conn:
            _migrate_discover_policies(conn)
        with self.engine.connect() as conn:
            count = conn.execute(
                text("SELECT COUNT(*) FROM scheduled_task_discover_policies")
            ).scalar_one()
            self.assertEqual(count, 1)


if __name__ == "__main__":
    unittest.main()
