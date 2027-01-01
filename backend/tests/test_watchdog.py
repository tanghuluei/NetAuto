"""本地看门狗核心逻辑单元测试（仅使用标准库 unittest）。"""

from __future__ import annotations

import io
import json
import logging
import os
import socket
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
    INSTANCE_TOKEN_ENV,
    read_service_status,
    remove_service_status,
    service_heartbeat_age,
    service_status_path,
    status_matches_process,
    watchdog_restart_path,
    write_service_heartbeat,
    write_service_status,
    write_watchdog_restart_request,
)
from app.watchdog import (  # noqa: E402
    CREATE_NEW_CONSOLE,
    STARTF_USESHOWWINDOW,
    SW_HIDE,
    ApiGuard,
    LocalStack,
    ManagedProcess,
    RestartBudget,
    SingleInstanceLock,
    WatchdogConfig,
    backend_service_log_path,
    celery_loop_heartbeat_status,
    configured_runtime_mode,
    frontend_log_path,
    probe_celery_loop_heartbeat,
    probe_file_server_health,
    probe_health,
    probe_port_listening,
    probe_radius_health,
    probe_tcp_port,
    stop_watchdog,
    windows_hidden_console_kwargs,
)


def make_config(**overrides: object) -> WatchdogConfig:
    """构造测试用短超时配置，避免单元测试等待真实默认秒数。"""
    base = dict(
        api_health_url="http://127.0.0.1:9/health",
        poll_interval=0.01,
        http_timeout=0.2,
        failure_threshold=2,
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
                "WATCHDOG_RESTART_LIMIT": "3",
                "WATCHDOG_RESTART_WINDOW": "1800",
                "WATCHDOG_STABLE_RESET": "72000",
            },
        )
        self.assertEqual(cfg.poll_interval, 1.5)
        self.assertEqual(cfg.failure_threshold, 4)
        self.assertEqual(cfg.restart_limit, 3)
        self.assertEqual(cfg.restart_window, 1800.0)
        self.assertEqual(cfg.stable_reset, 72000.0)
        with self.assertRaises(ValueError):
            WatchdogConfig.from_env("http://x/health", {"WATCHDOG_POLL_INTERVAL": "0"})
        with self.assertRaises(ValueError):
            WatchdogConfig.from_env("http://x/health", {"WATCHDOG_RESTART_LIMIT": "0"})

    def test_default_poll_interval_is_three_seconds(self) -> None:
        # 默认健康探测 / 监控间隔为 3 秒
        self.assertEqual(WatchdogConfig("http://127.0.0.1:8000/health").poll_interval, 3.0)
        self.assertEqual(
            WatchdogConfig.from_env("http://127.0.0.1:8000/health", {}).poll_interval,
            3.0,
        )

    def test_celery_heartbeat_timeout_config_default_and_override(self) -> None:
        # Celery 主循环心跳默认超过 15 秒未刷新判定异常，并支持环境变量覆盖
        self.assertEqual(
            WatchdogConfig("http://127.0.0.1:8000/health").celery_heartbeat_timeout,
            15.0,
        )
        cfg = WatchdogConfig.from_env(
            "http://127.0.0.1:8000/health",
            {"WATCHDOG_CELERY_HEARTBEAT_TIMEOUT": "12"},
        )
        self.assertEqual(cfg.celery_heartbeat_timeout, 12.0)
        with self.assertRaises(ValueError):
            WatchdogConfig.from_env(
                "http://127.0.0.1:8000/health",
                {"WATCHDOG_CELERY_HEARTBEAT_TIMEOUT": "0"},
            )

    def test_configured_runtime_mode_prefers_runtime_and_falls_back_legacy(self) -> None:
        # 新变量 RUNTIME_MODE 优先；仅配置旧变量 TASK_MODE 时仍兼容读取
        self.assertEqual(configured_runtime_mode({"RUNTIME_MODE": " Celery "}), "celery")
        self.assertEqual(configured_runtime_mode({"TASK_MODE": "celery"}), "celery")
        self.assertEqual(
            configured_runtime_mode({"RUNTIME_MODE": "eager", "TASK_MODE": "celery"}),
            "eager",
        )
        self.assertEqual(configured_runtime_mode({}), "")

    def test_failure_threshold_override_triggers_on_first_failure(self) -> None:
        # 保留单服务阈值覆盖能力（供特殊场景 / 测试使用）
        guard = ApiGuard(make_config(failure_threshold=3), failure_threshold=1)
        self.assertTrue(guard.observe(True, now=1.0).just_became_healthy)
        decision = guard.observe(False, now=2.0)
        self.assertIsNotNone(decision.failure_reason)
        self.assertIn("阈值 1", decision.failure_reason or "")

    def test_default_failure_threshold_is_two_for_all_services(self) -> None:
        # 所有服务统一使用默认连续失败阈值 2 次：第二次连续失败才判定异常
        cfg = WatchdogConfig("http://127.0.0.1:8000/health")
        self.assertEqual(cfg.failure_threshold, 2)
        self.assertEqual(
            WatchdogConfig.from_env("http://127.0.0.1:8000/health", {}).failure_threshold,
            2,
        )
        guard = ApiGuard(cfg)
        self.assertTrue(guard.observe(True, now=1.0).just_became_healthy)
        self.assertIsNone(guard.observe(False, now=2.0).failure_reason)
        decision = guard.observe(False, now=3.0)
        self.assertIn("连续 2 次", decision.failure_reason or "")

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
        cfg = make_config(failure_threshold=2)
        guard = ApiGuard(cfg)
        self.assertFalse(guard.observe(False, now=1.0).just_became_healthy)
        armed = guard.observe(True, now=2.0)
        self.assertTrue(armed.just_became_healthy)
        self.assertIsNone(armed.failure_reason)

        self.assertIsNone(guard.observe(False, now=3.0).failure_reason)
        # 一次成功会清零连续失败计数
        self.assertIsNone(guard.observe(True, now=4.0).failure_reason)
        self.assertEqual(guard.consecutive_failures, 0)
        self.assertIsNone(guard.observe(False, now=5.0).failure_reason)
        self.assertIsNotNone(guard.observe(False, now=6.0).failure_reason)

    def test_healthy_after_grace_still_accepted(self) -> None:
        guard = ApiGuard(make_config(startup_grace=1.0))
        self.assertIsNone(guard.observe(False, now=0.0).failure_reason)
        # 在宽限期边界刚好恢复时按健康处理，不误判超时
        self.assertTrue(guard.observe(True, now=1.0).just_became_healthy)

    def test_resume_gap_detection_and_new_config_env(self) -> None:
        from app.watchdog import _resume_gap_detected

        self.assertFalse(_resume_gap_detected(None, 100.0, 10.0))
        self.assertFalse(_resume_gap_detected(100.0, 109.9, 10.0))
        self.assertTrue(_resume_gap_detected(100.0, 110.0, 10.0))
        cfg = WatchdogConfig.from_env(
            "http://127.0.0.1:8000/health",
            {
                "WATCHDOG_RESUME_DETECT_GAP": "12",
                "WATCHDOG_RESUME_GRACE": "25",
                "WATCHDOG_RELOAD_GRACE": "0",
                "WATCHDOG_RESTART_BACKOFF_SECONDS": "1,5,20",
                "WATCHDOG_STABLE_BACKOFF_RESET": "300",
            },
        )
        self.assertEqual(cfg.resume_detect_gap, 12.0)
        self.assertEqual(cfg.resume_grace, 25.0)
        self.assertEqual(cfg.reload_grace, 0.0)
        self.assertEqual(cfg.restart_backoff_seconds, (1.0, 5.0, 20.0))
        self.assertEqual(cfg.stable_backoff_reset, 300.0)
        with self.assertRaises(ValueError):
            WatchdogConfig.from_env(
                "http://x/health", {"WATCHDOG_RESTART_BACKOFF_SECONDS": "1,0,3"}
            )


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

class TestPortHealthProbes(unittest.TestCase):
    def test_tcp_port_listener_and_connect_probe(self) -> None:
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        port = server.getsockname()[1]
        try:
            self.assertTrue(probe_port_listening("127.0.0.1", port, udp=False))
            self.assertTrue(probe_tcp_port("127.0.0.1", port, 0.5))
        finally:
            server.close()
        self.assertFalse(probe_port_listening("127.0.0.1", port, udp=False))
        self.assertFalse(probe_tcp_port("127.0.0.1", port, 0.1))

    def test_udp_port_listener_probe(self) -> None:
        server = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        server.bind(("127.0.0.1", 0))
        port = server.getsockname()[1]
        try:
            self.assertTrue(probe_port_listening("127.0.0.1", port, udp=True))
        finally:
            server.close()
        self.assertFalse(probe_port_listening("127.0.0.1", port, udp=True))

    def test_service_specific_health_checks_use_status_ports(self) -> None:
        file_status = {
            "pid": 123,
            "bind_host": "0.0.0.0",
            "ftp": {"enabled": True, "running": True, "port": 2121},
            "tftp": {"enabled": True, "running": True, "port": 6969},
        }
        radius_status = {
            "pid": 456,
            "bind_host": "0.0.0.0",
            "auth_port": 11812,
            "acct_port": 11813,
        }
        with mock.patch("app.watchdog.read_service_status", side_effect=[file_status, file_status, radius_status, radius_status]), \
                mock.patch("app.watchdog.probe_port_listening", return_value=True) as listen:
            self.assertTrue(probe_file_server_health(123))
            # 状态文件 pid 与当前托管进程不一致时必须判为不健康
            self.assertFalse(probe_file_server_health(999))
            self.assertTrue(probe_radius_health(456))
            self.assertFalse(probe_radius_health(999))
            self.assertEqual(listen.call_count, 4)

    def test_runtime_status_file_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"LOG_DIR": tmp}):
                path = service_status_path("file-server")
                # 运行时状态 / 心跳统一收进 logs/.state/heartbeat/
                self.assertEqual(
                    path, Path(tmp) / ".state" / "heartbeat" / "file-server.json"
                )
                write_service_status("file-server", {"value": 1})
                self.assertTrue(path.exists())
                data = read_service_status("file-server")
                self.assertIsNotNone(data)
                assert data is not None
                self.assertEqual(data["value"], 1)
                self.assertEqual(data["pid"], os.getpid())
                remove_service_status("file-server", pid=os.getpid() + 1)
                self.assertTrue(path.exists())
                remove_service_status("file-server", pid=os.getpid())
                self.assertFalse(path.exists())

    def test_watchdog_lock_path_under_state_dir(self) -> None:
        from app.core.runtime_status import watchdog_lock_path

        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(
                watchdog_lock_path(Path(tmp)),
                Path(tmp) / ".state" / "watchdog.lock",
            )

    def test_read_service_status_retries_permission_error_with_short_backoff(self) -> None:
        # 读取心跳文件遇到 PermissionError 时按 100ms、200ms 短退避重试，成功则返回数据
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"LOG_DIR": tmp}):
                write_service_status("file-server", {"value": 7})
                original_read_text = Path.read_text
                attempts = {"count": 0}

                def flaky_read_text(path_self: Path, *args: object, **kwargs: object) -> str:
                    if path_self.name == "file-server.json" and attempts["count"] < 2:
                        attempts["count"] += 1
                        raise PermissionError("文件被占用")
                    return original_read_text(path_self, *args, **kwargs)  # type: ignore[arg-type]

                with mock.patch.object(Path, "read_text", flaky_read_text), mock.patch(
                    "app.core.runtime_status.time.sleep"
                ) as sleep:
                    data = read_service_status("file-server")
                self.assertIsNotNone(data)
                assert data is not None
                self.assertEqual(data["value"], 7)
                self.assertEqual(attempts["count"], 2)
                self.assertEqual(
                    [call.args[0] for call in sleep.call_args_list], [0.1, 0.2]
                )
                # 持续占用超过重试次数后返回 None，不无限阻塞看门狗主循环
                with mock.patch.object(
                    Path, "read_text", side_effect=PermissionError("持续占用")
                ), mock.patch("app.core.runtime_status.time.sleep") as sleep:
                    self.assertIsNone(read_service_status("file-server"))
                self.assertEqual(sleep.call_count, 2)

    def test_write_service_status_retries_replace_once_on_permission_error(self) -> None:
        # 写入端 os.replace 首次遇到 PermissionError 时等待 0.15 秒重试一次；仍失败则抛出并清理临时文件
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"LOG_DIR": tmp}):
                real_replace = os.replace
                calls = {"count": 0}

                def flaky_replace(src: object, dst: object) -> None:
                    calls["count"] += 1
                    if calls["count"] == 1:
                        raise PermissionError("拒绝访问")
                    real_replace(src, dst)  # type: ignore[arg-type]

                with mock.patch(
                    "app.core.runtime_status.os.replace", flaky_replace
                ), mock.patch("app.core.runtime_status.time.sleep") as sleep:
                    write_service_status("file-server", {"value": 8})
                self.assertEqual(calls["count"], 2)
                sleep.assert_called_once_with(0.15)
                data = read_service_status("file-server")
                self.assertIsNotNone(data)
                assert data is not None
                self.assertEqual(data["value"], 8)

                with mock.patch(
                    "app.core.runtime_status.os.replace", side_effect=PermissionError("拒绝访问")
                ) as replace, mock.patch(
                    "app.core.runtime_status.time.sleep"
                ) as sleep:
                    with self.assertRaises(PermissionError):
                        write_service_status("file-server", {"value": 9})
                self.assertEqual(replace.call_count, 2)
                sleep.assert_called_once_with(0.15)
                heartbeat_dir = Path(tmp) / ".state" / "heartbeat"
                self.assertEqual(list(heartbeat_dir.glob(".*.tmp")), [])

    def test_celery_heartbeat_read_failure_retries_after_500ms(self) -> None:
        # 单次心跳读取返回 None 时先等待 500ms 再复查一次，第二次读到有效心跳即判定健康
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(
                os.environ,
                {"LOG_DIR": tmp, INSTANCE_TOKEN_ENV: "token-retry"},
            ):
                write_service_heartbeat("celery-worker", extra={"loop": "test"})
                status = read_service_status("celery-worker")
                assert status is not None
                heartbeat_at = float(status["heartbeat_at"])
                with mock.patch(
                    "app.watchdog.read_service_status", side_effect=[None, status]
                ) as read_mock, mock.patch("app.watchdog.time.sleep") as sleep:
                    ok, reason = celery_loop_heartbeat_status(
                        "celery-worker",
                        99,
                        instance_token="token-retry",
                        timeout=15.0,
                        now=heartbeat_at + 1.0,
                    )
                self.assertTrue(ok, reason)
                self.assertEqual(read_mock.call_count, 2)
                sleep.assert_called_once_with(0.5)

    def test_instance_token_matches_across_venv_launcher_pid_mismatch(self) -> None:
        # Windows venv 启动器 / Celery spawn 下实际写入 PID 可与看门狗托管 PID 不同，
        # 状态文件按实例令牌识别归属，避免把正常服务误判为异常
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(
                os.environ,
                {"LOG_DIR": tmp, INSTANCE_TOKEN_ENV: "token-current"},
            ):
                write_service_status("file-server", {"value": 2})
                status = read_service_status("file-server")
                assert status is not None
                self.assertEqual(status["instance_token"], "token-current")
                self.assertTrue(
                    status_matches_process(
                        status, expected_pid=999999, expected_token="token-current"
                    )
                )
                self.assertFalse(
                    status_matches_process(
                        status, expected_pid=os.getpid(), expected_token="token-old"
                    )
                )
                # 未提供令牌时保持旧行为：按 pid 比对
                self.assertTrue(
                    status_matches_process(status, expected_pid=os.getpid())
                )

    def test_service_heartbeat_age_checks_token_and_freshness(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(
                os.environ,
                {"LOG_DIR": tmp, INSTANCE_TOKEN_ENV: "token-a"},
            ):
                write_service_heartbeat("celery-worker", extra={"loop": "test"})
                status = read_service_status("celery-worker")
                assert status is not None
                heartbeat_at = float(status["heartbeat_at"])
                age = service_heartbeat_age(
                    "celery-worker",
                    12345,
                    expected_token="token-a",
                    now=heartbeat_at + 4.0,
                )
                self.assertAlmostEqual(age or 0.0, 4.0, places=3)
                self.assertIsNone(
                    service_heartbeat_age(
                        "celery-worker",
                        12345,
                        expected_token="token-other",
                        now=heartbeat_at + 4.0,
                    )
                )

    def test_celery_loop_heartbeat_probe_timeout_and_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(
                os.environ,
                {"LOG_DIR": tmp, INSTANCE_TOKEN_ENV: "token-celery"},
            ):
                # 尚未写入心跳：判为不健康，状态文件缺失
                ok, reason = celery_loop_heartbeat_status(
                    "celery-beat", 4321, instance_token="token-celery"
                )
                self.assertFalse(ok)
                self.assertIn("心跳状态文件缺失", reason)

                write_service_heartbeat("celery-beat", extra={"mode": "test"})
                status = read_service_status("celery-beat")
                assert status is not None
                heartbeat_at = float(status["heartbeat_at"])

                # 5 秒写入 + 15 秒阈值：14 秒内正常，超过 15 秒判定主循环心跳超时
                self.assertTrue(
                    probe_celery_loop_heartbeat(
                        "celery-beat",
                        4321,
                        instance_token="token-celery",
                        timeout=15.0,
                        now=heartbeat_at + 14.0,
                    )
                )
                ok, reason = celery_loop_heartbeat_status(
                    "celery-beat",
                    4321,
                    instance_token="token-celery",
                    timeout=15.0,
                    now=heartbeat_at + 15.5,
                )
                self.assertFalse(ok)
                self.assertIn("主循环心跳超时", reason)
                self.assertIn("15.5 秒未刷新", reason)

                # 实例令牌不一致（旧进程遗留心跳）不能算当前实例健康
                self.assertFalse(
                    probe_celery_loop_heartbeat(
                        "celery-beat",
                        4321,
                        instance_token="token-old",
                        timeout=15.0,
                        now=heartbeat_at + 1.0,
                    )
                )

    def test_file_and_radius_health_accept_token_despite_pid_mismatch(self) -> None:
        file_status = {
            "pid": 999,
            "instance_token": "token-a",
            "bind_host": "0.0.0.0",
            "ftp": {"enabled": True, "running": True, "port": 2121},
            "tftp": {"enabled": False, "running": False, "port": 6969},
        }
        radius_status = {
            "pid": 888,
            "instance_token": "token-a",
            "bind_host": "0.0.0.0",
            "auth_port": 11812,
            "acct_port": 11813,
        }
        with mock.patch(
            "app.watchdog.read_service_status",
            side_effect=[file_status, file_status, radius_status, radius_status],
        ), mock.patch("app.watchdog.probe_port_listening", return_value=True):
            self.assertTrue(probe_file_server_health(123, "token-a"))
            self.assertFalse(probe_file_server_health(123, "token-b"))
            self.assertTrue(probe_radius_health(456, "token-a"))
            self.assertFalse(probe_radius_health(456, "token-b"))


class TestRuntimeHeartbeatAndMarkers(unittest.TestCase):
    def test_heartbeat_age_prefers_monotonic_clock_and_falls_back(self) -> None:
        from app.core.runtime_status import heartbeat_age_from_status

        status = {"pid": 1, "heartbeat_at": 1000.0, "heartbeat_mono": 500.0}
        # 墙钟大幅跳变不影响按单调时钟计算的心跳年龄
        self.assertAlmostEqual(
            heartbeat_age_from_status(status, 1, now_mono=504.5) or 0.0, 4.5, places=3
        )
        # 显式传入墙钟 now 且未传 now_mono 时保持旧调用语义
        self.assertAlmostEqual(
            heartbeat_age_from_status(status, 1, now=1004.0) or 0.0, 4.0, places=3
        )
        # 旧状态文件没有 heartbeat_mono 时回退墙钟
        legacy = {"pid": 1, "heartbeat_at": 1000.0}
        self.assertAlmostEqual(
            heartbeat_age_from_status(legacy, 1, now=1004.0) or 0.0, 4.0, places=3
        )

    def test_write_service_heartbeat_includes_monotonic_timestamp(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            os.environ, {"LOG_DIR": tmp}
        ):
            write_service_heartbeat("celery-worker", extra={"loop": "test"})
            status = read_service_status("celery-worker")
            assert status is not None
            self.assertIn("heartbeat_at", status)
            self.assertIn("heartbeat_mono", status)
            self.assertIsInstance(status["heartbeat_mono"], float)
            self.assertAlmostEqual(
                service_heartbeat_age(
                    "celery-worker",
                    os.getpid(),
                    now_mono=float(status["heartbeat_mono"]) + 2.5,
                )
                or 0.0,
                2.5,
                places=3,
            )

    def test_api_reload_marker_tracks_reload_window(self) -> None:
        from app.core.runtime_status import (
            api_reload_in_progress,
            clear_api_reload_marker,
            mark_api_reloading,
        )

        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            os.environ, {"LOG_DIR": tmp}
        ):
            self.assertFalse(api_reload_in_progress(30.0))
            mark_api_reloading()
            self.assertTrue(api_reload_in_progress(30.0))
            marker = Path(tmp) / ".state" / "api.reloading"
            self.assertTrue(marker.exists())
            self.assertFalse(api_reload_in_progress(0.0))
            # 过期标记不无限期掩盖 API 故障
            marker.write_text(
                json.dumps({"reloading_at": time.time() - 100, "pid": 1}),
                encoding="utf-8",
            )
            self.assertFalse(api_reload_in_progress(30.0))
            mark_api_reloading()
            clear_api_reload_marker()
            self.assertFalse(marker.exists())
            self.assertFalse(api_reload_in_progress(30.0))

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

    def test_frontend_probe_checks_instance_token_and_actual_port(self) -> None:
        from app.watchdog import probe_frontend_health

        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            os.environ, {"LOG_DIR": tmp, INSTANCE_TOKEN_ENV: "token-fe"}
        ):
            write_service_status(
                "frontend", {"port": 5188, "bind_host": "127.0.0.1"}
            )
            with mock.patch(
                "app.watchdog.probe_tcp_port", return_value=True
            ) as tcp:
                self.assertTrue(probe_frontend_health(123, "token-fe"))
                tcp.assert_called_once_with("localhost", 5188, 1.0)
            with mock.patch("app.watchdog.probe_tcp_port", return_value=True):
                self.assertFalse(probe_frontend_health(123, "token-other"))


class TestRunLocalSupervision(unittest.TestCase):
    def test_only_failed_service_restarts_and_window_release_retries(self) -> None:
        import logging

        import app.watchdog as watchdog_mod

        messages: list[str] = []

        class _CaptureHandler(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                messages.append(self.format(record))

        class _FakeProc:
            def __init__(self, name: str, pid: int, alive_polls: int) -> None:
                self.name = name
                self.pid = pid
                self.exit_code: int | None = None
                self._polls = 0
                self._alive_polls = alive_polls

            def poll(self) -> int | None:
                self._polls += 1
                if self.exit_code is None and self._polls > self._alive_polls:
                    self.exit_code = 1
                return self.exit_code

            def is_active(self) -> bool:
                return self.poll() is None

            def request_stop(self) -> None:
                self.exit_code = 0

            def force_kill(self) -> None:
                self.exit_code = -9

            def close(self) -> None:
                return None

        instances: list[object] = []

        class _FakeStack:
            def __init__(self, logger: logging.Logger) -> None:
                self.started: dict[str, int] = {}
                self.procs: dict[str, _FakeProc] = {}
                self.stopped = False
                self._seq = 0
                instances.append(self)

            def start_service(self, key: str) -> _FakeProc:
                self._seq += 1
                self.started[key] = self.started.get(key, 0) + 1
                # 文件服务器每次启动后立即退出，API 持续存活
                proc = _FakeProc(key, self._seq, 0 if key == "file-server" else 10**9)
                self.procs[key] = proc
                return proc

            def detach_service(self, key: str) -> _FakeProc | None:
                return self.procs.pop(key, None)

            def stop_all(self, timeout: float, *, include_detached: bool = True) -> None:
                self.stopped = True
                self.procs.clear()

        class _FakeLock:
            def __init__(self, path: Path) -> None:
                self.path = path

            def acquire(self) -> None:
                return None

            def release(self) -> None:
                return None

        stop_events: list[threading.Event] = []
        logger = logging.getLogger("netauto.test.run_local_supervision")
        handler = _CaptureHandler()
        handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
        logger.handlers = [handler]
        logger.propagate = False
        logger.setLevel(logging.INFO)
        config = WatchdogConfig(
            "http://127.0.0.1:18999/health",
            poll_interval=0.01,
            http_timeout=0.05,
            failure_threshold=1,
            startup_grace=5.0,
            stop_timeout=0.05,
            restart_limit=2,
            restart_window=0.3,
            restart_backoff_seconds=(0.01,),
            stable_backoff_reset=0.05,
            stable_reset=86400.0,
        )
        result: list[int] = []
        try:
            with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
                os.environ,
                {"LOG_DIR": tmp, "RUNTIME_MODE": "eager", "BACKEND_PORT": "18999"},
            ), mock.patch.object(
                watchdog_mod,
                "available_service_keys",
                return_value=("api", "file-server"),
            ), mock.patch.object(
                watchdog_mod,
                "install_stop_handlers",
                side_effect=lambda ev: stop_events.append(ev),
            ), mock.patch.object(
                watchdog_mod, "_probe_service_health", return_value=True
            ), mock.patch.object(watchdog_mod, "LocalStack", _FakeStack), mock.patch.object(
                watchdog_mod, "SingleInstanceLock", _FakeLock
            ):
                thread = threading.Thread(
                    target=lambda: result.append(watchdog_mod.run_local(config, logger)),
                    daemon=True,
                )
                thread.start()
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    stack = instances[0] if instances else None
                    if (
                        any("窗口释放自动重试" in item for item in messages)
                        and isinstance(stack, _FakeStack)
                        and stack.started.get("file-server", 0) >= 4
                    ):
                        break
                    time.sleep(0.01)
                self.assertTrue(stop_events, "未捕获到停止事件")
                stop_events[0].set()
                thread.join(timeout=5.0)
                self.assertFalse(thread.is_alive())
                self.assertEqual(result, [0])
                stack = instances[0]
                assert isinstance(stack, _FakeStack)
                # 初始启动 1 次 + 窗口内自动拉起 2 次 + 窗口释放后继续自动拉起（不永久停用）
                self.assertGreaterEqual(stack.started.get("file-server", 0), 4)
                # API 健康且未受影响，只初始启动 1 次
                self.assertEqual(stack.started.get("api"), 1)
                self.assertTrue(stack.stopped)
                joined = "\n".join(messages)
                self.assertIn("开始第 1/2 次自动拉起", joined)
                self.assertIn("开始第 2/2 次自动拉起", joined)
                self.assertIn("窗口释放自动重试", joined)
        finally:
            logger.handlers = []
            logger.propagate = True

    def test_manual_restart_file_restarts_only_api_and_frontend(self) -> None:
        import logging

        import app.watchdog as watchdog_mod

        messages: list[str] = []

        class _CaptureHandler(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                messages.append(self.format(record))

        class _AliveProc:
            name = "API"

            def __init__(self, pid: int) -> None:
                self.pid = pid
                self.exit_code: int | None = None
                self._closed = False

            def poll(self) -> int | None:
                return self.exit_code

            def is_active(self) -> bool:
                return self.exit_code is None

            def request_stop(self) -> None:
                self.exit_code = 0

            def force_kill(self) -> None:
                self.exit_code = -9

            def close(self) -> None:
                self._closed = True

        instances: list[object] = []

        class _FakeStack:
            def __init__(self, logger: logging.Logger) -> None:
                self.started: dict[str, int] = {}
                self.procs: dict[str, _AliveProc] = {}
                self.stopped = False
                self._seq = 0
                instances.append(self)

            def start_service(self, key: str) -> _AliveProc:
                self._seq += 1
                self.started[key] = self.started.get(key, 0) + 1
                proc = _AliveProc(1000 + self._seq)
                proc.name = key
                self.procs[key] = proc
                return proc

            def detach_service(self, key: str) -> _AliveProc | None:
                return self.procs.pop(key, None)

            def stop_all(self, timeout: float, *, include_detached: bool = True) -> None:
                self.stopped = True
                self.procs.clear()

        class _FakeLock:
            def __init__(self, _path: Path) -> None:
                return None

            def acquire(self) -> None:
                return None

            def release(self) -> None:
                return None

        stop_events: list[threading.Event] = []
        logger = logging.getLogger("netauto.test.run_local_manual_restart")
        handler = _CaptureHandler()
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.handlers = [handler]
        logger.propagate = False
        logger.setLevel(logging.INFO)
        config = WatchdogConfig(
            "http://127.0.0.1:18999/health",
            poll_interval=0.01,
            http_timeout=0.05,
            failure_threshold=1,
            startup_grace=5.0,
            stop_timeout=0.05,
            restart_limit=2,
            restart_window=60.0,
            restart_backoff_seconds=(0.01,),
            stable_reset=86400.0,
        )
        result: list[int] = []
        try:
            with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
                os.environ,
                {"LOG_DIR": tmp, "RUNTIME_MODE": "eager", "BACKEND_PORT": "18999"},
            ), mock.patch.object(
                watchdog_mod,
                "available_service_keys",
                return_value=("api", "file-server", "frontend"),
            ), mock.patch.object(
                watchdog_mod,
                "install_stop_handlers",
                side_effect=lambda ev: stop_events.append(ev),
            ), mock.patch.object(
                watchdog_mod, "_probe_service_health", return_value=True
            ), mock.patch.object(
                watchdog_mod, "LocalStack", _FakeStack
            ), mock.patch.object(
                watchdog_mod, "SingleInstanceLock", _FakeLock
            ):
                thread = threading.Thread(
                    target=lambda: result.append(watchdog_mod.run_local(config, logger)),
                    daemon=True,
                )
                thread.start()
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    stack = instances[0] if instances else None
                    if (
                        isinstance(stack, _FakeStack)
                        and stack.started.get("api", 0) >= 1
                        and stack.started.get("frontend", 0) >= 1
                        and stack.started.get("file-server", 0) >= 1
                    ):
                        break
                    time.sleep(0.01)
                stack = instances[0]
                assert isinstance(stack, _FakeStack)
                # 模拟系统设置页提交「重启服务」请求：只重启 API 与前端 Web
                request = write_watchdog_restart_request(
                    ["api", "frontend"], delay_seconds=0.0
                )
                restart_path = watchdog_restart_path()
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    if stack.started.get("api", 0) >= 2 and stack.started.get("frontend", 0) >= 2:
                        break
                    time.sleep(0.01)
                self.assertTrue(stop_events, "未捕获到停止事件")
                stop_events[0].set()
                thread.join(timeout=5.0)
                self.assertFalse(thread.is_alive())
                self.assertEqual(result, [0])
                self.assertEqual(stack.started.get("api"), 2)
                self.assertEqual(stack.started.get("frontend"), 2)
                # 文件服务器等其他服务不参与手动重启
                self.assertEqual(stack.started.get("file-server"), 1)
                self.assertFalse(restart_path.exists())
                self.assertTrue(request["request_id"])
                joined = "\n".join(messages)
                self.assertIn("检测到手动重启请求（服务=api、frontend）", joined)
                self.assertIn("API 手动重启完成", joined)
                self.assertIn("前端 Vite 手动重启完成", joined)
        finally:
            logger.handlers = []
            logger.propagate = True

    def test_stop_request_file_stops_watchdog_and_cleans_pid(self) -> None:
        import logging

        import app.watchdog as watchdog_mod
        from app.core.runtime_status import watchdog_pid_path, watchdog_stop_path

        class _AliveProc:
            name = "API"
            pid = 1111

            def poll(self) -> int | None:
                return None

            def is_active(self) -> bool:
                return True

            def request_stop(self) -> None:
                return None

            def close(self) -> None:
                return None

        class _FakeStack:
            def __init__(self, _logger: logging.Logger) -> None:
                self.stopped = False

            def start_service(self, _key: str) -> _AliveProc:
                return _AliveProc()

            def detach_service(self, _key: str) -> None:
                return None

            def stop_all(self, _timeout: float, *, include_detached: bool = True) -> None:
                self.stopped = True

        class _FakeLock:
            def __init__(self, _path: Path) -> None:
                return None

            def acquire(self) -> None:
                return None

            def release(self) -> None:
                return None

        stop_events: list[threading.Event] = []
        logger = logging.getLogger("netauto.test.run_local_stop_file")
        logger.handlers = []
        logger.propagate = False
        logger.setLevel(logging.INFO)
        config = WatchdogConfig(
            "http://127.0.0.1:18999/health",
            poll_interval=0.01,
            http_timeout=0.05,
            failure_threshold=1,
            startup_grace=5.0,
            stop_timeout=0.05,
        )
        result: list[int] = []
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            os.environ,
            {"LOG_DIR": tmp, "RUNTIME_MODE": "eager", "BACKEND_PORT": "18999"},
        ), mock.patch.object(
            watchdog_mod, "available_service_keys", return_value=("api",)
        ), mock.patch.object(
            watchdog_mod,
            "install_stop_handlers",
            side_effect=lambda ev: stop_events.append(ev),
        ), mock.patch.object(
            watchdog_mod, "_probe_service_health", return_value=True
        ), mock.patch.object(
            watchdog_mod, "LocalStack", _FakeStack
        ), mock.patch.object(
            watchdog_mod, "SingleInstanceLock", _FakeLock
        ):
            thread = threading.Thread(
                target=lambda: result.append(watchdog_mod.run_local(config, logger)),
                daemon=True,
            )
            thread.start()
            pid_path = watchdog_pid_path()
            stop_path = watchdog_stop_path()
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and not pid_path.exists():
                time.sleep(0.01)
            self.assertTrue(pid_path.exists())
            self.assertEqual(
                json.loads(pid_path.read_text(encoding="utf-8"))["pid"], os.getpid()
            )
            # 写入停止请求文件（模拟后台 stop 命令的跨进程兜底停止）
            stop_path.write_text("{}", encoding="utf-8")
            thread.join(timeout=5.0)
            self.assertFalse(thread.is_alive())
            self.assertEqual(result, [0])
            self.assertTrue(stop_events and stop_events[0].is_set())
            self.assertFalse(pid_path.exists())
            self.assertFalse(stop_path.exists())


    def test_api_reload_marker_grace_defers_restart_until_marker_cleared(self) -> None:
        import logging

        import app.watchdog as watchdog_mod
        from app.core.runtime_status import clear_api_reload_marker, mark_api_reloading

        messages: list[str] = []

        class _CaptureHandler(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                messages.append(self.format(record))

        class _AliveProc:
            name = "API"
            pid = 2222

            def __init__(self) -> None:
                self.exit_code: int | None = None

            def poll(self) -> int | None:
                return self.exit_code

            def is_active(self) -> bool:
                return self.exit_code is None

            def request_stop(self) -> None:
                self.exit_code = 0

            def force_kill(self) -> None:
                self.exit_code = -9

            def close(self) -> None:
                return None

        instances: list[object] = []

        class _FakeStack:
            def __init__(self, logger: logging.Logger) -> None:
                self.started = 0
                self.procs: dict[str, _AliveProc] = {}
                instances.append(self)
                messages.append("stack-init")

            def start_service(self, key: str) -> _AliveProc:
                self.started += 1
                proc = _AliveProc()
                self.procs[key] = proc
                return proc

            def detach_service(self, key: str) -> _AliveProc | None:
                return self.procs.pop(key, None)

            def stop_all(self, timeout: float, *, include_detached: bool = True) -> None:
                self.procs.clear()

        class _FakeLock:
            def __init__(self, _path: Path) -> None:
                return None

            def acquire(self) -> None:
                return None

            def release(self) -> None:
                return None

        stop_events: list[threading.Event] = []
        logger = logging.getLogger("netauto.test.run_local_reload_grace")
        handler = _CaptureHandler()
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.handlers = [handler]
        logger.propagate = False
        logger.setLevel(logging.INFO)
        healthy = {"value": True}
        config = WatchdogConfig(
            "http://127.0.0.1:18999/health",
            poll_interval=0.005,
            http_timeout=0.05,
            failure_threshold=1,
            startup_grace=5.0,
            stop_timeout=0.05,
            reload_grace=0.5,
            restart_limit=2,
            restart_window=60.0,
            restart_backoff_seconds=(0.01,),
            stable_reset=86400.0,
        )
        result: list[int] = []
        try:
            with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
                os.environ,
                {"LOG_DIR": tmp, "RUNTIME_MODE": "eager", "BACKEND_PORT": "18999"},
            ), mock.patch.object(
                watchdog_mod, "available_service_keys", return_value=("api",)
            ), mock.patch.object(
                watchdog_mod,
                "install_stop_handlers",
                side_effect=lambda ev: stop_events.append(ev),
            ), mock.patch.object(
                watchdog_mod,
                "_probe_service_health",
                side_effect=lambda *args, **kwargs: healthy["value"],
            ), mock.patch.object(
                watchdog_mod, "LocalStack", _FakeStack
            ), mock.patch.object(
                watchdog_mod, "SingleInstanceLock", _FakeLock
            ):
                thread = threading.Thread(
                    target=lambda: result.append(watchdog_mod.run_local(config, logger)),
                    daemon=True,
                )
                thread.start()
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline and "API 健康检查通过" not in messages:
                    time.sleep(0.005)
                self.assertIn("API 健康检查通过", messages)
                stack = instances[0]
                assert isinstance(stack, _FakeStack)
                self.assertEqual(stack.started, 1)
                # 模拟 API 进入 uvicorn --reload 重载窗口：/health 暂时不可用但进程存活
                mark_api_reloading()
                healthy["value"] = False
                time.sleep(0.12)
                self.assertEqual(stack.started, 1)
                self.assertTrue(any("API 正在热重载" in item for item in messages))
                # 重载完成后标记清理；若 /health 仍失败则按正常故障判定并自动拉起
                clear_api_reload_marker()
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline and stack.started < 2:
                    time.sleep(0.005)
                self.assertGreaterEqual(stack.started, 2)
                self.assertTrue(stop_events)
                stop_events[0].set()
                thread.join(timeout=5.0)
                self.assertFalse(thread.is_alive())
                self.assertEqual(result, [0])
        finally:
            logger.handlers = []
            logger.propagate = True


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
            # API 热重载参数保留：隔离后重载信号只影响 API 自己的控制台
            self.assertIn("--reload", command)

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
