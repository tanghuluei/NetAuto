"""看门狗核心逻辑单元测试（仅使用标准库 unittest，不依赖真实 Docker）。"""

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
    API_SERVICE,
    DEPENDENT_START_ORDER,
    DEPENDENT_STOP_ORDER,
    EXIT_OK,
    EXIT_ROTATE,
    ApiGuard,
    ComposeDockerBackend,
    DockerApiError,
    RecoveryOutcome,
    SingleInstanceLock,
    WatchdogConfig,
    backend_service_log_path,
    frontend_log_path,
    probe_health,
    recover_docker_stack,
    wait_for_manual_recovery,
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
        max_recoveries=2,
        recovery_backoff=(0.0, 0.0),
    )
    base.update(overrides)
    return WatchdogConfig(**base)  # type: ignore[arg-type]


class FakeDockerBackend:
    """记录调用序列的假 Docker 后端，用于验证恢复流程顺序与重试。"""

    def __init__(self, *, probe_results: list[bool] | None = None, api_exits_on_start: bool = False):
        self.events: list[tuple[str, object]] = []
        self.probe_results = list(probe_results or [])
        self.api_exits_on_start = api_exits_on_start
        self.api_state = "running"
        self.api_start_count = 0

    def api_exited(self) -> bool:
        return self.api_state == "exited"

    def stop_services(self, services, timeout: float) -> None:
        self.events.append(("stop", tuple(services)))
        if API_SERVICE in services:
            self.api_state = "exited"

    def start_service(self, service: str) -> None:
        self.events.append(("start", service))
        if service == API_SERVICE:
            self.api_start_count += 1
            self.api_state = "exited" if self.api_exits_on_start else "running"

    def probe(self, _url: str, _timeout: float) -> bool:
        """按顺序返回预设健康结果，用尽后默认健康。"""
        self.events.append(("probe", None))
        if self.probe_results:
            return self.probe_results.pop(0)
        return True


class TestConfigAndGuard(unittest.TestCase):
    def test_config_from_env_and_invalid_value(self) -> None:
        cfg = WatchdogConfig.from_env(
            "http://127.0.0.1:8000/health",
            {
                "WATCHDOG_POLL_INTERVAL": "1.5",
                "WATCHDOG_FAILURE_THRESHOLD": "4",
                "WATCHDOG_RECOVERY_BACKOFF": "1,2.5,5",
            },
        )
        self.assertEqual(cfg.poll_interval, 1.5)
        self.assertEqual(cfg.failure_threshold, 4)
        self.assertEqual(cfg.recovery_backoff, (1.0, 2.5, 5.0))
        with self.assertRaises(ValueError):
            WatchdogConfig.from_env("http://x/health", {"WATCHDOG_POLL_INTERVAL": "0"})

    def test_default_poll_interval_is_three_seconds(self) -> None:
        # 默认健康探测 / 监控间隔为 3 秒
        self.assertEqual(WatchdogConfig("http://127.0.0.1:8000/health").poll_interval, 3.0)
        self.assertEqual(
            WatchdogConfig.from_env("http://127.0.0.1:8000/health", {}).poll_interval,
            3.0,
        )

    def test_default_max_recoveries_is_two(self) -> None:
        # Docker 单次故障默认最多恢复 2 次（首次 + 1 次重试）
        self.assertEqual(WatchdogConfig("http://127.0.0.1:8000/health").max_recoveries, 2)
        self.assertEqual(
            WatchdogConfig.from_env("http://127.0.0.1:8000/health", {}).max_recoveries,
            2,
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


class TestDockerRecovery(unittest.TestCase):
    def _logger(self):
        import logging

        logger = logging.getLogger("netauto.watchdog.test")
        logger.handlers.clear()
        logger.addHandler(logging.NullHandler())
        logger.propagate = False
        return logger

    def test_recovery_stops_all_then_starts_api_first(self) -> None:
        backend = FakeDockerBackend(probe_results=[True])
        stop_event = threading.Event()
        outcome = recover_docker_stack(
            make_config(max_recoveries=1),
            backend,
            self._logger(),
            stop_event,
            probe=backend.probe,
        )
        self.assertEqual(outcome, RecoveryOutcome(True, False, 1))
        expected = [
            ("stop", DEPENDENT_STOP_ORDER),
            ("stop", (API_SERVICE,)),
            ("start", API_SERVICE),
            ("probe", None),
        ] + [("start", service) for service in DEPENDENT_START_ORDER]
        self.assertEqual(backend.events, expected)
        self.assertNotIn("db", str(backend.events))
        self.assertNotIn("redis", str(backend.events))

    def test_retry_after_unhealthy_restart(self) -> None:
        backend = FakeDockerBackend()
        cfg = make_config(max_recoveries=2, startup_grace=0.03)
        outcome = recover_docker_stack(
            cfg,
            backend,
            self._logger(),
            threading.Event(),
            # 第一次恢复启动的 API 始终不健康，第二次启动后才健康
            probe=lambda _u, _t: backend.api_start_count >= 2,
        )
        self.assertEqual(outcome, RecoveryOutcome(True, False, 2))
        # 第一次失败后会兜底停止全部业务，再进入第二次完整恢复
        api_stops = [e for e in backend.events if e == ("stop", (API_SERVICE,))]
        self.assertGreaterEqual(len(api_stops), 3)
        self.assertEqual(backend.events[-1], ("start", DEPENDENT_START_ORDER[-1]))

    def test_api_exit_during_recovery_counts_as_failed_attempt(self) -> None:
        backend = FakeDockerBackend(api_exits_on_start=False)
        # 第一次启动后模拟容器退出，第二次正常
        original_start = backend.start_service
        calls = {"api": 0}

        def flaky_start(service: str) -> None:
            original_start(service)
            if service == API_SERVICE:
                calls["api"] += 1
                if calls["api"] == 1:
                    backend.api_state = "exited"

        backend.start_service = flaky_start  # type: ignore[method-assign]
        cfg = make_config(max_recoveries=2, startup_grace=0.05)
        outcome = recover_docker_stack(
            cfg,
            backend,
            self._logger(),
            threading.Event(),
            probe=lambda _u, _t: True,
        )
        self.assertTrue(outcome.recovered)
        self.assertEqual(outcome.attempts, 2)

    def test_exhausted_recoveries_stop_everything(self) -> None:
        backend = FakeDockerBackend()
        cfg = make_config(max_recoveries=2, startup_grace=0.02)
        outcome = recover_docker_stack(
            cfg,
            backend,
            self._logger(),
            threading.Event(),
            probe=lambda _u, _t: False,
        )
        self.assertEqual(outcome, RecoveryOutcome(False, False, 2))
        # 最后一次失败后的兜底停止仍然包含 API，确保不留下运行中的 API
        self.assertEqual(backend.events[-1], ("stop", (API_SERVICE,)))

    def test_stop_signal_aborts_without_actions(self) -> None:
        backend = FakeDockerBackend()
        stop_event = threading.Event()
        stop_event.set()
        outcome = recover_docker_stack(
            make_config(),
            backend,
            self._logger(),
            stop_event,
            probe=backend.probe,
        )
        self.assertEqual(outcome, RecoveryOutcome(False, True, 0))
        self.assertEqual(backend.events, [])

    def test_stop_signal_during_recovery_stops_modified_containers(self) -> None:
        backend = FakeDockerBackend()
        stop_event = threading.Event()

        def stopping_probe(_url: str, _timeout: float) -> bool:
            # 模拟恢复等待 API 健康期间收到停止信号，随后验证已启动的 API 被重新停止
            stop_event.set()
            return False

        outcome = recover_docker_stack(
            make_config(max_recoveries=1),
            backend,
            self._logger(),
            stop_event,
            probe=stopping_probe,
        )
        self.assertEqual(outcome, RecoveryOutcome(False, True, 1))
        self.assertEqual(
            backend.events,
            [
                ("stop", DEPENDENT_STOP_ORDER),
                ("stop", (API_SERVICE,)),
                ("start", API_SERVICE),
                # abort 清理：先停依赖服务，再停 API
                ("stop", DEPENDENT_STOP_ORDER),
                ("stop", (API_SERVICE,)),
            ],
        )


class FakeDockerClient:
    """假 Docker Engine 客户端，记录停启调用并维护容器状态。"""

    def __init__(self) -> None:
        self.states = {
            "api": "running",
            "servers": "running",
            "web": "running",
            "worker": "running",
            "beat": "running",
            "db": "running",
            "redis": "running",
            "watchdog": "running",
        }
        self.calls: list[tuple[object, ...]] = []

    def list_containers(self, project: str | None = None) -> list[dict[str, object]]:
        self.calls.append(("list", project))
        items: list[dict[str, object]] = []
        for service, state in self.states.items():
            items.append(
                {
                    "Id": f"id-{service}",
                    "Names": [f"/netauto-{service}-1"],
                    "State": state,
                    "Labels": {
                        "com.docker.compose.project": "netauto",
                        "com.docker.compose.service": service,
                    },
                }
            )
        return items

    def stop_container(self, container_id: str, timeout: float) -> None:
        self.calls.append(("stop", container_id, timeout))
        service = container_id.removeprefix("id-")
        self.states[service] = "exited"

    def start_container(self, container_id: str) -> None:
        self.calls.append(("start", container_id))
        service = container_id.removeprefix("id-")
        self.states[service] = "running"


class TestManualRecoveryWait(unittest.TestCase):
    def _logger(self):
        import logging

        logger = logging.getLogger("netauto.watchdog.test.manual")
        logger.handlers.clear()
        logger.addHandler(logging.NullHandler())
        logger.propagate = False
        return logger

    def test_rotates_after_api_recovered_manually(self) -> None:
        calls = {"count": 0}

        def probe(_url: str, _timeout: float) -> bool:
            calls["count"] += 1
            return calls["count"] >= 2

        config = make_config()
        code = wait_for_manual_recovery(
            config,
            self._logger(),
            threading.Event(),
            probe=probe,
            poll_interval=0.01,
        )
        self.assertEqual(code, EXIT_ROTATE)
        self.assertEqual(calls["count"], 2)

    def test_exits_cleanly_on_stop_signal_while_waiting(self) -> None:
        stop_event = threading.Event()
        stop_event.set()
        called = {"probe": False}

        def probe(_url: str, _timeout: float) -> bool:
            called["probe"] = True
            return True

        code = wait_for_manual_recovery(
            make_config(),
            self._logger(),
            stop_event,
            probe=probe,
            poll_interval=0.01,
        )
        self.assertEqual(code, EXIT_OK)
        self.assertFalse(called["probe"])


class TestComposeDockerBackend(unittest.TestCase):
    def _logger(self):
        import logging

        logger = logging.getLogger("netauto.watchdog.test.compose")
        logger.handlers.clear()
        logger.addHandler(logging.NullHandler())
        logger.propagate = False
        return logger

    def test_only_whitelisted_services_are_stopped_or_started(self) -> None:
        client = FakeDockerClient()
        backend = ComposeDockerBackend(client, "netauto", self._logger())

        backend.stop_services(DEPENDENT_STOP_ORDER, 7.0)
        backend.stop_services((API_SERVICE,), 7.0)
        self.assertTrue(backend.api_exited())

        backend.start_service(API_SERVICE)
        self.assertFalse(backend.api_exited())

        stop_calls = [call for call in client.calls if call[0] == "stop"]
        self.assertEqual(
            stop_calls,
            [
                ("stop", "id-web", 7.0),
                ("stop", "id-beat", 7.0),
                ("stop", "id-worker", 7.0),
                ("stop", "id-servers", 7.0),
                ("stop", "id-api", 7.0),
            ],
        )
        # 只操作本项目业务容器，绝不停启 db / redis / watchdog
        touched = {call[1] for call in client.calls if call[0] in ("stop", "start")}
        self.assertEqual(touched, {"id-web", "id-beat", "id-worker", "id-servers", "id-api"})
        start_calls = [call for call in client.calls if call[0] == "start"]
        self.assertEqual(start_calls, [("start", "id-api")])

    def test_stopped_or_unknown_services_are_skipped_or_reported(self) -> None:
        client = FakeDockerClient()
        client.states["web"] = "exited"
        client.states["beat"] = "created"
        backend = ComposeDockerBackend(client, "netauto", self._logger())

        backend.stop_services(("web", "beat", "missing-service"), 3.0)
        self.assertEqual([call for call in client.calls if call[0] == "stop"], [])
        with self.assertRaises(DockerApiError):
            backend.start_service("missing-service")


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
