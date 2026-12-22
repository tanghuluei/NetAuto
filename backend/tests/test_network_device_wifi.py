"""业务设备清单 WiFi 名称与工单 WiFi 下拉选项测试。"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from fastapi import HTTPException  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from app.api.network_devices import list_devices, list_wifi_names  # noqa: E402
from app.core.db import Base, _migrate_device_wifi_names  # noqa: E402
from app.models import InternationalRequest, MacWhitelist, NetworkDevice, User  # noqa: E402
from app.schemas_network import InternationalPayload, MacWhitelistPayload  # noqa: E402
from app.services.network import workflow  # noqa: E402


class NetworkDeviceWifiTest(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine("sqlite://")
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine, autoflush=False, expire_on_commit=False)
        self.db = self.Session()
        self.user = User(
            username="admin",
            full_name="管理员",
            hashed_password="x",
            role="admin",
            is_active=True,
        )
        self.db.add(self.user)
        self.db.add_all(
            [
                NetworkDevice(
                    name="交换机A",
                    management_ip="10.0.0.1",
                    device_type="OA",
                    brand_model="H3C",
                    location_tags=["A栋"],
                    wifi_names=["OA-WiFi", "Guest-WiFi"],
                ),
                NetworkDevice(
                    name="交换机B",
                    management_ip="10.0.0.2",
                    device_type="OA",
                    brand_model="H3C",
                    location_tags=["A栋"],
                    wifi_names=["OA-WiFi"],
                ),
                NetworkDevice(
                    name="交换机C",
                    management_ip="10.0.0.3",
                    device_type="MES",
                    brand_model="H3C",
                    location_tags=["B栋"],
                    wifi_names=[],
                ),
            ]
        )
        self.db.commit()
        self.audit_patch = mock.patch.object(workflow, "audit")
        self.audit_patch.start()

    def tearDown(self) -> None:
        self.audit_patch.stop()
        self.db.close()
        self.engine.dispose()

    def test_device_dict_contains_wifi_names(self) -> None:
        device = self.db.query(NetworkDevice).filter_by(name="交换机A").one()
        self.assertEqual(
            workflow.device_dict(device)["wifi_names"], ["OA-WiFi", "Guest-WiFi"]
        )

    def test_list_wifi_names_returns_distinct_non_empty_sorted(self) -> None:
        self.assertEqual(list_wifi_names(self.db), ["Guest-WiFi", "OA-WiFi"])
        self.db.add(
            NetworkDevice(
                name="交换机D",
                management_ip="10.0.0.4",
                device_type="OA",
                brand_model="H3C",
                location_tags=["A栋"],
                wifi_names=[" Guest-WiFi ", "MES-WiFi"],
            )
        )
        self.db.commit()
        # 汇总所有设备的多值列表，去除首尾空格、去重并排序
        self.assertEqual(
            list_wifi_names(self.db), ["Guest-WiFi", "MES-WiFi", "OA-WiFi"]
        )

    def test_list_devices_filters_by_one_of_multiple_wifi_names(self) -> None:
        devices = list_devices(wifi_name="Guest-WiFi", db=self.db, _=self.user)
        self.assertEqual([item["name"] for item in devices], ["交换机A"])
        devices = list_devices(wifi_name="MES-WiFi", db=self.db, _=self.user)
        self.assertEqual(devices, [])

    def test_migrate_single_wifi_name_column_to_list(self) -> None:
        engine = create_engine("sqlite://")
        with engine.begin() as connection:
            connection.exec_driver_sql(
                "CREATE TABLE network_devices ("
                "id INTEGER PRIMARY KEY, "
                "wifi_name VARCHAR(128) NOT NULL DEFAULT '')"
            )
            connection.exec_driver_sql(
                "INSERT INTO network_devices (id, wifi_name) VALUES "
                "(1, 'OA-WiFi'), (2, ''), (3, ' Guest-WiFi ')"
            )
            connection.exec_driver_sql(
                "ALTER TABLE network_devices ADD COLUMN wifi_names JSON"
            )
            _migrate_device_wifi_names(connection)
            rows = connection.exec_driver_sql(
                "SELECT id, wifi_names FROM network_devices ORDER BY id"
            ).fetchall()
            self.assertEqual(
                [json.loads(row[1]) for row in rows],
                [["OA-WiFi"], [], ["Guest-WiFi"]],
            )
            columns = {
                row[1]
                for row in connection.exec_driver_sql(
                    "PRAGMA table_info(network_devices)"
                ).fetchall()
            }
            self.assertNotIn("wifi_name", columns)
            self.assertIn("wifi_names", columns)
        engine.dispose()

    def test_validate_wifi_name_requires_registered_name(self) -> None:
        self.assertEqual(workflow.validate_wifi_name(self.db, " OA-WiFi "), "OA-WiFi")
        with self.assertRaises(HTTPException) as ctx:
            workflow.validate_wifi_name(self.db, "未登记WiFi")
        self.assertEqual(ctx.exception.status_code, 400)
        with self.assertRaises(HTTPException):
            workflow.validate_wifi_name(self.db, "  ")

    def test_validate_wifi_name_accepts_any_name_in_device_list(self) -> None:
        self.assertEqual(workflow.validate_wifi_name(self.db, "Guest-WiFi"), "Guest-WiFi")

    def test_validate_wifi_name_allows_unchanged_history_value(self) -> None:
        # 历史被驳回工单原 WiFi 名称未修改时允许保留，避免设备清单调整后无法重新提交
        self.assertEqual(
            workflow.validate_wifi_name(self.db, "历史WiFi", current="历史WiFi"),
            "历史WiFi",
        )
        with self.assertRaises(HTTPException):
            workflow.validate_wifi_name(self.db, "历史WiFi", current="其他WiFi")

    def test_create_request_uses_registered_wifi_name(self) -> None:
        payload = MacWhitelistPayload(
            mac_address="AA:BB:CC:DD:EE:01",
            user_name="张三",
            biz_type="OA",
            locations=["A栋"],
            wifi_name="OA-WiFi",
        )
        item = workflow.create_request(self.db, "mac_whitelist", payload, self.user)
        self.assertIsInstance(item, MacWhitelist)
        self.assertEqual(item.wifi_name, "OA-WiFi")

        bad = MacWhitelistPayload(
            mac_address="AA:BB:CC:DD:EE:02",
            user_name="李四",
            biz_type="OA",
            locations=["A栋"],
            wifi_name="未登记WiFi",
        )
        with self.assertRaises(HTTPException):
            workflow.create_request(self.db, "mac_whitelist", bad, self.user)

    def test_create_international_request_rejects_unregistered_wifi(self) -> None:
        payload = InternationalPayload(
            mac_address="AA:BB:CC:DD:EE:03",
            biz_type="OA",
            locations=["A栋"],
            wifi_name="未登记WiFi",
        )
        with self.assertRaises(HTTPException):
            workflow.create_request(self.db, "international", payload, self.user)
        self.assertEqual(self.db.query(InternationalRequest).count(), 0)


if __name__ == "__main__":
    unittest.main()
