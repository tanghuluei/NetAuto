"""统一时间时区一致性测试。

验证：
- ORM 的 UTCDateTime 在 SQLite 中按无时区 UTC 落库，读取后返回带 UTC 时区的 datetime；
- RADIUS 运行状态等接口数据序列化后带时区偏移；
- 系统日志、业务日志、报表导出与任务日志时间均带时区偏移，历史无时区时间按约定补全。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from fastapi.encoders import jsonable_encoder
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.api import system_logs as system_logs_api  # noqa: E402
from app.core.config import get_settings  # noqa: E402
from app.core.db import Base  # noqa: E402
from app.core.log_setup import (  # noqa: E402
    SYSTEM_LOG_DIR_NAME,
    SYSTEM_LOG_FILENAME,
    append_log,
    close_shared_log_writers,
    read_log,
)
from app.core.timeutil import local_tz  # noqa: E402
from app.models import RadiusRuntimeState  # noqa: E402
from app.radius.runtime import (  # noqa: E402
    get_radius_runtime_status,
    update_radius_runtime_state,
)
from app.services import report_service  # noqa: E402
from app.services.network import deploy_log  # noqa: E402


def _reset_system_log_cache() -> None:
    """清空系统日志文件缓存与合并缓存，避免测试间互相影响。"""
    with system_logs_api._log_cache_lock:
        system_logs_api._log_file_cache.clear()
        system_logs_api._log_load_signature = None
        system_logs_api._log_load_records = []
        system_logs_api._log_load_truncated = False


class TestUtcDateTimeStorage(unittest.TestCase):
    """UTCDateTime 读写行为与 RADIUS 运行状态时间时区测试。"""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        db_path = Path(self.temp_dir.name) / "timezone-test.db"
        self.engine = create_engine(
            f"sqlite:///{db_path.as_posix()}",
            connect_args={"check_same_thread": False},
        )
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(
            bind=self.engine, autoflush=False, expire_on_commit=False
        )
        self.db = self.Session()

    def tearDown(self) -> None:
        self.db.close()
        self.engine.dispose()
        self.temp_dir.cleanup()

    def test_sqlite_stores_naive_utc_and_reads_aware_utc(self) -> None:
        """写入 +08:00 时间时落库为无时区 UTC，读取后返回带 UTC 时区的 datetime。"""
        started_at = datetime(2026, 1, 1, 8, 0, tzinfo=timezone(timedelta(hours=8)))
        update_radius_runtime_state(
            self.db,
            instance_id="tz-instance",
            hostname="host-tz",
            pid=4321,
            bind_host="127.0.0.1",
            auth_port=1812,
            acct_port=1813,
            started_at=started_at,
        )

        raw_started = self.db.execute(
            text("SELECT started_at FROM radius_runtime_states WHERE id = 1")
        ).scalar_one()
        self.assertTrue(str(raw_started).startswith("2026-01-01 00:00:00"))
        self.assertNotIn("+", str(raw_started))

        self.db.expire_all()
        state = self.db.get(RadiusRuntimeState, 1)
        self.assertIsNotNone(state.started_at.tzinfo)
        self.assertEqual(state.started_at.isoformat(), "2026-01-01T00:00:00+00:00")
        self.assertIsNotNone(state.heartbeat_at.tzinfo)
        self.assertEqual(state.heartbeat_at.utcoffset(), timedelta(0))

        status = get_radius_runtime_status(self.db)
        self.assertEqual(status["started_at"].isoformat(), "2026-01-01T00:00:00+00:00")
        self.assertIsNotNone(status["heartbeat_at"].tzinfo)
        # 模拟 FastAPI 响应序列化，确认接口 JSON 中的时间带时区偏移
        encoded = jsonable_encoder(status)
        self.assertTrue(encoded["heartbeat_at"].endswith("+00:00"))
        self.assertEqual(encoded["started_at"], "2026-01-01T00:00:00+00:00")


class TestTextTimeOutputs(unittest.TestCase):
    """系统日志、业务日志、报表与任务日志的时间输出时区测试。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._env_patch = mock.patch.dict(
            os.environ,
            {"LOG_DIR": self._tmp.name, "NETAUTO_LOG_STDOUT_CAPTURED": ""},
        )
        self._env_patch.start()
        get_settings.cache_clear()
        close_shared_log_writers()
        _reset_system_log_cache()

    def tearDown(self) -> None:
        close_shared_log_writers()
        _reset_system_log_cache()
        self._env_patch.stop()
        get_settings.cache_clear()
        self._tmp.cleanup()

    def test_system_logs_normalize_and_sort_by_aware_time(self) -> None:
        """系统日志返回 UTC 带时区时间，并按解析后的 aware 时间倒序。"""
        log_path = (
            get_settings().log_path / SYSTEM_LOG_DIR_NAME / SYSTEM_LOG_FILENAME
        )
        log_path.parent.mkdir(parents=True, exist_ok=True)
        records = [
            # 00:00 UTC
            {"action": "early", "username": "admin", "timestamp": "2026-01-01T08:00:00+08:00"},
            # 01:00 UTC（最新）
            {"action": "latest", "username": "admin", "timestamp": "2026-01-01T01:00:00Z"},
            # 历史无时区记录按 UTC 解释，为 00:30 UTC
            {"action": "legacy", "username": "admin", "timestamp": "2026-01-01T00:30:00"},
        ]
        log_path.write_text(
            "\n".join(json.dumps(item) for item in records),
            encoding="utf-8",
        )
        logs, _ = system_logs_api._load_system_logs()
        self.assertEqual([item["action"] for item in logs], ["latest", "legacy", "early"])

        result = system_logs_api.list_system_logs(
            page=1,
            page_size=10,
            q="",
            action="",
            username="",
            actions="",
            _=None,
        )
        self.assertEqual(
            [item["timestamp"] for item in result["items"]],
            [
                "2026-01-01T01:00:00+00:00",
                "2026-01-01T00:30:00+00:00",
                "2026-01-01T00:00:00+00:00",
            ],
        )

    def test_deploy_log_timestamps_always_include_timezone(self) -> None:
        """业务日志兼容历史无时区时间，并为新写入行附带配置时区偏移。"""
        path = deploy_log.deploy_log_path()
        path.write_text(
            "[2026-01-01 00:00:00] [INFO] 历史业务日志\n",
            encoding="utf-8",
        )
        legacy = deploy_log.read_deploy_log(page=1, page_size=10)["items"][0]
        expected_legacy = datetime(2026, 1, 1, tzinfo=local_tz()).isoformat()
        self.assertEqual(legacy["timestamp"], expected_legacy)
        self.assertIsNotNone(datetime.fromisoformat(legacy["timestamp"]).tzinfo)

        deploy_log.write_deploy_log(
            "mac_whitelist",
            "admin",
            "10.0.0.1:22",
            "success",
            "display header",
            "ok",
        )
        raw_line = path.read_text(encoding="utf-8").splitlines()[0]
        self.assertRegex(
            raw_line,
            r"^\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2}\] \[INFO\]",
        )
        newest = deploy_log.read_deploy_log(page=1, page_size=10)["items"][0]
        parsed = datetime.fromisoformat(newest["timestamp"])
        self.assertIsNotNone(parsed.tzinfo)
        self.assertNotEqual(parsed.utcoffset(), None)

    def test_report_format_time_includes_timezone_offset(self) -> None:
        """报表与导出时间按配置时区格式化并附带 %z 偏移。"""
        expected = (
            datetime(2026, 1, 1, tzinfo=timezone.utc)
            .astimezone(local_tz())
            .strftime("%Y-%m-%d %H:%M:%S %z")
        )
        self.assertEqual(
            report_service._format_time(datetime(2026, 1, 1, tzinfo=timezone.utc)),
            expected,
        )
        self.assertEqual(report_service._format_time("2026-01-01T00:00:00Z"), expected)
        # 历史无时区字符串按 UTC 解释
        self.assertEqual(
            report_service._format_time("2026-01-01T00:00:00"), expected
        )
        self.assertEqual(report_service._format_time(None), "")
        self.assertEqual(report_service._format_time("not-a-time"), "not-a-time")

    def test_task_log_line_prefix_includes_timezone_offset(self) -> None:
        """任务执行日志行前缀附带时区偏移，确保文本日志时间无歧义。"""
        rel = "task/timezone/2026-01-01_00-00-00/task_1/target_1.log"
        append_log(rel, "时区测试")
        first_line = read_log(rel).splitlines()[0]
        self.assertRegex(
            first_line,
            r"^\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2}\] 时区测试$",
        )


if __name__ == "__main__":
    unittest.main()
