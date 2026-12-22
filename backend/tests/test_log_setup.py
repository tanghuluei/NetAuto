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
    build_log_formatter,
    build_service_file_handler,
    cleanup_old_logs,
    close_shared_log_writers,
    load_shared_rotation_policy,
    prepend_file_text,
    publish_rotation_policy,
    publish_rotation_policy_from_settings,
    read_log,
    rotation_policy_file,
    service_log_path,
    setup_logging,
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
        handler = build_service_file_handler()
        handler.setFormatter(build_log_formatter())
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

        text = service_log_path().read_text(encoding="utf-8")
        lines = [line for line in text.splitlines() if line.strip()]
        self.assertEqual(len(lines), 2)
        self.assertIn("第二条日志", lines[0])
        self.assertIn("第一条日志", lines[1])

    def test_writer_reverses_batch_but_keeps_multiline_record_order(self) -> None:
        path = service_log_path()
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
        path = service_log_path()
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
            item for item in path.parent.glob(f"{path.stem}_*{path.suffix}") if item.is_file()
        )
        self.assertEqual(len(backups), 2)
        for backup in backups:
            # 轮转备份使用“源日志名_时间戳.log”，如 api_2026-12-22_00-15-47.log
            self.assertRegex(
                backup.name,
                r"^api_\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}(?:_\d+)?\.log$",
            )
        backup_texts = [item.read_text(encoding="utf-8") for item in backups]
        joined = "".join(backup_texts)
        self.assertIn("line-2-", joined)
        self.assertIn("line-1-", joined)
        self.assertNotIn("line-0-", joined)

    def test_log_rotation_period_supports_daily(self) -> None:
        # 设置页新增“每天”周期：daily 映射为按日期分桶（每天 00:00 轮转）
        self.assertEqual(log_setup._resolve_when("daily"), ("midnight", False))
        runtime = mock.Mock(
            log_rotation="time",
            log_when="daily",
            log_max_bytes=1024 * 1024,
            log_backup_count=7,
        )
        policy = log_setup._rotation_policy_from_settings(runtime)
        self.assertEqual(policy.when, "midnight")
        self.assertFalse(policy.monthly)
        # 同一天内分桶相同，跨天分桶变化触发轮转
        from datetime import datetime

        from app.core.timeutil import local_tz

        same_day_a = datetime(2026, 12, 22, 0, 0, 1, tzinfo=local_tz()).timestamp()
        same_day_b = datetime(2026, 12, 22, 23, 59, 59, tzinfo=local_tz()).timestamp()
        next_day = datetime(2026, 12, 23, 0, 0, 1, tzinfo=local_tz()).timestamp()
        self.assertEqual(
            log_setup._rotation_time_bucket(same_day_a, policy.when, policy.monthly),
            log_setup._rotation_time_bucket(same_day_b, policy.when, policy.monthly),
        )
        self.assertNotEqual(
            log_setup._rotation_time_bucket(same_day_b, policy.when, policy.monthly),
            log_setup._rotation_time_bucket(next_day, policy.when, policy.monthly),
        )

    def test_prepend_file_text_with_threads_keeps_all_lines(self) -> None:
        import threading

        path = service_log_path()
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
        from app.watchdog import LocalStack, backend_service_log_path

        logger = logging.getLogger("netauto.test.local_stack_capture")
        logger.handlers = [logging.NullHandler()]
        logger.propagate = False
        test_log = backend_service_log_path("api")
        stack = LocalStack(logger)
        proc = stack._start(
            "测试进程",
            [
                sys.executable,
                "-c",
                "print('first-line'); print('second-line')",
            ],
            BACKEND_DIR,
            test_log,
            service="api",
        )
        proc.close()
        text = test_log.read_text(encoding="utf-8")
        lines = [line for line in text.splitlines() if line.strip()]
        self.assertEqual(lines[:2], ["second-line", "first-line"])

    def test_watchdog_pipe_groups_multiline_log_record(self) -> None:
        from app.watchdog import LocalStack, backend_service_log_path

        logger = logging.getLogger("netauto.test.local_stack_multiline")
        logger.handlers = [logging.NullHandler()]
        logger.propagate = False
        test_log = backend_service_log_path("api")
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
            test_log,
            service="api",
        )
        proc.close()
        lines = [
            line
            for line in test_log.read_text(encoding="utf-8").splitlines()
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
            item for item in path.parent.glob(f"{path.stem}_*{path.suffix}") if item.is_file()
        )
        self.assertEqual(len(backups), 2)

    def test_shared_rotation_policy_updates_existing_writer_without_restart(self) -> None:
        path = service_log_path()
        fallback = _RotationPolicy(
            mode="size",
            when="midnight",
            monthly=False,
            max_bytes=1024 * 1024,
            backup_count=2,
        )
        writer = NewestFirstLogWriter(
            path,
            rotation=fallback,
            follow_shared_policy=True,
            flush_interval=10.0,
        )
        # 发布按大小 1024 字节轮转策略后，已创建的写入器无需重建即可应用
        publish_rotation_policy(
            _RotationPolicy(
                mode="size",
                when="midnight",
                monthly=False,
                max_bytes=1024,
                backup_count=1,
            )
        )
        for index in range(3):
            writer.write(f"line-{index}-" + "x" * 600 + "\n")
            writer.flush()
        backups = sorted(
            item for item in path.parent.glob(f"{path.stem}_*{path.suffix}") if item.is_file()
        )
        self.assertEqual(len(backups), 1)
        self.assertEqual(load_shared_rotation_policy().max_bytes, 1024)
        # 再次放宽大小上限，后续刷新不再触发轮转（策略热更新）
        publish_rotation_policy(
            _RotationPolicy(
                mode="size",
                when="midnight",
                monthly=False,
                max_bytes=1024 * 1024,
                backup_count=1,
            )
        )
        k = len(backups)
        for index in range(3, 6):
            writer.write(f"line-{index}-" + "x" * 600 + "\n")
            writer.flush()
        backups_after = sorted(
            item for item in path.parent.glob(f"{path.stem}_*{path.suffix}") if item.is_file()
        )
        self.assertEqual(len(backups_after), k)
        self.assertTrue(path.read_text(encoding="utf-8").startswith("line-5-"))

    def test_shared_rotation_policy_applies_in_other_process(self) -> None:
        path = service_log_path()
        publish_rotation_policy(
            _RotationPolicy(
                mode="size",
                when="midnight",
                monthly=False,
                max_bytes=1024,
                backup_count=2,
            )
        )
        script = (
            "import sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "from pathlib import Path\n"
            "from app.core.log_setup import NewestFirstLogWriter, _RotationPolicy, service_log_path\n"
            "fallback = _RotationPolicy('size', 'midnight', False, 1024 * 1024, 2)\n"
            "writer = NewestFirstLogWriter(service_log_path(), rotation=fallback, follow_shared_policy=True, flush_interval=10.0)\n"
            "for i in range(4):\n"
            "    writer.write(f'child-{i}-' + 'x' * 600 + '\\n')\n"
            "    writer.flush()\n"
        )
        env = os.environ.copy()
        env["PYTHONPATH"] = str(BACKEND_DIR)
        env["LOG_DIR"] = self._tmp.name
        proc = subprocess.run(
            [sys.executable, "-c", script, str(BACKEND_DIR)],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        backups = sorted(
            item for item in path.parent.glob(f"{path.stem}_*{path.suffix}") if item.is_file()
        )
        self.assertEqual(len(backups), 2)
        self.assertTrue(path.read_text(encoding="utf-8").startswith("child-3-"))

    def test_frontend_log_follows_shared_rotation_policy(self) -> None:
        from app.watchdog import frontend_log_path

        publish_rotation_policy(
            _RotationPolicy(
                mode="size",
                when="midnight",
                monthly=False,
                max_bytes=1024,
                backup_count=2,
            )
        )
        path = frontend_log_path()
        writer = log_setup.get_shared_log_writer(
            path,
            rotation=_RotationPolicy("size", "midnight", False, 1024 * 1024, 2),
            follow_shared_policy=True,
        )
        for index in range(4):
            writer.write(f"vite-{index}-" + "x" * 600 + "\n")
            writer.flush()
        backups = sorted(
            item for item in path.parent.glob(f"{path.stem}_*{path.suffix}") if item.is_file()
        )
        self.assertEqual(len(backups), 2)
        self.assertTrue(path.read_text(encoding="utf-8").startswith("vite-3-"))

    def test_publish_policy_from_settings_and_cleanup_keeps_active_log(self) -> None:
        runtime = mock.Mock(
            log_rotation="size",
            log_when="midnight",
            log_max_bytes=2048,
            log_backup_count=2,
        )
        published = publish_rotation_policy_from_settings(runtime)
        self.assertEqual(published.mode, "size")
        expected_policy = Path(self._tmp.name) / ".state" / ".log_rotation_policy.json"
        self.assertEqual(rotation_policy_file().resolve(), expected_policy.resolve())
        self.assertEqual(rotation_policy_file().exists(), True)
        loaded = load_shared_rotation_policy()
        self.assertEqual(loaded.max_bytes, 2048)
        self.assertEqual(loaded.backup_count, 2)

        # 清理只删除超过保留数的 frontend.log 历史备份，不删除活跃日志
        from app.watchdog import frontend_log_path

        active = frontend_log_path()
        active.parent.mkdir(parents=True, exist_ok=True)
        active.write_text("active\n", encoding="utf-8")
        backups = []
        for index in range(4):
            backup = active.with_name(
                f"{active.stem}_2026-01-0{index + 1}_00-00-00{active.suffix}"
            )
            backup.write_text(f"old-{index}\n", encoding="utf-8")
            old = 1700000000 + index
            os.utime(backup, (old, old))
            backups.append(backup)
        # 旧版 日志名.log.时间戳 命名不再纳入轮转备份管理
        legacy_backup = active.with_name(f"{active.name}.2025-12-31_00-00-00")
        legacy_backup.write_text("legacy\n", encoding="utf-8")
        os.utime(legacy_backup, (1600000000, 1600000000))
        fake_settings = mock.Mock(log_backup_count=2)
        with mock.patch.object(
            log_setup, "_effective_settings", return_value=fake_settings
        ):
            removed = cleanup_old_logs(runtime=False)
        self.assertGreaterEqual(removed, 2)
        self.assertTrue(active.exists())
        remaining = [
            item
            for item in active.parent.glob(f"{active.stem}_*{active.suffix}")
            if item.is_file()
        ]
        self.assertEqual(len(remaining), 2)
        # 旧命名文件不参与备份识别与清理
        self.assertTrue(legacy_backup.exists())

    def test_runtime_state_locked_in_state_dir_and_orphan_lock_cleaned(self) -> None:
        import hashlib
        import time as time_mod

        root = Path(self._tmp.name)
        state_dir = root / ".state"
        lock_dir = state_dir / "locks"
        path = service_log_path()
        writer = NewestFirstLogWriter(path, flush_interval=10.0)
        writer.write("keep-me\n")
        writer.flush()
        digest = hashlib.sha1(
            str(path.resolve(strict=False)).encode("utf-8")
        ).hexdigest()[:20]
        lock_path = lock_dir / f"{digest}.lock"
        # 锁文件统一落在 logs/.state/locks/，且记录目标日志绝对路径便于孤儿锁判断
        self.assertTrue(lock_path.exists())
        self.assertEqual(lock_dir.parent, state_dir)

        # 活跃日志对应的锁文件不清理
        fake_settings = mock.Mock(log_backup_count=90)
        with mock.patch.object(
            log_setup, "_effective_settings", return_value=fake_settings
        ):
            log_setup._cleanup_orphan_lock_files(root)
        self.assertTrue(lock_path.exists())

        # 删除目标日志并把锁文件改旧后，无主锁文件被清理
        path.unlink()
        old = time_mod.time() - 3600
        os.utime(lock_path, (old, old))
        with mock.patch.object(
            log_setup, "_effective_settings", return_value=fake_settings
        ):
            removed = cleanup_old_logs(runtime=False)
        self.assertGreaterEqual(removed, 1)
        self.assertFalse(lock_path.exists())

        # 新建的锁文件处于宽限期，不立即删除
        other = service_log_path("file-server")
        prepend_file_text(other, "x\n")
        other_lock = lock_dir / (
            hashlib.sha1(str(other.resolve(strict=False)).encode("utf-8")).hexdigest()[:20]
            + ".lock"
        )
        other.unlink()
        with mock.patch.object(
            log_setup, "_effective_settings", return_value=fake_settings
        ):
            log_setup._cleanup_orphan_lock_files(root)
        self.assertTrue(other_lock.exists())

        # 被进程持有的锁文件即使目标已删除也不清理
        os.utime(other_lock, (old, old))
        held = log_setup._open_lock_file_for_cleanup(other_lock)
        self.assertIsNotNone(held)
        try:
            self.assertEqual(log_setup._cleanup_orphan_lock_files(root), 0)
            self.assertTrue(other_lock.exists())
        finally:
            log_setup._release_cleanup_handle(held)
        self.assertEqual(log_setup._cleanup_orphan_lock_files(root), 1)
        self.assertFalse(other_lock.exists())

        # 旧版锁文件（首字节 0 + 绝对路径文本）与摘要不匹配的损坏锁文件同样安全处理
        fake_settings = mock.Mock(log_backup_count=90)
        legacy_target = service_log_path("radius-server")
        prepend_file_text(legacy_target, "x\n")
        legacy_digest = hashlib.sha1(
            str(legacy_target.resolve(strict=False)).encode("utf-8")
        ).hexdigest()[:20]
        legacy_lock = lock_dir / f"{legacy_digest}.lock"
        legacy_lock.write_bytes(
            b"\0" + str(legacy_target.resolve(strict=False)).encode("utf-8") + b"\n"
        )
        os.utime(legacy_lock, (old, old))
        with mock.patch.object(
            log_setup, "_effective_settings", return_value=fake_settings
        ):
            self.assertEqual(log_setup._cleanup_orphan_lock_files(root), 0)
        self.assertTrue(legacy_lock.exists())
        # 旧路径格式目标日志被删除后同样作为孤儿锁清理
        legacy_target.unlink()
        with mock.patch.object(
            log_setup, "_effective_settings", return_value=fake_settings
        ):
            self.assertEqual(log_setup._cleanup_orphan_lock_files(root), 1)
        self.assertFalse(legacy_lock.exists())
        # 摘要与目标路径不匹配的锁文件（目标仍存在）不得保留
        mismatched = lock_dir / "00000000000000000000.lock"
        mismatched.write_bytes(
            b'\0{"kind":"abs","path":' + str(path.resolve(strict=False)).encode("utf-8") + b"}"
        )
        os.utime(mismatched, (old, old))
        path.write_text("alive\n", encoding="utf-8")
        with mock.patch.object(
            log_setup, "_effective_settings", return_value=fake_settings
        ):
            self.assertEqual(log_setup._cleanup_orphan_lock_files(root), 1)
        self.assertFalse(mismatched.exists())

    def test_legacy_state_files_migrated_and_cleaned(self) -> None:
        import time as time_mod

        root = Path(self._tmp.name)
        # 旧根目录策略文件：迁移到 .state/ 并删除旧文件
        legacy_policy = root / ".log_rotation_policy.json"
        legacy_policy.write_text(
            '{"mode":"size","when":"midnight","monthly":false,'
            '"max_bytes":4096,"backup_count":3}',
            encoding="utf-8",
        )
        # 旧锁目录中的空闲锁文件与旧 watchdog.lock 被清理
        legacy_locks = root / ".locks"
        legacy_locks.mkdir()
        (legacy_locks / "old.lock").write_bytes(b"\0")
        (root / "watchdog.lock").write_bytes(b"0")
        # 过期的旧状态文件清理，活跃旧状态文件保留（滚动升级期间旧进程可能仍在写）
        legacy_hb = root / ".heartbeat"
        legacy_hb.mkdir()
        stale_status = legacy_hb / "file-server.json"
        stale_status.write_text("{}", encoding="utf-8")
        os.utime(stale_status, (1000, 1000))
        legacy_rt = root / ".runtime"
        legacy_rt.mkdir()
        active_status = legacy_rt / "radius-server.json"
        active_status.write_text("{}", encoding="utf-8")

        fake_settings = mock.Mock(log_backup_count=90)
        with mock.patch.object(
            log_setup, "_effective_settings", return_value=fake_settings
        ):
            cleanup_old_logs(runtime=False)

        self.assertEqual(
            rotation_policy_file().resolve(),
            (root / ".state" / ".log_rotation_policy.json").resolve(),
        )
        self.assertTrue(rotation_policy_file().exists())
        self.assertFalse(legacy_policy.exists())
        self.assertEqual(load_shared_rotation_policy().max_bytes, 4096)
        self.assertFalse(legacy_locks.exists())
        self.assertFalse((root / "watchdog.lock").exists())
        self.assertFalse(stale_status.exists())
        self.assertTrue(active_status.exists())
        self.assertTrue(active_status.exists())
        # 旧策略读取兼容：仅旧位置存在时仍能读到
        rotation_policy_file().unlink()
        legacy_policy.write_text(
            '{"mode":"time","when":"W0","monthly":false,"max_bytes":0,"backup_count":7}',
            encoding="utf-8",
        )
        os.utime(legacy_policy, (time_mod.time(), time_mod.time()))
        loaded = load_shared_rotation_policy()
        self.assertEqual(loaded.backup_count, 7)

    def test_cross_process_writes_share_log_without_corruption(self) -> None:
        path = service_log_path()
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
