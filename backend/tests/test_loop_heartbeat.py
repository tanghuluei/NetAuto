"""Celery Worker / Beat 主循环心跳与 Beat 心跳详情单元测试。"""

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

from app.core.runtime_status import (  # noqa: E402
    CELERY_HEARTBEAT_INTERVAL_SECONDS,
    INSTANCE_TOKEN_ENV,
    read_service_status,
    remove_service_status,
)
from app.workers.celery_heartbeat import (  # noqa: E402
    BEAT_HEARTBEAT_SERVICE,
    WORKER_HEARTBEAT_SERVICE,
    LoopHeartbeat,
    NetAutoConsumer,
    NetAutoPersistentScheduler,
)


class TestLoopHeartbeatWriter(unittest.TestCase):
    def test_touch_throttles_by_interval_and_writes_heartbeat_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            now = [100.0]
            with mock.patch.dict(
                os.environ,
                {"LOG_DIR": tmp, INSTANCE_TOKEN_ENV: "token-writer"},
            ):
                heartbeat = LoopHeartbeat(
                    WORKER_HEARTBEAT_SERVICE,
                    interval=CELERY_HEARTBEAT_INTERVAL_SECONDS,
                    clock=lambda: now[0],
                )
                self.assertTrue(heartbeat.touch(force=True))
                first = read_service_status(WORKER_HEARTBEAT_SERVICE)
                assert first is not None
                self.assertEqual(first["pid"], os.getpid())
                self.assertEqual(first["instance_token"], "token-writer")
                self.assertEqual(first["heartbeat_interval_seconds"], 5.0)

                # 5 秒内重复调用不重写文件
                now[0] = 104.9
                self.assertFalse(heartbeat.touch())
                self.assertEqual(
                    read_service_status(WORKER_HEARTBEAT_SERVICE)["updated_at"],
                    first["updated_at"],
                )
                # 到达 5 秒间隔后再次刷新
                now[0] = 105.0
                self.assertTrue(heartbeat.touch())
                second = read_service_status(WORKER_HEARTBEAT_SERVICE)
                assert second is not None
                self.assertNotEqual(second["updated_at"], first["updated_at"])

    def test_worker_consumer_async_and_sync_loop_callbacks_write_heartbeat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(
                os.environ,
                {"LOG_DIR": tmp, INSTANCE_TOKEN_ENV: "token-consumer"},
            ):
                consumer = object.__new__(NetAutoConsumer)
                consumer._loop_heartbeat = LoopHeartbeat(WORKER_HEARTBEAT_SERVICE)
                consumer._heartbeat_timer_entry = None

                # 同步循环（Windows 线程池 / synloop）每轮调用 perform_pending_operations
                with mock.patch(
                    "celery.worker.consumer.Consumer.perform_pending_operations"
                ) as super_pending:
                    consumer.perform_pending_operations()
                    super_pending.assert_called_once_with()
                status = read_service_status(WORKER_HEARTBEAT_SERVICE)
                assert status is not None
                self.assertEqual(status["loop"], "sync")

                # 异步事件循环注册 5 秒重复回调；回调本身在主事件循环线程执行
                remove_service_status(WORKER_HEARTBEAT_SERVICE, pid=os.getpid())
                consumer._heartbeat_timer_entry = None
                hub = mock.Mock()
                timer_entry = mock.Mock()
                hub.call_repeatedly.return_value = timer_entry
                with mock.patch(
                    "celery.worker.consumer.Consumer.register_with_event_loop"
                ) as super_register:
                    consumer.register_with_event_loop(hub)
                    super_register.assert_called_once_with(hub)
                hub.call_repeatedly.assert_called_once_with(
                    5.0, consumer._refresh_loop_heartbeat
                )
                self.assertIs(consumer._heartbeat_timer_entry, timer_entry)
                status = read_service_status(WORKER_HEARTBEAT_SERVICE)
                assert status is not None
                self.assertEqual(status["loop"], "async")

    def test_beat_scheduler_tick_refreshes_heartbeat_and_caps_interval(self) -> None:
        from celery import Celery

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(
                os.environ,
                {"LOG_DIR": tmp, INSTANCE_TOKEN_ENV: "token-scheduler"},
            ):
                app = Celery("netauto-heartbeat-test")
                app.conf.timezone = "UTC"
                app.conf.enable_utc = True
                scheduler = NetAutoPersistentScheduler(
                    app,
                    schedule={},
                    schedule_filename=str(Path(tmp) / "celerybeat-schedule"),
                    lazy=False,
                )
                try:
                    # 初始化即写一次启动心跳
                    self.assertIsNotNone(
                        read_service_status(BEAT_HEARTBEAT_SERVICE)
                    )
                    # 突破节流后 tick 刷新心跳，且空计划返回间隔被限制为 5 秒以内
                    remove_service_status(
                        BEAT_HEARTBEAT_SERVICE, pid=os.getpid()
                    )
                    scheduler._loop_heartbeat = LoopHeartbeat(
                        BEAT_HEARTBEAT_SERVICE, clock=lambda: 1000.0
                    )
                    interval = scheduler.tick()
                    self.assertEqual(interval, CELERY_HEARTBEAT_INTERVAL_SECONDS)
                    self.assertIsNotNone(
                        read_service_status(BEAT_HEARTBEAT_SERVICE)
                    )
                finally:
                    scheduler.close()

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
            CELERY_HEARTBEAT_INTERVAL_SECONDS,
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
