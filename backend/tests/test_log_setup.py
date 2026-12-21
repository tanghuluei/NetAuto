"""日志最新置顶写入、轮转与多进程安全单元测试。"""

from __future__ import annotations

import io
import logging
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core import log_setup  # noqa: E402
from app.core.config import get_settings  # noqa: E402
from app.core.log_setup import (  # noqa: E402
    NewestFirstLogWriter,
    _RotationPolicy,
    append_log,
    app_log_path,
    build_app_file_handler,
    build_app_formatter,
    close_shared_log_writers,
    prepend_file_text,
    read_log,
    write_log,
)


class TestNewestFirstLogs(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._env_patch = mock.patch.dict(
            os.environ, {"LOG_DIR": self._tmp.name, "NETAUTO_LOG_STDOUT_CAPTURED": ""}
        )
        self._env_patch.start()
        get_settings.cache_clear()
        close_shared_log_writers()

    def tearDown(self) -> None:
        close_shared_log_writers()
        self._env_patch.stop()
        get_settings.cache_clear()
        self._tmp.cleanup()

    def test_logging_handler_puts_newest_record_at_top(self) -> None:
        handler = build_app_file_handler()
        handler.setFormatter(build_app_formatter())
        logger = logging.getLogger("netauto.test.newest_first")
        previous_handlers = list(logger.handlers)
        previous_propagate = logger.propagate
        logger.handlers = [handler]
        logger.propagate = False
        logger.setLevel(logging.INFO)
        try:
            logger.info("第一条日志")
            logger.info("第二条日志")
            handler.flush()
        finally:
            logger.handlers = previous_handlers
            logger.propagate = previous_propagate
            handler.close()

        text = app_log_path().read_text(encoding="utf-8")
        lines = [line for line in text.splitlines() if line.strip()]
        self.assertEqual(len(lines), 2)
        self.assertIn("第二条日志", lines[0])
        self.assertIn("第一条日志", lines[1])

    def test_writer_reverses_batch_but_keeps_multiline_record_order(self) -> None:
        path = app_log_path()
        writer = NewestFirstLogWriter(path, flush_interval=10.0)
        writer.write("记录A\n堆栈A1\n堆栈A2\n")
        writer.write("记录B\n")
        writer.flush()
        text = path.read_text(encoding="utf-8")
        self.assertEqual(text, "记录B\n记录A\n堆栈A1\n堆栈A2\n")

    def test_task_log_new_entry_at_top_and_block_lines_keep_order(self) -> None:
        rel = "task/batch_deploy/2026-01-01_00-00-00/task_1/target_1.log"
        write_log(rel, "", append=False)
        append_log(rel, "第一行\n第二行")
        append_log(rel, "新事件")
        text = read_log(rel)
        lines = text.splitlines()
        self.assertEqual(len(lines), 3)
        self.assertRegex(lines[0], r"^\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\] 新事件$")
        self.assertTrue(lines[1].endswith("第一行"))
        self.assertTrue(lines[2].endswith("第二行"))

    def test_size_rotation_creates_unique_backups_and_keeps_count(self) -> None:
        path = app_log_path()
        policy = _RotationPolicy(
            mode="size",
            when="midnight",
            monthly=False,
            max_bytes=64,
            backup_count=2,
        )
        writer = NewestFirstLogWriter(path, rotation=policy, flush_interval=10.0)
        for index in range(4):
            writer.write(f"line-{index}-" + "x" * 30 + "\n")
            writer.flush()
        active = path.read_text(encoding="utf-8")
        self.assertTrue(active.startswith("line-3-"))
        backups = sorted(
            item for item in path.parent.glob(f"{path.name}.*") if item.is_file()
        )
        self.assertEqual(len(backups), 2)
        backup_texts = [item.read_text(encoding="utf-8") for item in backups]
        joined = "".join(backup_texts)
        self.assertIn("line-2-", joined)
        self.assertIn("line-1-", joined)
        self.assertNotIn("line-0-", joined)

    def test_prepend_file_text_with_threads_keeps_all_lines(self) -> None:
        import threading

        path = app_log_path()
        errors: list[Exception] = []

        def worker(prefix: str) -> None:
            try:
                for index in range(30):
                    prepend_file_text(path, f"{prefix}-{index}\n")
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(f"t{n}",)) for n in range(3)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(len(lines), 90)
        self.assertEqual(len(set(lines)), 90)
        # 每个线程内部写入顺序应为最新在上
        for prefix in ("t0", "t1", "t2"):
            positions = [lines.index(f"{prefix}-{index}") for index in range(30)]
            # 序号越大越新，在文件中的位置越小（越靠上）
            self.assertEqual(positions, sorted(positions, reverse=True))
            self.assertLess(positions[29], positions[0])

    def test_watchdog_pipe_capture_writes_newest_output_on_top(self) -> None:
        from app.watchdog import LocalStack, backend_app_log_path

        logger = logging.getLogger("netauto.test.local_stack_capture")
        logger.handlers = [logging.NullHandler()]
        logger.propagate = False
        stack = LocalStack(logger)
        proc = stack._start(
            "测试进程",
            [
                sys.executable,
                "-c",
                "print('first-line'); print('second-line')",
            ],
            BACKEND_DIR,
            backend_app_log_path(),
            stdout_captured_to_app=True,
        )
        proc.close()
        text = backend_app_log_path().read_text(encoding="utf-8")
        lines = [line for line in text.splitlines() if line.strip()]
        self.assertEqual(lines[:2], ["second-line", "first-line"])

    def test_watchdog_pipe_groups_multiline_log_record(self) -> None:
        from app.watchdog import LocalStack, backend_app_log_path

        logger = logging.getLogger("netauto.test.local_stack_multiline")
        logger.handlers = [logging.NullHandler()]
        logger.propagate = False
        script = (
            "import logging\n"
            "logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')\n"
            "logging.info('第一行\\n堆栈第二行\\n堆栈第三行')\n"
            "logging.info('最新一条')\n"
        )
        stack = LocalStack(logger)
        proc = stack._start(
            "多行日志进程",
            [sys.executable, "-c", script],
            BACKEND_DIR,
            backend_app_log_path(),
            stdout_captured_to_app=True,
        )
        proc.close()
        lines = [
            line
            for line in backend_app_log_path().read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        # 最新记录在最上方，且多行记录内部行序保持不变
        self.assertIn("最新一条", lines[0])
        self.assertIn("第一行", lines[1])
        self.assertIn("堆栈第二行", lines[2])
        self.assertIn("堆栈第三行", lines[3])

    def test_deploy_log_puts_newest_entry_on_top_and_reads_newest_first(self) -> None:
        from app.services.network import deploy_log

        runtime = mock.Mock(log_max_bytes=1024 * 1024, log_backup_count=2)
        with mock.patch(
            "app.services.settings_service.get_runtime_settings", return_value=runtime
        ):
            deploy_log.write_deploy_log("mac_whitelist", "admin", "10.0.0.1", "success", "cmd1", "first")
            deploy_log.write_deploy_log("ip_binding", "admin", "10.0.0.2", "failed", "cmd2", "second")
        path = deploy_log.deploy_log_path()
        raw_lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertIn("second", raw_lines[0])
        self.assertIn("first", raw_lines[1])
        result = deploy_log.read_deploy_log(page=1, page_size=10)
        self.assertEqual(result["total"], 2)
        self.assertIn("second", result["items"][0]["message"])
        self.assertIn("first", result["items"][1]["message"])

    def test_deploy_log_rotation_keeps_backup_count(self) -> None:
        from app.services.network import deploy_log

        runtime = mock.Mock(log_max_bytes=1024, log_backup_count=2)
        with mock.patch(
            "app.services.settings_service.get_runtime_settings", return_value=runtime
        ):
            for index in range(5):
                deploy_log.write_deploy_log(
                    "mac_whitelist",
                    "admin",
                    "10.0.0.1",
                    "success",
                    "cmd",
                    "x" * 400 + str(index),
                )
        path = deploy_log.deploy_log_path()
        backups = sorted(
            item for item in path.parent.glob(f"{path.name}.*") if item.is_file()
        )
        self.assertEqual(len(backups), 2)

    def test_cross_process_writes_share_log_without_corruption(self) -> None:
        path = app_log_path()
        script = (
            "import sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "from pathlib import Path\n"
            "from app.core.log_setup import prepend_file_text\n"
            "prefix = sys.argv[2]\n"
            "target = Path(sys.argv[3])\n"
            "for i in range(20):\n"
            "    prepend_file_text(target, f'{prefix}-{i}\\n')\n"
        )
        env = os.environ.copy()
        env["PYTHONPATH"] = str(BACKEND_DIR)
        procs = [
            subprocess.Popen(
                [sys.executable, "-c", script, str(BACKEND_DIR), prefix, str(path)],
                env=env,
            )
            for prefix in ("p1", "p2")
        ]
        for proc in procs:
            self.assertEqual(proc.wait(timeout=30), 0)
        lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(len(lines), 40)
        self.assertEqual(len(set(lines)), 40)
        for prefix in ("p1", "p2"):
            positions = [lines.index(f"{prefix}-{index}") for index in range(20)]
            self.assertEqual(positions, sorted(positions, reverse=True))


if __name__ == "__main__":
    unittest.main()
