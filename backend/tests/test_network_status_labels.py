"""业务工单状态中文标签测试。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.services.network.status_labels import (  # noqa: E402
    request_display_status,
    request_status_label,
    task_status_label,
)
from app.services.network import deploy_log, workflow  # noqa: E402


class _FakeRequest:
    def __init__(self, status: str, undo_status: str = ""):
        self.id = 1
        self.status = status
        self.undo_status = undo_status
        self.undo_task_id = None
        self.undone_at = None
        self.reason = ""
        self.applicant_id = 1
        self.applicant_name = ""
        self.approver_id = None
        self.approver_name = ""
        self.approval_comment = ""
        self.approved_at = None
        self.deploy_message = ""
        self.deploy_log = []
        self.created_at = None
        self.updated_at = None
        self.mac_address = "AA-BB-CC-DD-EE-FF"
        self.user_name = "测试"
        self.biz_type = "OA"
        self.locations = ["A栋"]
        self.wifi_name = "OA-WiFi"


class NetworkStatusLabelsTestCase(unittest.TestCase):
    def test_request_status_labels_are_chinese(self) -> None:
        expected = {
            "pending": "待审批",
            "approved": "待下发",
            "deploying": "下发中",
            "deployed": "已生效",
            "failed": "下发失败",
            "rejected": "已驳回",
        }
        for code, label in expected.items():
            self.assertEqual(request_status_label(code), label)

    def test_undo_status_takes_priority_and_is_chinese(self) -> None:
        self.assertEqual(request_status_label("deployed", "undone"), "已撤销")
        self.assertEqual(request_status_label("failed", "undoing"), "撤销中")
        self.assertEqual(request_status_label("deployed", "undo_failed"), "撤销失败")
        self.assertEqual(request_display_status(_FakeRequest("deployed", "undone")), "已撤销")
        self.assertEqual(request_status_label("deployed"), "已生效")

    def test_task_and_result_status_labels_are_chinese(self) -> None:
        self.assertEqual(task_status_label("success"), "成功")
        self.assertEqual(task_status_label("partial"), "部分成功")
        self.assertEqual(task_status_label("failed"), "失败")
        self.assertEqual(task_status_label("pending"), "等待执行")
        self.assertEqual(task_status_label("cancelled"), "已取消")

    def test_request_dict_exposes_chinese_status_labels(self) -> None:
        data = workflow.request_dict(_FakeRequest("deployed", "undone"), "mac_whitelist")
        self.assertEqual(data["status_label"], "已撤销")
        self.assertEqual(data["undo_status_label"], "已撤销")

    def test_deploy_log_parser_provides_chinese_status_label(self) -> None:
        line = (
            "[2026-01-01 00:00:00] [INFO] [mac_whitelist] "
            "operator=admin device=10.0.0.1:22 status=success "
            "command='show run' message='执行成功'"
        )
        item = deploy_log._parse_deploy_log_line(line)
        self.assertEqual(item["status"], "success")
        self.assertEqual(item["status_label"], "成功")
        failed = deploy_log._parse_deploy_log_line(line.replace("status=success", "status=failed"))
        self.assertEqual(failed["status_label"], "失败")


if __name__ == "__main__":
    unittest.main()
