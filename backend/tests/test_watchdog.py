"""本地看门狗核心逻辑单元测试（仅使用标准库 unittest）。"""

from __future__ import annotations

import io
import json
import logging
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

# 允许从 backend 目录或项目根目录直接发现测试
BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.runtime_status import (  # noqa: E402
    read_service_status,
    service_status_path,
    watchdog_lock_path,
    watchdog_restart_path,
    write_watchdog_restart_request,
)
from app.watchdog import (  # noqa: E402
    CREATE_NEW_CONSOLE,
    STARTF_USESHOWWINDOW,
    SW_HIDE,
    LocalStack,
    ManagedProcess,
    RestartBudget,
    SingleInstanceLock,
    WatchdogConfig,
    backend_service_log_path,
    configured_runtime_mode,
    frontend_log_path,
    probe_health,
    snapshot_api_code,
    stop_watchdog,
    windows_hidden_console_kwargs,
)


def make_config(**overrides: object) -> WatchdogConfig:
    """构造测试用短轮询、短超时看门狗配置，避免单元测试等待真实默认秒数。"""
    base: dict[str, object] = dict(
        api_health_url="http://127.0.0.1:9/health",
        poll_interval=0.01,
        http_timeout=0.05,
        startup_grace=5.0,
        stop_timeout=0.05,
        restart_limit=2,
        restart_window=60.0,
        restart_backoff_seconds=(0.01,),
        stable_backoff_reset=0.05,
        stable_reset=86400.0,
        api_reload_debounce=0.03,
    )
    base.update(overrides)
    return WatchdogConfig(**base)  # type: ignore[arg-type]


class TestConfig(unittest.TestCase):
    def test_config_from_env_and_invalid_value(self) -> None:
        cfg = WatchdogConfig.from_env(
            "http://127.0.0.1:8000/health",
            {
                "WATCHDOG_POLL_INTERVAL": "1.5",
                "WATCHDOG_HTTP_TIMEOUT": "3",
                "WATCHDOG_STARTUP_GRACE": "25",
                "WATCHDOG_STOP_TIMEOUT": "12",
                "WATCHDOG_RESTART_LIMIT": "3",
                "WATCHDOG_RESTART_WINDOW": "1800",
                "WATCHDOG_RESTART_BACKOFF_SECONDS": "1,5,20",
                "WATCHDOG_STABLE_BACKOFF_RESET": "300",
                "WATCHDOG_STABLE_RESET": "72000",
                "WATCHDOG_API_RELOAD_DEBOUNCE": "0.5",
            },
        )
        self.assertEqual(cfg.poll_interval, 1.5)
        self.assertEqual(cfg.http_timeout, 3.0)
        self.assertEqual(cfg.startup_grace, 25.0)
        self.assertEqual(cfg.stop_timeout, 12.0)
        self.assertEqual(cfg.restart_limit, 3)
        self.assertEqual(cfg.restart_window, 1800.0)
        self.assertEqual(cfg.restart_backoff_seconds, (1.0, 5.0, 20.0))
        self.assertEqual(cfg.stable_backoff_reset, 300.0)
        self.assertEqual(cfg.stable_reset, 72000.0)
        self.assertEqual(cfg.api_reload_debounce, 0.5)
        with self.assertRaises(ValueError):
            WatchdogConfig.from_env("http://x/health", {"WATCHDOG_POLL_INTERVAL": "0"})
        with self.assertRaises(ValueError):
            WatchdogConfig.from_env("http://x/health", {"WATCHDOG_RESTART_LIMIT": "0"})
        with self.assertRaises(ValueError):
            WatchdogConfig.from_env(
                "http://x/health", {"WATCHDOG_RESTART_BACKOFF_SECONDS": "1,0,3"}
            )
        with self.assertRaises(ValueError):
            WatchdogConfig.from_env(
                "http://x/health", {"WATCHDOG_API_RELOAD_DEBOUNCE": "-1"}
            )

    def test_default_values(self) -> None:
        # 默认主循环轮询间隔 3 秒；启动宽限 20 秒；自动拉起 1 小时最多 2 次；代码热重载防抖 1 秒
        cfg = WatchdogConfig("http://127.0.0.1:8000/health")
        self.assertEqual(cfg.poll_interval, 3.0)
        self.assertEqual(cfg.startup_grace, 20.0)
        self.assertEqual(cfg.restart_limit, 2)
        self.assertEqual(cfg.restart_window, 3600.0)
        self.assertEqual(cfg.api_reload_debounce, 1.0)
        self.assertEqual(
            cfg.restart_backoff_seconds, (3.0, 10.0, 30.0, 60.0, 120.0, 300.0)
        )
        env_cfg = WatchdogConfig.from_env("http://127.0.0.1:8000/health", {})
        self.assertEqual(env_cfg.poll_interval, 3.0)
        self.assertEqual(env_cfg.restart_limit, 2)
        self.assertEqual(env_cfg.stable_reset, 86400.0)

    def test_configured_runtime_mode_prefers_runtime_and_falls_back_legacy(self) -> None:
        # 新变量 RUNTIME_MODE 优先；仅配置旧变量 TASK_MODE 时仍兼容读取
        self.assertEqual(configured_runtime_mode({"RUNTIME_MODE": " Celery "}), "celery")
        self.assertEqual(configured_runtime_mode({"TASK_MODE": "celery"}), "celery")
        self.assertEqual(
            configured_runtime_mode({"RUNTIME_MODE": "eager", "TASK_MODE": "celery"}),
            "eager",
        )
        self.assertEqual(configured_runtime_mode({}), "")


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


class TestRestartBudget(unittest.TestCase):
    def test_max_two_restarts_in_window_then_waits_for_slot_without_permanent_exhaustion(self) -> None:
        budget = RestartBudget(
            limit=2,
            window=3600,
            stable_reset=86400,
            backoff_seconds=(3.0, 10.0, 30.0),
            stable_backoff_reset=600.0,
        )
        self.assertEqual(budget.request_restart(0.0), (True, 1))
        self.assertEqual(budget.request_restart(10.0), (True, 2))
        # 1 小时内第 3 次：窗口额度已满，但不再永久停用；距离最早一次滑出窗口还有 3590 秒
        self.assertEqual(budget.request_restart(20.0), (False, 2))
        self.assertFalse(hasattr(budget, "exhausted"))
        self.assertEqual(budget.window_retry_delay(20.0), 3580.0)
        # 窗口滑过 3600 秒后最早一次拉起已过期，额度释放后可继续自动拉起
        self.assertEqual(budget.request_restart(3600.0), (True, 2))
        # 窗口边界（now - window 恰好等于旧记录时间）按已滑出处理，再拉起一次记录为 2
        self.assertEqual(budget.request_restart(3610.0), (True, 2))

    def test_window_slides_and_expired_restarts_do_not_count(self) -> None:
        budget = RestartBudget(limit=2, window=3600, stable_reset=86400)
        self.assertEqual(budget.request_restart(0.0), (True, 1))
        self.assertEqual(budget.request_restart(10.0), (True, 2))
        # 3605 秒时 0/10 秒的两次拉起均已滑出 1 小时窗口
        self.assertEqual(budget.request_restart(3615.0), (True, 1))
        self.assertEqual(budget.backoff_level, 0)

    def test_register_failure_advances_exponential_backoff_and_healthy_resets(self) -> None:
        budget = RestartBudget(
            limit=2,
            window=3600,
            stable_reset=86400,
            backoff_seconds=(3.0, 10.0, 30.0),
            stable_backoff_reset=600.0,
        )
        self.assertEqual(budget.register_failure(), 3.0)
        self.assertEqual(budget.register_failure(), 10.0)
        self.assertEqual(budget.register_failure(), 30.0)
        # 超过序列长度后封顶在最后一个退避值
        self.assertEqual(budget.register_failure(), 30.0)
        self.assertEqual(budget.backoff_level, 4)
        self.assertFalse(budget.note_healthy(100.0))
        # 稳定运行满 stable_backoff_reset 后清零退避层级
        self.assertTrue(budget.note_healthy(700.0))
        self.assertEqual(budget.backoff_level, 0)
        self.assertEqual(budget.register_failure(), 3.0)

    def test_stable_run_24h_resets_count(self) -> None:
        budget = RestartBudget(limit=2, window=3600, stable_reset=86400)
        self.assertEqual(budget.request_restart(0.0), (True, 1))
        self.assertEqual(budget.request_restart(10.0), (True, 2))
        self.assertFalse(budget.note_healthy(20.0))
        self.assertFalse(budget.note_healthy(20.0 + 86399))
        self.assertTrue(budget.note_healthy(20.0 + 86400))
        self.assertEqual(budget.restart_count, 0)
        # 重置后重新拥有完整 2 次额度
        self.assertEqual(budget.request_restart(90000.0), (True, 1))

    def test_unhealthy_observation_restarts_stability_timer(self) -> None:
        budget = RestartBudget(limit=2, window=3600, stable_reset=100.0)
        self.assertEqual(budget.request_restart(0.0), (True, 1))
        self.assertFalse(budget.note_healthy(10.0))
        budget.note_unhealthy()
        self.assertFalse(budget.note_healthy(50.0))
        self.assertFalse(budget.note_healthy(149.0))
        self.assertTrue(budget.note_healthy(150.0))


class TestRuntimeStatusAndSnapshot(unittest.TestCase):
    def test_frontend_status_path_under_state_heartbeat_and_read(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            os.environ, {"LOG_DIR": tmp}
        ):
            path = service_status_path("frontend")
            self.assertEqual(
                path, Path(tmp) / ".state" / "heartbeat" / "frontend.json"
            )
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps({"pid": os.getpid(), "port": 5173}), encoding="utf-8"
            )
            data = read_service_status("frontend")
            self.assertIsNotNone(data)
            assert data is not None
            self.assertEqual(data["port"], 5173)
            # 非法服务名被拒绝，避免状态文件路径穿越
            with self.assertRaises(ValueError):
                service_status_path("../evil")
            self.assertIsNone(read_service_status("../evil"))

    def test_watchdog_lock_path_under_state_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(
                watchdog_lock_path(Path(tmp)),
                Path(tmp) / ".state" / "watchdog.lock",
            )

    def test_read_service_status_retries_permission_error_with_short_backoff(self) -> None:
        # 读取状态文件遇到 PermissionError 时按 100ms、200ms 短退避重试，成功则返回数据
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"LOG_DIR": tmp}):
                path = service_status_path("frontend")
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps({"value": 7}), encoding="utf-8")
                original_read_text = Path.read_text
                attempts = {"count": 0}

                def flaky_read_text(path_self: Path, *args: object, **kwargs: object) -> str:
                    if path_self.name == "frontend.json" and attempts["count"] < 2:
                        attempts["count"] += 1
                        raise PermissionError("文件被占用")
                    return original_read_text(path_self, *args, **kwargs)  # type: ignore[arg-type]

                with mock.patch.object(Path, "read_text", flaky_read_text), mock.patch(
                    "app.core.runtime_status.time.sleep"
                ) as sleep:
                    data = read_service_status("frontend")
                self.assertIsNotNone(data)
                assert data is not None
                self.assertEqual(data["value"], 7)
                self.assertEqual(attempts["count"], 2)
                self.assertEqual(
                    [call.args[0] for call in sleep.call_args_list], [0.1, 0.2]
                )
                # 持续占用超过重试次数后返回 None，不无限阻塞调用方
                with mock.patch.object(
                    Path, "read_text", side_effect=PermissionError("持续占用")
                ), mock.patch("app.core.runtime_status.time.sleep") as sleep:
                    self.assertIsNone(read_service_status("frontend"))
                self.assertEqual(sleep.call_count, 2)

    def test_watchdog_restart_request_written_under_state_dir(self) -> None:
        # 页面重启服务请求原子写入 logs/.state/watchdog.restart，仅允许 api / frontend
        with tempfile.TemporaryDirectory() as tmp:
            payload = write_watchdog_restart_request(
                ["frontend", "api", "api"],
                requested_by="admin",
                delay_seconds=0.5,
                log_dir=Path(tmp),
            )
            self.assertEqual(payload["services"], ["frontend", "api"])
            path = watchdog_restart_path(Path(tmp))
            self.assertEqual(path.parent.name, ".state")
            self.assertTrue(path.exists())
            stored = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(stored["request_id"], payload["request_id"])
            self.assertEqual(stored["requested_by"], "admin")
            self.assertGreaterEqual(stored["not_before"], stored["requested_at"])
            with self.assertRaises(ValueError):
                write_watchdog_restart_request(["db"], log_dir=Path(tmp))
            with self.assertRaises(ValueError):
                write_watchdog_restart_request([], log_dir=Path(tmp))

    def test_snapshot_api_code_detects_python_changes_and_ignores_pycache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app_dir = Path(tmp)
            (app_dir / "main.py").write_text("print('v1')\n", encoding="utf-8")
            cache = app_dir / "__pycache__"
            cache.mkdir()
            (cache / "main.cpython-312.pyc").write_text("cache", encoding="utf-8")
            first = snapshot_api_code(app_dir)
            self.assertEqual([item[0] for item in first], ["main.py"])
            (app_dir / "main.py").write_text("print('v2')\n", encoding="utf-8")
            self.assertNotEqual(snapshot_api_code(app_dir), first)
            (app_dir / "sub").mkdir()
            (app_dir / "sub" / "worker.py").write_text("x = 1\n", encoding="utf-8")
            names = [item[0] for item in snapshot_api_code(app_dir)]
            self.assertEqual(names, ["main.py", "sub/worker.py"])


class _CaptureHandler(logging.Handler):
    """把看门狗日志收集到列表，供测试断言日志内容。"""

    def __init__(self, messages: list[str]) -> None:
        super().__init__()
        self.messages = messages
        self.setFormatter(logging.Formatter("%(levelname)s %(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(self.format(record))


class _FakeProc:
    """可控制退出时机的受托管进程替身，兼容 stop_managed_processes 所需接口。"""

    def __init__(self, name: str, pid: int, alive_polls: int | None) -> None:
        self.name = name
        self.pid = pid
        self.exit_code: int | None = None
        self._polls = 0
        self._alive_polls = alive_polls
        self._closed = False

    def poll(self) -> int | None:
        self._polls += 1
        if (
            self._alive_polls is not None
            and self.exit_code is None
            and self._polls > self._alive_polls
        ):
            self.exit_code = 1
        return self.exit_code

    def is_active(self) -> bool:
        return self.poll() is None

    def request_stop(self) -> None:
        self.exit_code = 0

    def force_kill(self) -> None:
        self.exit_code = -9

    def close(self) -> None:
        self._closed = True


class _FakeStack:
    """LocalStack 测试替身：记录各服务启动次数，按计划让指定实例退出。"""

    def __init__(
        self,
        logger: logging.Logger,
        *,
        alive_plan: dict[str, list[int | None]] | None = None,
    ) -> None:
        self.started: dict[str, int] = {}
        self.procs: dict[str, _FakeProc] = {}
        self.stopped = False
        self._seq = 0
        self._alive_plan = {
            key: list(values) for key, values in (alive_plan or {}).items()
        }

    def _next_alive_polls(self, key: str) -> int | None:
        plan = self._alive_plan.get(key)
        if plan:
            return plan.pop(0)
        return None

    def start_service(self, key: str) -> _FakeProc:
        self._seq += 1
        self.started[key] = self.started.get(key, 0) + 1
        proc = _FakeProc(key, 1000 + self._seq, self._next_alive_polls(key))
        self.procs[key] = proc
        return proc

    def detach_service(self, key: str) -> _FakeProc | None:
        return self.procs.pop(key, None)

    def stop_all(self, timeout: float, *, include_detached: bool = True) -> None:
        self.stopped = True
        self.procs.clear()


class _FakeLock:
    """单实例锁测试替身：不触碰文件系统锁，避免与真实后台看门狗冲突。"""

    def __init__(self, _path: Path) -> None:
        return None

    def acquire(self) -> None:
        return None

    def release(self) -> None:
        return None


class _WatchdogHarness:
    """在后台线程运行 run_local 的测试夹具：注入伪进程栈、伪锁与停止事件。

    默认 API 就绪探测直接返回 True，snapshot_api_code 返回固定签名；需要验证
    启动宽限失败或代码热重载时可通过探针 / snapshot 参数覆盖。
    """

    def __init__(
        self,
        *,
        service_keys: tuple[str, ...],
        config: WatchdogConfig | None = None,
        alive_plan: dict[str, list[int | None]] | None = None,
        probe: object | None = None,
        snapshot: object | None = None,
    ) -> None:
        self.service_keys = service_keys
        self.config = config or make_config()
        self.alive_plan = alive_plan
        self.probe = (lambda _url, _timeout: True) if probe is None else probe
        self.snapshot = (
            (lambda app_dir=None: ()) if snapshot is None else snapshot
        )
        self.messages: list[str] = []
        self.stop_events: list[threading.Event] = []
        self.stacks: list[_FakeStack] = []
        self.logger = logging.getLogger(f"netauto.test.watchdog.{id(self)}")
        self.handler = _CaptureHandler(self.messages)
        self.logger.handlers = [self.handler]
        self.logger.propagate = False
        self.logger.setLevel(logging.INFO)
        self.result: list[int] = []
        self.thread: threading.Thread | None = None
        self._tmp: tempfile.TemporaryDirectory[str] | None = None
        self._patches: list[object] = []

    @property
    def stack(self) -> _FakeStack:
        return self.stacks[0]

    def __enter__(self) -> "_WatchdogHarness":
        import app.watchdog as watchdog_mod

        self._tmp = tempfile.TemporaryDirectory()
        outer = self
        alive_plan = self.alive_plan

        class _StackFactory(_FakeStack):
            def __init__(self, logger: logging.Logger) -> None:
                super().__init__(logger, alive_plan=alive_plan)
                outer.stacks.append(self)

        self._patches = [
            mock.patch.dict(
                os.environ,
                {
                    "LOG_DIR": self._tmp.name,
                    "RUNTIME_MODE": "eager",
                    "BACKEND_PORT": "18999",
                },
            ),
            mock.patch.object(
                watchdog_mod, "available_service_keys", return_value=self.service_keys
            ),
            mock.patch.object(
                watchdog_mod,
                "install_stop_handlers",
                side_effect=lambda ev: self.stop_events.append(ev),
            ),
            mock.patch.object(watchdog_mod, "LocalStack", _StackFactory),
            mock.patch.object(watchdog_mod, "SingleInstanceLock", _FakeLock),
            mock.patch.object(watchdog_mod, "snapshot_api_code", self.snapshot),
        ]
        for patch in self._patches:
            patch.start()
        self.thread = threading.Thread(
            target=lambda: self.result.append(
                watchdog_mod.run_local(self.config, self.logger, probe=self.probe)
            ),
            name="test-watchdog-run-local",
            daemon=True,
        )
        self.thread.start()
        return self

    def wait_until(self, predicate: object, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():  # type: ignore[operator]
                return
            time.sleep(0.01)

    def close(self) -> int:
        if self.stop_events and not self.stop_events[0].is_set():
            self.stop_events[0].set()
        if self.thread is not None:
            self.thread.join(timeout=5.0)
            if self.thread.is_alive():
                raise AssertionError("看门狗线程未在超时内退出")
        return self.result[0] if self.result else -1

    def __exit__(self, exc_type, exc, tb) -> None:
        try:
            if self.thread is not None and self.thread.is_alive():
                self.close()
        finally:
            for patch in reversed(self._patches):
                patch.stop()
            self.logger.handlers = []
            self.logger.propagate = True
            if self._tmp is not None:
                self._tmp.cleanup()


class TestRunLocalSupervision(unittest.TestCase):
    def test_only_failed_service_restarts_and_window_release_retries(self) -> None:
        config = make_config(
            restart_limit=2,
            restart_window=0.3,
            restart_backoff_seconds=(0.01,),
        )
        with _WatchdogHarness(
            service_keys=("api", "file-server"),
            config=config,
            # 文件服务器每次启动后第一次轮询即退出，API 持续存活
            alive_plan={"file-server": [0] * 10},
        ) as harness:
            harness.wait_until(
                lambda: any("窗口释放自动重试" in item for item in harness.messages)
                and bool(harness.stacks)
                and harness.stack.started.get("file-server", 0) >= 4,
                timeout=5.0,
            )
            self.assertEqual(harness.stack.started.get("api"), 1)
            self.assertGreaterEqual(harness.stack.started.get("file-server", 0), 4)
            self.assertEqual(harness.close(), 0)
        self.assertTrue(harness.stack.stopped)
        joined = "\n".join(harness.messages)
        self.assertIn("API 启动就绪，开始启动依赖服务", joined)
        self.assertIn("开始第 1/2 次自动拉起", joined)
        self.assertIn("开始第 2/2 次自动拉起", joined)
        self.assertIn("窗口释放自动重试", joined)

    def test_manual_restart_file_restarts_only_api_and_frontend(self) -> None:
        with _WatchdogHarness(
            service_keys=("api", "file-server", "frontend"),
            config=make_config(restart_window=60.0),
        ) as harness:
            harness.wait_until(
                lambda: bool(harness.stacks)
                and harness.stack.started.get("api", 0) >= 1
                and harness.stack.started.get("frontend", 0) >= 1
                and harness.stack.started.get("file-server", 0) >= 1
            )
            # 模拟系统设置页提交「重启服务」请求：只重启 API 与前端 Web
            request = write_watchdog_restart_request(
                ["api", "frontend"], delay_seconds=0.0
            )
            restart_path = watchdog_restart_path()
            harness.wait_until(
                lambda: harness.stack.started.get("api", 0) >= 2
                and harness.stack.started.get("frontend", 0) >= 2
            )
            self.assertFalse(restart_path.exists())
            self.assertEqual(harness.close(), 0)
            self.assertEqual(harness.stack.started.get("api"), 2)
            self.assertEqual(harness.stack.started.get("frontend"), 2)
            # 文件服务器等其他服务不参与手动重启
            self.assertEqual(harness.stack.started.get("file-server"), 1)
        self.assertTrue(request["request_id"])
        joined = "\n".join(harness.messages)
        self.assertIn("检测到手动重启请求（服务=api、frontend）", joined)
        self.assertIn("API 手动重启完成（PID=", joined)
        self.assertIn("前端 Vite 手动重启完成（PID=", joined)

    def test_stop_request_file_stops_watchdog_and_cleans_pid(self) -> None:
        from app.core.runtime_status import watchdog_pid_path, watchdog_stop_path

        with _WatchdogHarness(service_keys=("api",), config=make_config()) as harness:
            pid_path = watchdog_pid_path()
            stop_path = watchdog_stop_path()
            harness.wait_until(pid_path.exists)
            self.assertTrue(pid_path.exists())
            self.assertEqual(
                json.loads(pid_path.read_text(encoding="utf-8"))["pid"], os.getpid()
            )
            # 写入停止请求文件（模拟后台 stop 命令的跨进程兜底停止）
            stop_path.write_text("{}", encoding="utf-8")
            harness.thread.join(timeout=5.0)
            self.assertFalse(harness.thread.is_alive())
            self.assertEqual(harness.result, [0])
            self.assertTrue(harness.stop_events and harness.stop_events[0].is_set())
            self.assertFalse(pid_path.exists())
            self.assertFalse(stop_path.exists())

    def test_api_startup_exit_retries_without_consuming_restart_quota(self) -> None:
        # API 每次启动后第一次轮询即退出；自动拉起配额为 1，启动阶段失败重试不应消耗配额
        config = make_config(
            restart_limit=1, restart_window=3600.0, startup_grace=5.0
        )
        with _WatchdogHarness(
            service_keys=("api", "file-server"),
            config=config,
            alive_plan={"api": [0, 0, 0, 0]},
        ) as harness:
            harness.wait_until(
                lambda: bool(harness.stacks)
                and harness.stack.started.get("api", 0) >= 3
            )
            self.assertGreaterEqual(harness.stack.started.get("api", 0), 3)
            # API 尚未就绪，依赖服务保持未启动
            self.assertIsNone(harness.stack.started.get("file-server"))
            self.assertEqual(harness.close(), 0)
        joined = "\n".join(harness.messages)
        self.assertIn("API 启动阶段进程已退出（退出码=1）", joined)
        self.assertNotIn("开始第", joined)

    def test_api_startup_grace_timeout_restarts_api_before_dependents(self) -> None:
        config = make_config(startup_grace=0.05, poll_interval=0.01)
        with _WatchdogHarness(
            service_keys=("api", "file-server"),
            config=config,
            probe=lambda _url, _timeout: False,
        ) as harness:
            harness.wait_until(
                lambda: bool(harness.stacks)
                and harness.stack.started.get("api", 0) >= 2
            )
            self.assertGreaterEqual(harness.stack.started.get("api", 0), 2)
            self.assertIsNone(harness.stack.started.get("file-server"))
            self.assertEqual(harness.close(), 0)
        joined = "\n".join(harness.messages)
        self.assertIn("启动宽限期 0.05 秒内未通过健康检查", joined)

    def test_runtime_api_exit_auto_restarts_and_consumes_quota(self) -> None:
        config = make_config(
            restart_limit=2, restart_window=3600.0, restart_backoff_seconds=(0.01,)
        )
        with _WatchdogHarness(
            service_keys=("api",),
            config=config,
            # 首个 API 实例经过 2 次轮询后退出，后续实例持续存活
            alive_plan={"api": [2, None]},
        ) as harness:
            harness.wait_until(
                lambda: bool(harness.stacks)
                and harness.stack.started.get("api", 0) >= 2
                and "开始第 1/2 次自动拉起" in "\n".join(harness.messages),
            )
            self.assertEqual(harness.stack.started.get("api"), 2)
            self.assertEqual(harness.close(), 0)
        joined = "\n".join(harness.messages)
        self.assertIn("API 进程已退出（退出码=1）", joined)
        self.assertIn("开始第 1/2 次自动拉起", joined)

    def test_api_code_change_debounce_restarts_without_quota(self) -> None:
        signature = {"value": (("main.py", 1, 1),)}

        def fake_snapshot(app_dir=None):
            return signature["value"]

        config = make_config(api_reload_debounce=0.05, restart_limit=1)
        with _WatchdogHarness(
            service_keys=("api", "file-server"),
            config=config,
            snapshot=fake_snapshot,
        ) as harness:
            harness.wait_until(
                lambda: bool(harness.stacks)
                and harness.stack.started.get("api") == 1
                and harness.stack.started.get("file-server") == 1
            )
            signature["value"] = (("main.py", 2, 2),)
            harness.wait_until(
                lambda: bool(harness.stacks)
                and harness.stack.started.get("api", 0) >= 2
            )
            self.assertEqual(harness.stack.started.get("api"), 2)
            self.assertEqual(harness.stack.started.get("file-server"), 1)
            self.assertEqual(harness.close(), 0)
        joined = "\n".join(harness.messages)
        self.assertIn("检测到 API 代码文件变更", joined)
        self.assertIn("API 代码变更防抖结束，开始重启 API（不计入自动拉起配额）", joined)
        self.assertIn("API API 代码变更完成（PID=", joined)
        self.assertNotIn("开始第", joined)


class TestWindowsBatchScripts(unittest.TestCase):
    """Windows 批处理脚本编码与行尾检查：GBK(CP936) + CRLF，防止 cmd 解析中文时错行。"""

    def test_batch_scripts_use_gbk_crlf_and_watchdog_commands(self) -> None:
        root = BACKEND_DIR.parent
        for name in ("start_windows.bat", "stop_windows.bat"):
            raw = (root / name).read_bytes()
            # 不使用 UTF-8 BOM（cmd 会把 BOM 当作命令字符）
            self.assertNotEqual(raw[:3], b"\xef\xbb\xbf", name)
            # 不允许存在裸 LF，避免 cmd 将中文注释与下一行命令拼接
            self.assertEqual(raw.replace(b"\r\n", b"").count(b"\n"), 0, name)
            self.assertGreater(raw.count(b"\r\n"), 0, name)
            text = raw.decode("gbk")
            self.assertIn("chcp 936 >nul", text, name)
            # 读取 UTF-8 .env 时临时切换代码页，读完切回 936
            self.assertIn("chcp 65001 >nul", text, name)
            self.assertIn("app.watchdog", text, name)
        start = (root / "start_windows.bat").read_bytes().decode("gbk")
        stop = (root / "stop_windows.bat").read_bytes().decode("gbk")
        self.assertIn("-m app.watchdog start", start)
        self.assertIn("-m app.watchdog stop", stop)
        gitattributes = (root / ".gitattributes").read_text(encoding="utf-8")
        self.assertIn("*.bat text eol=crlf", gitattributes)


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


class TestWindowsIndependentConsole(unittest.TestCase):
    """验证 Windows 下看门狗与每个受托管服务使用独立隐藏控制台。"""

    @unittest.skipUnless(os.name == "nt", "仅 Windows 需要独立隐藏控制台")
    def test_hidden_console_kwargs_creates_hidden_new_console(self) -> None:
        kwargs = windows_hidden_console_kwargs()
        self.assertEqual(kwargs["creationflags"], CREATE_NEW_CONSOLE)
        startupinfo = kwargs["startupinfo"]
        self.assertTrue(startupinfo.dwFlags & STARTF_USESHOWWINDOW)
        self.assertEqual(startupinfo.wShowWindow, SW_HIDE)
        # 非 Windows 平台返回空字典，不影响 POSIX 独立会话逻辑
        with mock.patch("app.watchdog.os.name", "posix"):
            self.assertEqual(windows_hidden_console_kwargs(), {})

    @unittest.skipUnless(os.name == "nt", "仅 Windows 需要验证创建参数")
    def test_local_stack_start_passes_independent_hidden_console(self) -> None:
        import app.watchdog as watchdog_mod

        captured: dict[str, object] = {}

        class _FakePopen:
            def __init__(self, command: list[str], **kwargs: object) -> None:
                captured["command"] = command
                captured["kwargs"] = kwargs
                self.pid = 4321
                self._handle = 0
                self.stdout = io.BytesIO(b"")

            def poll(self) -> int | None:
                return None

        class _FakeWriter:
            def write(self, _text: str) -> None:
                return None

            def flush(self) -> None:
                return None

        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            os.environ, {"LOG_DIR": tmp}
        ), mock.patch.object(
            watchdog_mod, "_log_writer_for", return_value=_FakeWriter()
        ), mock.patch.object(
            watchdog_mod, "_WindowsJob"
        ) as job_cls, mock.patch.object(
            watchdog_mod.subprocess, "Popen", side_effect=_FakePopen
        ):
            job_cls.create.return_value = None
            stack = LocalStack(logging.getLogger("netauto.test.windows_console"))
            proc = stack.start_service("api")
            time.sleep(0.05)
            self.assertEqual(proc.pid, 4321)
            kwargs = captured["kwargs"]
            assert isinstance(kwargs, dict)
            self.assertEqual(kwargs["creationflags"], CREATE_NEW_CONSOLE)
            startupinfo = kwargs["startupinfo"]
            self.assertTrue(startupinfo.dwFlags & STARTF_USESHOWWINDOW)
            self.assertEqual(startupinfo.wShowWindow, SW_HIDE)
            self.assertIs(kwargs["stdin"], subprocess.DEVNULL)
            self.assertIs(kwargs["stdout"], subprocess.PIPE)
            self.assertIs(kwargs["stderr"], subprocess.STDOUT)
            command = captured["command"]
            assert isinstance(command, list)
            # API 以单进程运行（不再使用 --reload），代码变更由看门狗监测后重启接管
            self.assertNotIn("--reload", command)

    @unittest.skipUnless(os.name == "nt", "仅 Windows 需要验证控制台停止信号")
    def test_request_stop_uses_console_break_helper_for_hidden_console(self) -> None:
        import app.watchdog as watchdog_mod

        class _FakePopen:
            pid = 2468
            stdout = io.BytesIO(b"")

            def poll(self) -> int | None:
                return None

        class _FakeWriter:
            def write(self, _text: str) -> None:
                return None

            def flush(self) -> None:
                return None

        proc = ManagedProcess("API", _FakePopen(), _FakeWriter())  # type: ignore[arg-type]
        with mock.patch.object(
            watchdog_mod, "_send_windows_console_break", return_value=True
        ) as send_break, mock.patch.object(watchdog_mod.os, "kill") as os_kill:
            proc.request_stop()
            send_break.assert_called_once_with(2468)
            os_kill.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "仅 Windows 需要真实隐藏控制台")
    def test_console_break_signal_reaches_child_in_hidden_console(self) -> None:
        """真实拉起独立隐藏控制台子进程，验证附加控制台发送 CTRL_BREAK 生效。"""
        import app.watchdog as watchdog_mod

        with tempfile.TemporaryDirectory(dir=BACKEND_DIR / "tests") as tmp:
            marker = Path(tmp) / "marker.txt"
            script = Path(tmp) / "child.py"
            script.write_text(
                "import pathlib, signal, sys, time\n"
                "marker = pathlib.Path(sys.argv[1])\n"
                "def handler(signum, frame):\n"
                "    marker.write_text(f'got {signum}', encoding='utf-8')\n"
                "    sys.exit(0)\n"
                "signal.signal(signal.SIGBREAK, handler)\n"
                "marker.write_text('started', encoding='utf-8')\n"
                "while True:\n"
                "    time.sleep(0.05)\n",
                encoding="utf-8",
            )
            kwargs: dict[str, object] = {
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
            }
            kwargs.update(windows_hidden_console_kwargs())
            child = subprocess.Popen(
                [sys.executable, str(script), str(marker)],
                **kwargs,  # type: ignore[arg-type]
            )
            try:
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline:
                    if marker.exists() and marker.read_text(encoding="utf-8") == "started":
                        break
                    time.sleep(0.05)
                self.assertTrue(marker.exists())
                self.assertTrue(watchdog_mod._send_windows_console_break(child.pid))
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline:
                    if marker.read_text(encoding="utf-8") != "started":
                        break
                    time.sleep(0.05)
                self.assertTrue(marker.read_text(encoding="utf-8").startswith("got "))
                self.assertEqual(child.wait(timeout=5), 0)
            finally:
                if child.poll() is None:
                    child.kill()
                child.wait(timeout=5)

    @unittest.skipUnless(os.name == "nt", "仅 Windows 需要真实隐藏控制台")
    def test_stop_watchdog_signals_hidden_console_process_and_cleans_state(self) -> None:
        import app.watchdog as watchdog_mod
        from app.core.runtime_status import watchdog_pid_path, watchdog_stop_path

        with tempfile.TemporaryDirectory(dir=BACKEND_DIR / "tests") as tmp:
            marker = Path(tmp) / "stopped.txt"
            script = Path(tmp) / "fake_watchdog.py"
            script.write_text(
                "import pathlib, signal, sys, time\n"
                "marker = pathlib.Path(sys.argv[1])\n"
                "def handler(signum, frame):\n"
                "    marker.write_text('stopped', encoding='utf-8')\n"
                "    sys.exit(0)\n"
                "signal.signal(signal.SIGBREAK, handler)\n"
                "marker.write_text('ready', encoding='utf-8')\n"
                "while True:\n"
                "    time.sleep(0.05)\n",
                encoding="utf-8",
            )
            kwargs: dict[str, object] = {
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
            }
            kwargs.update(windows_hidden_console_kwargs())
            child = subprocess.Popen(
                [sys.executable, str(script), str(marker)],
                **kwargs,  # type: ignore[arg-type]
            )
            try:
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline:
                    if marker.exists() and marker.read_text(encoding="utf-8") == "ready":
                        break
                    time.sleep(0.05)
                self.assertTrue(marker.exists())
                with mock.patch.dict(os.environ, {"LOG_DIR": tmp}):
                    pid_path = watchdog_pid_path()
                    stop_path = watchdog_stop_path()
                    pid_path.parent.mkdir(parents=True, exist_ok=True)
                    pid_path.write_text(
                        json.dumps({"pid": child.pid, "started_at": time.time()}),
                        encoding="utf-8",
                    )
                    self.assertEqual(stop_watchdog(timeout=10.0), 0)
                    self.assertTrue(marker.exists())
                    self.assertEqual(marker.read_text(encoding="utf-8"), "stopped")
                    self.assertFalse(pid_path.exists())
                    self.assertFalse(stop_path.exists())
                child.wait(timeout=5)
            finally:
                if child.poll() is None:
                    child.kill()
                child.wait(timeout=5)


class TestWatchdogPidRecord(unittest.TestCase):
    def test_write_pid_includes_creation_time_and_rejects_reused_pid(self) -> None:
        import app.watchdog as watchdog_mod

        with tempfile.TemporaryDirectory() as tmp:
            pid_path = Path(tmp) / "watchdog.pid"
            self.assertIsNotNone(watchdog_mod._process_creation_time(os.getpid()))
            watchdog_mod._write_watchdog_pid(pid_path)
            record = watchdog_mod._read_watchdog_pid_record(pid_path)
            assert record is not None
            self.assertEqual(record["pid"], os.getpid())
            self.assertIn("process_created_at", record)
            self.assertTrue(watchdog_mod._watchdog_record_alive(record))
            stale = dict(record)
            stale["process_created_at"] = "stale-creation-time"
            self.assertFalse(watchdog_mod._watchdog_record_alive(stale))
            pid_path.write_text(json.dumps(stale), encoding="utf-8")
            self.assertIsNone(watchdog_mod._read_live_watchdog_pid(pid_path))

    def test_stop_watchdog_does_not_signal_when_pid_reused(self) -> None:
        import app.watchdog as watchdog_mod

        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            os.environ, {"LOG_DIR": tmp}
        ):
            pid_path = watchdog_mod.watchdog_pid_path()
            pid_path.parent.mkdir(parents=True, exist_ok=True)
            pid_path.write_text(
                json.dumps(
                    {
                        "pid": os.getpid(),
                        "started_at": time.time(),
                        "process_created_at": "not-matching",
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.object(
                watchdog_mod, "_send_windows_console_break"
            ) as send_break, mock.patch.object(watchdog_mod.os, "kill") as kill:
                self.assertEqual(watchdog_mod.stop_watchdog(timeout=0.2), 0)
            send_break.assert_not_called()
            # POSIX 下校验 PID 是否存活会调用 os.kill(pid, 0)，信号 0 仅探测而不发送终止信号；
            # Windows 下进程存活检查走系统 API，不会经过 os.kill，因此这里统一校验所有调用都不是终止信号。
            for call in kill.call_args_list:
                self.assertEqual(call.args[1], 0)
            self.assertFalse(pid_path.exists())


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
