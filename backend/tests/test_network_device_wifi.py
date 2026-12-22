"""业务设备清单 WiFi 名称与工单 WiFi 下拉选项测试。"""

from __future__ import annotations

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

from app.api.network_devices import list_wifi_names  # noqa: E402
from app.core.db import Base  # noqa: E402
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
                    wifi_name="OA-WiFi",
                ),
                NetworkDevice(
                    name="交换机B",
                    management_ip="10.0.0.2",
                    device_type="OA",
                    brand_model="H3C",
                    location_tags=["A栋"],
                    wifi_name="OA-WiFi",
                ),
                NetworkDevice(
                    name="交换机C",
                    management_ip="10.0.0.3",
                    device_type="MES",
                    brand_model="H3C",
                    location_tags=["B栋"],
                    wifi_name="",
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

    def test_device_dict_contains_wifi_name(self) -> None:
        device = self.db.query(NetworkDevice).filter_by(name="交换机A").one()
        self.assertEqual(workflow.device_dict(device)["wifi_name"], "OA-WiFi")

    def test_list_wifi_names_returns_distinct_non_empty_sorted(self) -> None:
        self.assertEqual(list_wifi_names(self.db), ["OA-WiFi"])
        self.db.add(
            NetworkDevice(
                name="交换机D",
                management_ip="10.0.0.4",
                device_type="OA",
                brand_model="H3C",
                location_tags=["A栋"],
                wifi_name=" Guest-WiFi ",
            )
        )
        self.db.commit()
        # 返回前统一去除首尾空格并排序
        self.assertEqual(list_wifi_names(self.db), ["Guest-WiFi", "OA-WiFi"])

    def test_validate_wifi_name_requires_registered_name(self) -> None:
        self.assertEqual(workflow.validate_wifi_name(self.db, " OA-WiFi "), "OA-WiFi")
        with self.assertRaises(HTTPException) as ctx:
            workflow.validate_wifi_name(self.db, "未登记WiFi")
        self.assertEqual(ctx.exception.status_code, 400)
        with self.assertRaises(HTTPException):
            workflow.validate_wifi_name(self.db, "  ")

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
