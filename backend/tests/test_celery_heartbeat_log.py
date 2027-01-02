"""Celery Beat 心跳任务日志汇总单元测试（仅依赖标准库与服务日志模块）。"""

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

from app.core import celery_heartbeat_log  # noqa: E402
from app.core.celery_heartbeat_log import (  # noqa: E402
    CELERY_HEARTBEAT_LOGGERS,
    HeartbeatTaskLogFilter,
    CeleryHeartbeatSummary,
    install_celery_heartbeat_log_filter,
)


class _CaptureHandler(logging.Handler):
    """收集日志记录供断言使用的内存处理器。"""

    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


class TestCeleryHeartbeatSummary(unittest.TestCase):
    def setUp(self) -> None:
        self.report_logger = logging.getLogger("netauto.test.celery_heartbeat_report")
        self.report_logger.handlers.clear()
        self.report_logger.setLevel(logging.INFO)
        self.report_logger.propagate = False
        self.report_handler = _CaptureHandler()
        self.report_logger.addHandler(self.report_handler)
        self.summary = CeleryHeartbeatSummary(
            interval_seconds=3600.0,
            report_logger_name=self.report_logger.name,
        )

    def tearDown(self) -> None:
        self.summary.stop()
        self.report_logger.handlers.clear()

    def test_success_and_failure_are_summarized_hourly_with_failure_times(self) -> None:
        for _ in range(2):
            self.summary.record_success()
        self.summary.record_failure("写入心跳失败：connection refused")
        # 汇总前不逐条输出
        self.assertEqual(self.report_handler.records, [])

        stats = self.summary.flush()
        self.assertIsNotNone(stats)
        self.assertEqual(stats.total, 3)
        self.assertEqual(stats.ok, 2)
        self.assertEqual(stats.errors, 1)
        self.assertEqual(len(stats.anomalies), 1)
        stamp, reason = stats.anomalies[0]
        self.assertRegex(stamp, r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2}$")
        self.assertIn("写入心跳失败", reason)

        self.assertEqual(len(self.report_handler.records), 1)
        message = self.report_handler.records[0].getMessage()
        self.assertIn("[最近 1 小时] 探测 3 次，正常 2 次，异常 1 次", message)
        self.assertIn(f"异常时间：{stamp}（{reason}）", message)
        # 汇总后计数清零，无新心跳时不再输出
        self.assertIsNone(self.summary.flush())
        self.assertEqual(len(self.report_handler.records), 1)

    def test_all_success_summary_has_no_anomaly_detail(self) -> None:
        self.summary.record_success()
        self.summary.flush()
        message = self.report_handler.records[0].getMessage()
        self.assertIn("[最近 1 小时] 探测 1 次，正常 1 次，异常 0 次", message)
        self.assertNotIn("异常时间", message)

    def test_background_thread_reports_periodically(self) -> None:
        self.summary.interval_seconds = 0.03
        self.summary.record_success()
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

    def test_record_result_routes_to_global_summary(self) -> None:
        global_summary = CeleryHeartbeatSummary(
            interval_seconds=3600.0,
            report_logger_name=self.report_logger.name,
        )
        previous = celery_heartbeat_log._controller
        celery_heartbeat_log._controller = global_summary
        try:
            celery_heartbeat_log.record_celery_heartbeat_result(True)
            celery_heartbeat_log.record_celery_heartbeat_result(False, "Redis 不可用")
        finally:
            celery_heartbeat_log.shutdown_celery_heartbeat_summary()
            celery_heartbeat_log._controller = previous
        # shutdown 只停止线程，不触发 flush，这里手动取出累计结果
        stats = global_summary.flush()
        self.assertIsNotNone(stats)
        self.assertEqual((stats.total, stats.ok, stats.errors), (2, 1, 1))
        self.assertEqual(stats.anomalies[0][1], "Redis 不可用")


class TestHeartbeatTaskLogFilter(unittest.TestCase):
    def test_filter_drops_only_heartbeat_task_logs(self) -> None:
        heartbeat = HeartbeatTaskLogFilter()
        beat_record = logging.LogRecord(
            "celery.beat",
            logging.INFO,
            __file__,
            1,
            "Scheduler: Sending due task beat-heartbeat (beat.heartbeat)",
            None,
            None,
        )
        self.assertFalse(heartbeat.filter(beat_record))

        # Celery Worker 接收任务日志使用 dict 参数格式化
        received_record = logging.LogRecord(
            "celery.worker.strategy",
            logging.INFO,
            __file__,
            1,
            "Task %(name)s[%(id)s] received",
            {"name": "beat.heartbeat", "id": "abc"},
            None,
        )
        self.assertFalse(heartbeat.filter(received_record))

        other_record = logging.LogRecord(
            "celery.app.trace",
            logging.INFO,
            __file__,
            1,
            "Task %(name)s[%(id)s] succeeded in %(runtime)ss",
            {"name": "scheduled_tasks.check", "id": "abc", "runtime": 0.1},
            None,
        )
        self.assertTrue(heartbeat.filter(other_record))

        # 心跳任务自身抛出的 ERROR 日志必须放行，不能把异常吞掉
        error_record = logging.LogRecord(
            "celery.app.trace",
            logging.ERROR,
            __file__,
            1,
            "Task %(name)s[%(id)s] raised unexpected: RuntimeError('boom')",
            {"name": "beat.heartbeat", "id": "abc"},
            None,
        )
        self.assertTrue(heartbeat.filter(error_record))

    def test_install_filter_on_celery_loggers(self) -> None:
        saved: list[tuple[logging.Logger, list[logging.Handler], bool, int]] = []
        handler = _CaptureHandler()
        try:
            for name in CELERY_HEARTBEAT_LOGGERS:
                logger = logging.getLogger(name)
                saved.append(
                    (logger, list(logger.handlers), logger.propagate, logger.level)
                )
                logger.handlers = [handler]
                logger.propagate = False
                logger.setLevel(logging.INFO)
            install_celery_heartbeat_log_filter()
            install_celery_heartbeat_log_filter()  # 幂等，不重复挂载
            for name in CELERY_HEARTBEAT_LOGGERS:
                logger = logging.getLogger(name)
                filters = [
                    item
                    for item in logger.filters
                    if isinstance(item, HeartbeatTaskLogFilter)
                ]
                self.assertEqual(len(filters), 1)

            logging.getLogger("celery.beat").info(
                "Scheduler: Sending due task beat-heartbeat (beat.heartbeat)"
            )
            logging.getLogger("celery.app.trace").info(
                "Task %(name)s[%(id)s] succeeded in %(runtime)ss",
                {"name": "beat.heartbeat", "id": "abc", "runtime": 0.01},
            )
            logging.getLogger("celery.app.trace").info(
                "Task %(name)s[%(id)s] succeeded in %(runtime)ss",
                {"name": "logs.cleanup", "id": "def", "runtime": 0.01},
            )
            messages = [record.getMessage() for record in handler.records]
            self.assertEqual(len(messages), 1)
            self.assertIn("logs.cleanup", messages[0])
        finally:
            for logger, handlers, propagate, level in saved:
                logger.filters = [
                    item
                    for item in logger.filters
                    if not isinstance(item, HeartbeatTaskLogFilter)
                ]
                logger.handlers = handlers
                logger.propagate = propagate
                logger.setLevel(level)


if __name__ == "__main__":
    unittest.main()
