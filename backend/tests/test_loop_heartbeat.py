"""Celery Worker / Beat 主循环自愈触达与 Beat 心跳详情单元测试。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.self_heal import SelfHealConfig, SelfHealMonitor  # noqa: E402
from app.workers.celery_heartbeat import (  # noqa: E402
    BEAT_SELF_HEAL_SERVICE,
    CELERY_LOOP_TOUCH_INTERVAL_SECONDS,
    WORKER_SELF_HEAL_SERVICE,
    LoopSelfHealTouch,
    NetAutoConsumer,
    NetAutoPersistentScheduler,
)


class TestLoopSelfHealTouch(unittest.TestCase):
    def test_throttles_by_interval_and_force_refreshes(self) -> None:
        monitor = mock.Mock()
        now = [100.0]
        touch = LoopSelfHealTouch(
            monitor, "worker-loop", interval=5.0, clock=lambda: now[0]
        )
        self.assertTrue(touch.touch(force=True))
        monitor.touch.assert_called_once_with("worker-loop")
        monitor.touch.reset_mock()
        # 5 秒内重复调用不再刷新时间戳
        now[0] = 104.9
        self.assertFalse(touch.touch())
        monitor.touch.assert_not_called()
        now[0] = 105.0
        self.assertTrue(touch.touch())
        monitor.touch.assert_called_once_with("worker-loop")
        monitor.touch.reset_mock()
        now[0] = 105.1
        self.assertTrue(touch.touch(force=True))
        monitor.touch.assert_called_once_with("worker-loop")


class TestNetAutoConsumerSelfHeal(unittest.TestCase):
    def _make_consumer(self) -> NetAutoConsumer:
        """绕过 Celery Consumer 构造依赖，仅装配自愈触达所需属性。"""
        consumer = object.__new__(NetAutoConsumer)
        consumer._self_heal = SelfHealMonitor(
            WORKER_SELF_HEAL_SERVICE,
            SelfHealConfig(
                enabled=True,
                timeout_seconds=60.0,
                check_interval_seconds=5.0,
                resume_detect_gap_seconds=10.0,
            ),
            exit_func=lambda _code: None,
        )
        consumer._loop_touch = LoopSelfHealTouch(
            consumer._self_heal, "worker-loop"
        )
        consumer._touch_timer_entry = None
        return consumer

    def test_sync_loop_perform_pending_operations_touches_worker_loop(self) -> None:
        consumer = self._make_consumer()
        try:
            with mock.patch.object(
                consumer._self_heal, "touch", wraps=consumer._self_heal.touch
            ) as touch_mock, mock.patch(
                "celery.worker.consumer.Consumer.perform_pending_operations"
            ) as super_pending:
                consumer.perform_pending_operations()
                super_pending.assert_called_once_with()
                touch_mock.assert_called_once_with("worker-loop")
            # 首次触达后自愈监控线程启动并记录组件时间
            self.assertTrue(consumer._self_heal.started)
            self.assertIsNotNone(consumer._self_heal.component_age("worker-loop"))
        finally:
            consumer._self_heal.stop()

    def test_async_loop_register_hooks_repeated_touch_callback(self) -> None:
        consumer = self._make_consumer()
        fake_now = [100.0]
        consumer._loop_touch = LoopSelfHealTouch(
            consumer._self_heal, "worker-loop", clock=lambda: fake_now[0]
        )
        hub = mock.Mock()
        timer_entry = object()
        hub.call_repeatedly.return_value = timer_entry
        try:
            with mock.patch(
                "celery.worker.consumer.Consumer.register_with_event_loop"
            ) as super_register:
                consumer.register_with_event_loop(hub)
                super_register.assert_called_once_with(hub)
            # 注册时立即建立时间戳，并挂载 5 秒重复回调
            self.assertTrue(consumer._self_heal.started)
            self.assertIsNotNone(consumer._self_heal.component_age("worker-loop"))
            hub.call_repeatedly.assert_called_once_with(
                CELERY_LOOP_TOUCH_INTERVAL_SECONDS,
                consumer._refresh_loop_touch,
            )
            self.assertIs(consumer._touch_timer_entry, timer_entry)
            # 回调在主事件循环线程执行，达到间隔后实际刷新自愈时间戳
            with mock.patch.object(
                consumer._self_heal, "touch", wraps=consumer._self_heal.touch
            ) as touch_mock:
                consumer._refresh_loop_touch()
                touch_mock.assert_not_called()
                fake_now[0] = 105.0
                consumer._refresh_loop_touch()
                touch_mock.assert_called_once_with("worker-loop")
        finally:
            consumer._self_heal.stop()

    def test_register_again_cancels_previous_timer(self) -> None:
        consumer = self._make_consumer()
        hub = mock.Mock()
        old_entry = mock.Mock()
        new_entry = mock.Mock()
        hub.call_repeatedly.side_effect = [old_entry, new_entry]
        try:
            with mock.patch(
                "celery.worker.consumer.Consumer.register_with_event_loop"
            ):
                consumer.register_with_event_loop(hub)
                consumer.register_with_event_loop(hub)
            old_entry.cancel.assert_called_once_with()
            self.assertIs(consumer._touch_timer_entry, new_entry)
        finally:
            consumer._self_heal.stop()

    def test_stop_and_shutdown_stop_self_heal_monitor(self) -> None:
        consumer = self._make_consumer()
        consumer._self_heal.touch("worker-loop")
        self.assertTrue(consumer._self_heal.started)
        with mock.patch.object(
            consumer._self_heal, "stop", wraps=consumer._self_heal.stop
        ) as stop_mock, mock.patch(
            "celery.worker.consumer.Consumer.stop"
        ) as super_stop:
            consumer.stop()
            super_stop.assert_called_once_with()
            stop_mock.assert_called_once_with()
        with mock.patch.object(
            consumer._self_heal, "stop", wraps=consumer._self_heal.stop
        ) as stop_mock, mock.patch(
            "celery.worker.consumer.Consumer.shutdown"
        ) as super_shutdown:
            consumer.shutdown()
            super_shutdown.assert_called_once_with()
            stop_mock.assert_called_once_with()


class TestBeatSchedulerSelfHeal(unittest.TestCase):
    def _make_scheduler(self, directory: Path) -> NetAutoPersistentScheduler:
        from celery import Celery

        app = Celery("netauto-self-heal-test")
        app.conf.timezone = "UTC"
        app.conf.enable_utc = True
        return NetAutoPersistentScheduler(
            app,
            schedule={},
            schedule_filename=str(directory / "celerybeat-schedule"),
            lazy=False,
        )

    def test_tick_touches_self_heal_and_caps_interval(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            scheduler = self._make_scheduler(Path(tmp))
            monitor = scheduler._self_heal
            try:
                self.assertFalse(monitor.started)
                # 空计划返回的休眠间隔被限制为触达间隔 5 秒，保证 Beat 空闲时也按节奏刷新
                interval = scheduler.tick()
                self.assertEqual(interval, CELERY_LOOP_TOUCH_INTERVAL_SECONDS)
                self.assertTrue(monitor.started)
                self.assertIsNotNone(monitor.component_age("beat-scheduler"))
                with mock.patch.object(
                    monitor, "stop", wraps=monitor.stop
                ) as stop_mock:
                    scheduler.close()
                    stop_mock.assert_called_once_with()
                self.assertTrue(monitor._stop_event.is_set())
            finally:
                if not monitor._stop_event.is_set():
                    scheduler.close()

    def test_scheduler_service_name_matches_log_service(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            scheduler = self._make_scheduler(Path(tmp))
            try:
                self.assertEqual(scheduler._self_heal.name, BEAT_SELF_HEAL_SERVICE)
            finally:
                scheduler.close()

    def test_worker_service_name_matches_log_service(self) -> None:
        self.assertEqual(WORKER_SELF_HEAL_SERVICE, "celery-worker")
        self.assertEqual(BEAT_SELF_HEAL_SERVICE, "celery-beat")


class TestCeleryAppConfig(unittest.TestCase):
    def test_celery_app_uses_custom_consumer_and_scheduler(self) -> None:
        # 使用子进程验证配置，避免导入 celery_app 触发 setup_logging 影响其他日志单测
        with tempfile.TemporaryDirectory() as tmp:
            env = os.environ.copy()
            env.update(
                {
                    "LOG_DIR": tmp,
                    "NETAUTO_LOG_SERVICE": "worker",
                    "NETAUTO_LOG_STDOUT_CAPTURED": "1",
                    "PYTHONPATH": str(BACKEND_DIR),
                }
            )
            code = (
                "import json; "
                "from app.workers.celery_app import celery_app; "
                "print(json.dumps({"
                "'worker_consumer': celery_app.conf.worker_consumer, "
                "'beat_scheduler': celery_app.conf.beat_scheduler, "
                "'beat_max_loop_interval': float(celery_app.conf.beat_max_loop_interval)"
                "}))"
            )
            result = subprocess.run(
                [sys.executable, "-X", "utf8", "-c", code],
                cwd=str(BACKEND_DIR),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=60,
                check=True,
            )
        payload = json.loads(result.stdout.strip().splitlines()[-1])
        self.assertEqual(
            payload["worker_consumer"],
            "app.workers.celery_heartbeat:NetAutoConsumer",
        )
        self.assertEqual(
            payload["beat_scheduler"],
            "app.workers.celery_heartbeat:NetAutoPersistentScheduler",
        )
        self.assertEqual(
            payload["beat_max_loop_interval"],
            CELERY_LOOP_TOUCH_INTERVAL_SECONDS,
        )


class TestBeatHeartbeatInfo(unittest.TestCase):
    def test_alive_detail_contains_heartbeat_time_and_ttl(self) -> None:
        from app.services import task_runner

        fake_client = mock.Mock()
        fake_client.get.return_value = "1797910500.5"
        fake_client.ttl.return_value = 27
        fake_settings = SimpleNamespace(
            runtime_mode="celery", redis_url="redis://127.0.0.1:6379/0"
        )
        with mock.patch.object(
            task_runner, "get_settings", return_value=fake_settings
        ), mock.patch("redis.Redis.from_url", return_value=fake_client):
            info = task_runner.celery_beat_heartbeat_info()
        self.assertTrue(info["alive"])
        self.assertIn("TTL 剩余 27 秒", info["detail"])
        self.assertIn("netauto:celery:beat:heartbeat", info["detail"])
        self.assertRegex(
            info["detail"],
            r"最近心跳 \d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2}",
        )
        self.assertIn("任一环节异常", info["detail"])
        fake_client.close.assert_called_once()

    def test_missing_key_and_redis_error_detail(self) -> None:
        from app.services import task_runner

        fake_settings = SimpleNamespace(
            runtime_mode="celery", redis_url="redis://127.0.0.1:6379/0"
        )
        missing_client = mock.Mock()
        missing_client.get.return_value = None
        with mock.patch.object(
            task_runner, "get_settings", return_value=fake_settings
        ), mock.patch("redis.Redis.from_url", return_value=missing_client):
            info = task_runner.celery_beat_heartbeat_info()
        self.assertFalse(info["alive"])
        self.assertIn("不存在心跳键", info["detail"])
        self.assertIn("Beat / Broker / Worker / Redis 任一环节异常", info["detail"])

        with mock.patch.object(
            task_runner, "get_settings", return_value=fake_settings
        ), mock.patch(
            "redis.Redis.from_url", side_effect=ConnectionError("redis down")
        ):
            info = task_runner.celery_beat_heartbeat_info()
        self.assertFalse(info["alive"])
        self.assertIn("读取 Redis 心跳键失败", info["detail"])
        self.assertIn("ConnectionError", info["detail"])

    def test_eager_mode_detail_is_not_applicable(self) -> None:
        from app.services import task_runner

        fake_settings = SimpleNamespace(runtime_mode="eager", redis_url="redis://x/0")
        with mock.patch.object(
            task_runner, "get_settings", return_value=fake_settings
        ):
            info = task_runner.celery_beat_heartbeat_info()
        self.assertIsNone(info["alive"])
        self.assertIn("不适用", info["detail"])


if __name__ == "__main__":
    unittest.main()
