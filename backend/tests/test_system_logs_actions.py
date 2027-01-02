"""系统日志白名单 actions 过滤单元测试。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.api import system_logs  # noqa: E402


def _log(action: str, index: int) -> dict:
    return {
        "action": action,
        "username": "admin",
        "target_type": "device",
        "detail": {"index": index},
        "ip": "127.0.0.1",
        "timestamp": f"2026-01-01T00:00:0{index}Z",
    }


class TestSystemLogsActionsFilter(unittest.TestCase):
    def test_actions_whitelist_filters_before_pagination(self) -> None:
        """白名单过滤发生在分页前，total 与 items 口径一致。"""
        logs = [
            _log("template.generate", 1),
            _log("login", 2),
            _log("device.create", 3),
            _log("collector.run", 4),
            _log("device.update", 5),
        ]
        with mock.patch.object(system_logs, "_load_system_logs", return_value=(logs, False)):
            result = system_logs.list_system_logs(
                page=1,
                page_size=2,
                actions="login,device.create,device.update",
                _=None,
            )
        self.assertEqual(result["total"], 3)
        self.assertEqual([item["action"] for item in result["items"]], ["login", "device.create"])
        self.assertFalse(result["truncated"])
        # 接口输出时间统一规范为带 UTC 时区偏移的 ISO 字符串
        self.assertEqual(result["items"][0]["timestamp"], "2026-01-01T00:00:02+00:00")

    def test_empty_actions_keeps_original_behavior(self) -> None:
        """未传 actions 时不过滤，保持原有分页行为。"""
        logs = [_log("template.generate", 1), _log("login", 2)]
        with mock.patch.object(system_logs, "_load_system_logs", return_value=(logs, True)):
            result = system_logs.list_system_logs(page=1, page_size=10, actions="", _=None)
        self.assertEqual(result["total"], 2)
        self.assertEqual(len(result["items"]), 2)
        self.assertTrue(result["truncated"])


if __name__ == "__main__":
    unittest.main()
