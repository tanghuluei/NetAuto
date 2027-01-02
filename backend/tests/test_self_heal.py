"""应用内自愈监控（SelfHealMonitor）单元测试。"""

from __future__ import annotations

import sys
import threading
import unittest
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.self_heal import (  # noqa: E402
    DEFAULT_CHECK_INTERVAL_SECONDS,
    DEFAULT_TIMEOUT_SECONDS,
    SELF_HEAL_EXIT_CODE,
    SelfHealConfig,
    SelfHealMonitor,
)


class TestSelfHealConfig(unittest.TestCase):
    def test_defaults_and_env_override(self) -> None:
        default = SelfHealConfig()
        self.assertTrue(default.enabled)
        self.assertEqual(default.timeout_seconds, DEFAULT_TIMEOUT_SECONDS)
        self.assertEqual(default.check_interval_seconds, DEFAULT_CHECK_INTERVAL_SECONDS)
        cfg = SelfHealConfig.from_env(
            {
                "SELF_HEAL_ENABLED": "false",
                "SELF_HEAL_TIMEOUT_SECONDS": "12",
                "SELF_HEAL_CHECK_INTERVAL_SECONDS": "3",
                "SELF_HEAL_RESUME_DETECT_GAP_SECONDS": "7",
            }
        )
        self.assertFalse(cfg.enabled)
        self.assertEqual(cfg.timeout_seconds, 12.0)
        self.assertEqual(cfg.check_interval_seconds, 3.0)
        self.assertEqual(cfg.resume_detect_gap_seconds, 7.0)

    def test_invalid_values_fall_back_to_defaults_and_interval_clamped(self) -> None:
        cfg = SelfHealConfig.from_env(
            {
                "SELF_HEAL_ENABLED": "maybe",
                "SELF_HEAL_TIMEOUT_SECONDS": "abc",
                "SELF_HEAL_CHECK_INTERVAL_SECONDS": "0",
            }
        )
        self.assertTrue(cfg.enabled)
        self.assertEqual(cfg.timeout_seconds, DEFAULT_TIMEOUT_SECONDS)
        self.assertEqual(cfg.check_interval_seconds, DEFAULT_CHECK_INTERVAL_SECONDS)
        # 检查间隔超过超时阈值一半时自动收缩到阈值一半
        clamped = SelfHealConfig.from_env(
            {"SELF_HEAL_TIMEOUT_SECONDS": "10", "SELF_HEAL_CHECK_INTERVAL_SECONDS": "30"}
        )
        self.assertEqual(clamped.check_interval_seconds, 5.0)
        # 极小阈值下检查间隔下限为 0.01 秒，兼容测试中的短超时
        tiny = SelfHealConfig.from_env(
            {"SELF_HEAL_TIMEOUT_SECONDS": "0.01", "SELF_HEAL_CHECK_INTERVAL_SECONDS": "5"}
        )
        self.assertEqual(tiny.check_interval_seconds, 0.01)


class TestSelfHealMonitor(unittest.TestCase):
    def _monitor(self, **kwargs):
        config = kwargs.pop(
            "config",
            SelfHealConfig(
                enabled=True,
                timeout_seconds=10.0,
                check_interval_seconds=5.0,
                resume_detect_gap_seconds=10.0,
            ),
        )
        exits: list[int] = []
        now = kwargs.pop("now", [100.0])
        wall = kwargs.pop("wall", [1000.0])
        monitor = SelfHealMonitor(
            "test-service",
            config,
            clock=lambda: now[0],
            wall_clock=lambda: wall[0],
            exit_func=exits.append,
            **kwargs,
        )
        return monitor, exits, now, wall

    def test_touch_starts_monitor_once_and_tracks_component_age(self) -> None:
        monitor, exits, now, _wall = self._monitor()
        self.assertFalse(monitor.started)
        monitor.touch("main-loop")
        self.assertTrue(monitor.started)
        thread = monitor._thread
        self.assertIsNotNone(thread)
        now[0] = 103.5
        self.assertAlmostEqual(monitor.component_age("main-loop") or 0.0, 3.5, places=3)
        monitor.touch("main-loop")
        age = monitor.component_age("main-loop")
        self.assertIsNotNone(age)
        self.assertAlmostEqual(float(age), 0.0, places=3)
        monitor.unregister("main-loop")
        self.assertIsNone(monitor.component_age("main-loop"))
        monitor.stop()
        assert thread is not None
        self.assertFalse(thread.is_alive())
        self.assertEqual(exits, [])

    def test_disabled_monitor_does_not_start_thread(self) -> None:
        monitor, _exits, _now, _wall = self._monitor(
            config=SelfHealConfig(
                enabled=False, timeout_seconds=1.0, check_interval_seconds=0.01
            )
        )
        monitor.touch("main")
        self.assertFalse(monitor.started)
        self.assertIsNone(monitor._thread)

    def test_stale_component_triggers_exit_code_75_once(self) -> None:
        monitor, exits, now, _wall = self._monitor()
        monitor.touch("main-loop")
        now[0] = 103.0
        monitor.touch("worker-loop")
        # 未超过阈值时不退出
        now[0] = 105.0
        self.assertEqual(monitor._handle_iteration(105.0, 1001.0), [])
        self.assertEqual(exits, [])
        # main-loop 超过 10 秒未推进，worker-loop 仅 7 秒，只报告超时组件并退出一次
        now[0] = 110.0
        self.assertEqual(
            monitor._handle_iteration(110.0, 1002.0), [("main-loop", 10.0)]
        )
        self.assertEqual(exits, [SELF_HEAL_EXIT_CODE])
        self.assertEqual(monitor._handle_iteration(120.0, 1003.0), [])
        self.assertEqual(exits, [SELF_HEAL_EXIT_CODE])
        self.assertEqual(SELF_HEAL_EXIT_CODE, 75)

    def test_concurrent_touch_prevents_false_exit_recheck(self) -> None:
        monitor, exits, now, _wall = self._monitor()
        monitor.touch("main-loop")
        # 模拟判定超时之后、真正退出之前主循环完成了一轮有效工作
        with monitor._lock:
            monitor._last_work["main-loop"] = 109.5
        now[0] = 110.0
        self.assertEqual(monitor._trigger_exit([("main-loop", 10.0)], 110.0), [])
        self.assertEqual(exits, [])
        now[0] = 120.0
        confirmed = monitor._trigger_exit([("main-loop", 10.5)], 120.0)
        self.assertEqual([name for name, _age in confirmed], ["main-loop"])
        self.assertEqual(exits, [SELF_HEAL_EXIT_CODE])

    def test_stale_exit_logs_critical_detail(self) -> None:
        monitor, _exits, now, _wall = self._monitor()
        monitor.touch("event-loop")
        now[0] = 110.5
        with self.assertLogs("app.core.self_heal", level="CRITICAL") as captured:
            confirmed = monitor._trigger_exit([("event-loop", 10.5)], 110.5)
        self.assertEqual([name for name, _age in confirmed], ["event-loop"])
        self.assertIn("event-loop 已 10.5 秒未推进", captured.output[0])
        self.assertIn("退出码 75", captured.output[0])

    def test_resume_gap_resets_all_timestamps_and_skips_exit(self) -> None:
        monitor, exits, now, _wall = self._monitor()
        monitor.touch("main-loop")
        # 墙钟从 1000 跳到 1030，超过检查间隔 + 休眠检测余量，视为系统休眠恢复
        now[0] = 130.0
        self.assertEqual(monitor._handle_iteration(130.0, 1030.0), [])
        self.assertEqual(exits, [])
        age = monitor.component_age("main-loop")
        self.assertEqual(age, 0.0)
        # 休眠恢复后正常推进，超过阈值仍会触发退出
        now[0] = 141.0
        stale = monitor._handle_iteration(141.0, 1031.0)
        self.assertEqual([name for name, _age in stale], ["main-loop"])
        self.assertEqual(exits, [SELF_HEAL_EXIT_CODE])

    def test_stop_before_timeout_prevents_exit(self) -> None:
        monitor, exits, now, _wall = self._monitor()
        monitor.touch("main-loop")
        monitor.stop()
        now[0] = 200.0
        self.assertEqual(monitor._handle_iteration(200.0, 1001.0), [])
        self.assertEqual(exits, [])

    def test_background_thread_triggers_exit_after_timeout(self) -> None:
        exits: list[int] = []
        triggered = threading.Event()

        def exit_func(code: int) -> None:
            exits.append(code)
            triggered.set()

        config = SelfHealConfig(
            enabled=True,
            timeout_seconds=0.05,
            check_interval_seconds=0.02,
            resume_detect_gap_seconds=1.0,
        )
        monitor = SelfHealMonitor("bg-service", config, exit_func=exit_func)
        try:
            monitor.touch("main-loop")
            self.assertTrue(triggered.wait(timeout=2.0), "自愈监控线程未在超时后触发退出")
            self.assertEqual(exits, [SELF_HEAL_EXIT_CODE])
        finally:
            monitor.stop()


if __name__ == "__main__":
    unittest.main()
