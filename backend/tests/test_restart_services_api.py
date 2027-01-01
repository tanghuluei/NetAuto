"""系统设置页「重启服务」接口测试：仅本地看门狗托管模式可提交重启请求。"""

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

from app.api import settings as settings_api  # noqa: E402
from app.core.runtime_status import (  # noqa: E402
    INSTANCE_TOKEN_ENV,
    watchdog_restart_path,
)


class TestRestartServicesEndpoint(unittest.TestCase):
    def _call(self):
        return settings_api.restart_services(
            request=mock.Mock(),
            admin=SimpleNamespace(username="admin"),
        )

    def test_rejects_non_watchdog_deployment(self) -> None:
        with mock.patch.dict(os.environ, {INSTANCE_TOKEN_ENV: ""}):
            with self.assertRaises(HTTPException) as ctx:
                self._call()
        self.assertEqual(ctx.exception.status_code, 409)

    def test_rejects_when_watchdog_not_running(self) -> None:
        with mock.patch.dict(os.environ, {INSTANCE_TOKEN_ENV: "token"}), mock.patch.object(
            settings_api, "live_watchdog_pid", return_value=None
        ):
            with self.assertRaises(HTTPException) as ctx:
                self._call()
        self.assertEqual(ctx.exception.status_code, 503)

    def test_writes_restart_request_and_system_log(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            os.environ, {INSTANCE_TOKEN_ENV: "token", "LOG_DIR": tmp}
        ), mock.patch.object(
            settings_api, "live_watchdog_pid", return_value=1234
        ), mock.patch.object(settings_api, "write_system_log") as write_log:
            result = self._call()
            self.assertTrue(result["accepted"])
            self.assertEqual(result["services"], ["api", "frontend"])
            path = watchdog_restart_path(Path(tmp))
            self.assertTrue(path.exists())
            stored = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(stored["request_id"], result["request_id"])
            self.assertEqual(stored["services"], ["api", "frontend"])
            self.assertEqual(stored["requested_by"], "admin")
            write_log.assert_called_once()
            args = write_log.call_args.args
            self.assertEqual(args[1], "settings.restart_services")
            self.assertEqual(args[2], "system_setting")


if __name__ == "__main__":
    unittest.main()
