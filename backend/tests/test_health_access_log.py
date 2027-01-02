"""API 健康检查访问日志汇总单元测试（仅依赖标准库与 app.core.health_access_log）。"""

from __future__ import annotations

import logging
import sys
import time
import unittest
from pathlib import Path

# 允许从 backend 目录或项目根目录直接发现测试
BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.health_access_log import HealthAccessSummary  # noqa: E402


class _CaptureHandler(logging.Handler):
    """收集日志记录供断言使用的内存处理器。"""

    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


class TestHealthAccessSummary(unittest.TestCase):
    def setUp(self) -> None:
        # 使用独立日志器名称，避免影响 uvicorn.access 或其他测试
        self.access_logger = logging.getLogger("netauto.test.access")
        self.report_logger = logging.getLogger("netauto.test.health_report")
        for logger in (self.access_logger, self.report_logger):
            logger.handlers.clear()
            logger.setLevel(logging.INFO)
            logger.propagate = False
        self.access_handler = _CaptureHandler()
        self.report_handler = _CaptureHandler()
        self.access_logger.addHandler(self.access_handler)
        self.report_logger.addHandler(self.report_handler)
        self.summary = HealthAccessSummary(
            interval_seconds=3600.0,
            access_logger_name=self.access_logger.name,
            report_logger_name=self.report_logger.name,
        )
        self.summary.attach()

    def tearDown(self) -> None:
        self.summary.stop()
        self.summary.detach()
        self.access_logger.handlers.clear()
        self.report_logger.handlers.clear()

    def _emit_access(self, method: str, path: str, status: int = 200) -> None:
        record = logging.LogRecord(
            self.access_logger.name,
            logging.INFO,
            __file__,
            1,
            '%s - "%s %s HTTP/%s" %d',
            ("127.0.0.1:51095", method, path, "1.1", status),
            None,
        )
        self.access_logger.handle(record)

    def test_health_access_logs_are_filtered_and_summarized(self) -> None:
        self._emit_access("GET", "/health", 200)
        self._emit_access("GET", "/health?probe=1", 200)
        self._emit_access("GET", "/health", 503)
        # /health 记录均不逐条输出，其他接口日志保持原样
        self.assertEqual(self.access_handler.records, [])
        self._emit_access("GET", "/api/devices", 200)
        self.assertEqual(len(self.access_handler.records), 1)
        self.assertIn("/api/devices", self.access_handler.records[0].getMessage())

        stats = self.summary.flush()
        self.assertIsNotNone(stats)
        self.assertEqual(stats.total, 3)
        self.assertEqual(stats.ok, 2)
        self.assertEqual(stats.errors, 1)
        self.assertEqual(stats.status_counts, {200: 2, 503: 1})
        # 异常记录包含发生时间与状态码
        self.assertEqual(len(stats.anomalies), 1)
        anomaly_stamp, anomaly_status = stats.anomalies[0]
        self.assertRegex(anomaly_stamp, r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2}$")
        self.assertEqual(anomaly_status, 503)
        self.assertEqual(len(self.report_handler.records), 1)
        message = self.report_handler.records[0].getMessage()
        self.assertIn("[最近 1 小时] 探测 3 次，正常 2 次，异常 1 次", message)
        self.assertIn(f"异常时间：{anomaly_stamp}（HTTP 503）", message)
        # 正常请求不写入异常时间明细
        self.assertNotIn("HTTP 200）", message)
        # 汇总后计数清零，无新请求再次 flush 不重复输出
        self.assertIsNone(self.summary.flush())
        self.assertEqual(len(self.report_handler.records), 1)

    def test_post_health_is_not_filtered(self) -> None:
        self._emit_access("POST", "/health", 405)
        self.assertEqual(len(self.access_handler.records), 1)
        self.assertIsNone(self.summary.flush())

    def test_background_thread_reports_periodically(self) -> None:
        self.summary.interval_seconds = 0.03
        self._emit_access("GET", "/health", 200)
        self.summary.start()
        try:
            deadline = time.monotonic() + 1.5
            while not self.report_handler.records and time.monotonic() < deadline:
                time.sleep(0.02)
        finally:
            self.summary.stop()
        self.assertEqual(len(self.report_handler.records), 1)
        self.assertIn(
            "探测 1 次，正常 1 次，异常 0 次",
            self.report_handler.records[0].getMessage(),
        )


if __name__ == "__main__":
    unittest.main()
