"""本地看门狗核心逻辑单元测试（仅使用标准库 unittest）。"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# 允许从 backend 目录或项目根目录直接发现测试
BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.watchdog import (  # noqa: E402
    ApiGuard,
    SingleInstanceLock,
    WatchdogConfig,
    backend_service_log_path,
    frontend_log_path,
    probe_health,
)


def make_config(**overrides: object) -> WatchdogConfig:
    """构造测试用短超时配置，避免单元测试等待真实默认秒数。"""
    base = dict(
        api_health_url="http://127.0.0.1:9/health",
        poll_interval=0.01,
        http_timeout=0.2,
        failure_threshold=3,
        startup_grace=10.0,
        stop_timeout=0.1,
    )
    base.update(overrides)
    return WatchdogConfig(**base)  # type: ignore[arg-type]


class TestConfigAndGuard(unittest.TestCase):
    def test_config_from_env_and_invalid_value(self) -> None:
        cfg = WatchdogConfig.from_env(
            "http://127.0.0.1:8000/health",
            {
                "WATCHDOG_POLL_INTERVAL": "1.5",
                "WATCHDOG_FAILURE_THRESHOLD": "4",
            },
        )
        self.assertEqual(cfg.poll_interval, 1.5)
        self.assertEqual(cfg.failure_threshold, 4)
        with self.assertRaises(ValueError):
            WatchdogConfig.from_env("http://x/health", {"WATCHDOG_POLL_INTERVAL": "0"})

    def test_default_poll_interval_is_three_seconds(self) -> None:
        # 默认健康探测 / 监控间隔为 3 秒
        self.assertEqual(WatchdogConfig("http://127.0.0.1:8000/health").poll_interval, 3.0)
        self.assertEqual(
            WatchdogConfig.from_env("http://127.0.0.1:8000/health", {}).poll_interval,
            3.0,
        )

    def test_startup_grace_then_timeout(self) -> None:
        cfg = make_config(startup_grace=5.0)
        guard = ApiGuard(cfg)
        self.assertIsNone(guard.observe(False, now=100.0).failure_reason)
        self.assertIsNone(guard.observe(False, now=104.9).failure_reason)
        decision = guard.observe(False, now=105.0)
        self.assertIsNotNone(decision.failure_reason)
        self.assertFalse(decision.just_became_healthy)

    def test_process_exit_fails_immediately_even_in_startup(self) -> None:
        guard = ApiGuard(make_config())
        decision = guard.observe(False, process_exited=True, now=1.0)
        self.assertIsNotNone(decision.failure_reason)

    def test_first_healthy_arms_then_threshold_resets(self) -> None:
        cfg = make_config(failure_threshold=3)
        guard = ApiGuard(cfg)
        self.assertFalse(guard.observe(False, now=1.0).just_became_healthy)
        armed = guard.observe(True, now=2.0)
        self.assertTrue(armed.just_became_healthy)
        self.assertIsNone(armed.failure_reason)

        self.assertIsNone(guard.observe(False, now=3.0).failure_reason)
        self.assertIsNone(guard.observe(False, now=4.0).failure_reason)
        # 一次成功会清零连续失败计数
        self.assertIsNone(guard.observe(True, now=5.0).failure_reason)
        self.assertEqual(guard.consecutive_failures, 0)
        self.assertIsNone(guard.observe(False, now=6.0).failure_reason)
        self.assertIsNone(guard.observe(False, now=7.0).failure_reason)
        self.assertIsNotNone(guard.observe(False, now=8.0).failure_reason)

    def test_healthy_after_grace_still_accepted(self) -> None:
        guard = ApiGuard(make_config(startup_grace=1.0))
        self.assertIsNone(guard.observe(False, now=0.0).failure_reason)
        # 在宽限期边界刚好恢复时按健康处理，不误判超时
        self.assertTrue(guard.observe(True, now=1.0).just_became_healthy)


class _HealthHandler(BaseHTTPRequestHandler):
    """可控的假 /health 服务，用于验证 probe_health 的响应解析。"""

    payload = b'{"status": "ok"}'
    status = 200
    delay = 0.0

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定方法名
        if self.path == "/slow":
            time.sleep(0.3)
        time.sleep(self.delay)
        self.send_response(self.status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(self.payload)))
        self.end_headers()
        try:
            self.wfile.write(self.payload)
        except (ConnectionAbortedError, BrokenPipeError):
            # 客户端超时主动断开属于探测场景的预期行为
            pass

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return


class TestServiceLogLayout(unittest.TestCase):
    def test_each_backend_service_has_own_log_and_frontend_has_own_file(self) -> None:
        import unittest.mock

        with tempfile.TemporaryDirectory() as tmp:
            with unittest.mock.patch.dict(os.environ, {"LOG_DIR": tmp}):
                # 每个后端服务写入 logs/backend.log/<服务名>/<服务名>.log
                for service in (
                    "api",
                    "file-server",
                    "radius-server",
                    "celery-worker",
                    "celery-beat",
                    "watchdog",
                ):
                    self.assertEqual(
                        backend_service_log_path(service),
                        Path(tmp) / "backend.log" / service / f"{service}.log",
                    )
                # 前端 Vite 日志单独写入 logs/frontend.log/frontend.log
                self.assertEqual(
                    frontend_log_path(), Path(tmp) / "frontend.log" / "frontend.log"
                )


class TestProbeHealth(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _HealthHandler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self) -> None:
        _HealthHandler.payload = b'{"status": "ok"}'
        _HealthHandler.status = 200
        _HealthHandler.delay = 0.0

    def test_ok_and_bad_payload(self) -> None:
        url = f"http://127.0.0.1:{self.port}/health"
        self.assertTrue(probe_health(url, 0.5))
        _HealthHandler.payload = b'{"status": "degraded"}'
        self.assertFalse(probe_health(url, 0.5))
        _HealthHandler.payload = b"not-json"
        self.assertFalse(probe_health(url, 0.5))
        _HealthHandler.status = 500
        _HealthHandler.payload = b'{"status": "ok"}'
        self.assertFalse(probe_health(url, 0.5))

    def test_timeout_returns_false(self) -> None:
        url = f"http://127.0.0.1:{self.port}/slow"
        started = time.monotonic()
        self.assertFalse(probe_health(url, 0.05))
        self.assertLess(time.monotonic() - started, 0.25)


class TestSingleInstanceLock(unittest.TestCase):
    def test_second_process_cannot_acquire_lock_until_release(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / "watchdog.lock"
            lock = SingleInstanceLock(lock_path)
            lock.acquire()
            try:
                env = os.environ.copy()
                env["PYTHONPATH"] = str(BACKEND_DIR)
                code = (
                    "from pathlib import Path; "
                    "from app.watchdog import SingleInstanceLock; "
                    "lock = SingleInstanceLock(Path(r'%s')); "
                    "lock.acquire(); lock.release()" % lock_path
                )
                blocked = subprocess.run(
                    [sys.executable, "-X", "utf8", "-c", code],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    env=env,
                    timeout=20,
                )
                self.assertNotEqual(blocked.returncode, 0)
                self.assertIn("已有看门狗实例在运行", blocked.stderr)
            finally:
                lock.release()

            free = subprocess.run(
                [
                    sys.executable,
                    "-X",
                    "utf8",
                    "-c",
                    (
                        "from pathlib import Path; "
                        "from app.watchdog import SingleInstanceLock; "
                        "lock = SingleInstanceLock(Path(r'%s')); "
                        "lock.acquire(); lock.release()" % lock_path
                    ),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                env=env,
                timeout=20,
            )
            self.assertEqual(free.returncode, 0, free.stderr)


if __name__ == "__main__":
    unittest.main()
