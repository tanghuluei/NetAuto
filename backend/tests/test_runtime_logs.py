"""运行日志只读聚合（backend.log 关键信息转换展示、不写数据库）单元测试。"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.api.runtime_logs import router as runtime_logs_router  # noqa: E402
from app.core.config import get_settings  # noqa: E402
from app.core.deps import require_admin  # noqa: E402
from app.services import runtime_log_service  # noqa: E402
from app.services.runtime_log_service import (  # noqa: E402
    RUNTIME_LOG_SERVICE_LABELS,
    clear_runtime_log_cache,
    read_runtime_logs,
)


class TestRuntimeLogs(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._env_patch = mock.patch.dict(
            os.environ,
            {"LOG_DIR": self._tmp.name, "NETAUTO_LOG_STDOUT_CAPTURED": ""},
        )
        self._env_patch.start()
        get_settings.cache_clear()
        clear_runtime_log_cache()
        self._write_sample_logs()

    def tearDown(self) -> None:
        clear_runtime_log_cache()
        self._env_patch.stop()
        get_settings.cache_clear()
        self._tmp.cleanup()

    def _write_log(self, service: str, lines: list[str]) -> Path:
        path = Path(self._tmp.name) / "backend.log" / service / f"{service}.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path

    def _write_sample_logs(self) -> None:
        self._write_log(
            "api",
            [
                "2026-12-29 16:00:06,600 CRITICAL app.main - 致命错误示例",
                "2026-12-29 16:00:06,500 ERROR uvicorn.error - Exception in ASGI application",
                "Traceback (most recent call last):",
                '  File "app/main.py", line 10, in <module>',
                "RuntimeError: boom",
                '2026-12-29 16:00:05,000 INFO uvicorn.access - 127.0.0.1:1234 - "GET /health HTTP/1.1" 200',
                "2026-12-29 16:00:04,000 INFO app.health_access - [最近 1 小时] 探测 10 次，正常 10 次，异常 0 次",
                "2026-12-29 16:00:03,000 INFO app.drivers.ssh_compat - 已启用旧设备 SSH 算法兼容: ssh-rsa",
                "2026-12-29 16:00:02,000 INFO uvicorn.error - Application startup complete.",
                "2026-12-29 16:00:01,000 WARNING app.main - Celery 运行模式已启用但服务不可用",
                "2026-12-29 15:59:59,000 INFO app.health_access - [最近 1 小时] 探测 10 次，正常 9 次，异常 1 次",
                "INFO:     Uvicorn running on http://0.0.0.0:8000 (Press CTRL+C to quit)",
            ],
        )
        # 轮转备份不应被当前活跃日志聚合读取
        backup = (
            Path(self._tmp.name)
            / "backend.log"
            / "api"
            / "api_2026-12-28_00-00-00.log"
        )
        backup.write_text(
            "2026-12-28 23:59:59,000 ERROR app.main - 历史备份错误不应出现\n",
            encoding="utf-8",
        )
        self._write_log(
            "watchdog",
            [
                "2026-12-29 16:00:20,000 WARNING netauto.watchdog.local - API 进程已退出（退出码=75）；开始第 1/2 次自动拉起（窗口 3600 秒）",
                "2026-12-29 16:00:19,000 INFO netauto.watchdog.local - 已启动API（PID=100，日志=api.log）",
                "2026-12-29 16:00:18,000 INFO netauto.watchdog.local - 检测到 API 代码文件变更，等待 1.0 秒防抖后自动重启 API（不计入自动拉起配额）",
                "2026-12-29 16:00:17,000 INFO netauto.watchdog.local - API 代码变更防抖结束，开始重启 API（不计入自动拉起配额）",
                "2026-12-29 16:00:16,000 INFO netauto.watchdog.local - 启动参数：url=http://127.0.0.1:8000/health",
            ],
        )
        self._write_log(
            "celery-worker",
            [
                "2026-12-29 16:00:10,000 ERROR celery - consumer: Cannot connect to redis://:**@localhost:6379/0: Error 10061",
                "[2026-12-29 16:00:09,000: WARNING/MainProcess] 2026-12-29 16:00:09,000 INFO app.celery_heartbeat - [最近 1 小时] 探测 360 次，正常 360 次，异常 0 次",
                "[2026-12-29 16:00:08,000: WARNING/MainProcess] 2026-12-29 16:00:08,000 INFO app.celery_heartbeat - [最近 1 小时] 探测 360 次，正常 358 次，异常 2 次",
                "[2026-12-29 16:00:07,000: INFO/MainProcess] Task scheduled_tasks.check[abc] received",
                "[2026-12-29 16:00:06,000: INFO/MainProcess] Task scheduled_tasks.check[abc] succeeded in 0.1s: None",
                "[2026-12-29 16:00:05,000: INFO/MainProcess] celery@node1 ready.",
                "[2026-12-29 16:00:04,000: INFO/MainProcess] Connected to redis://:**@localhost:6379/0",
                "[2026-12-29 16:00:03,000: INFO/MainProcess] - ** ---------- .> app:         netauto:0x1",
            ],
        )
        self._write_log(
            "celery-beat",
            [
                "[2026-12-29 16:00:15,000: INFO/MainProcess] Scheduler: Sending due task check-scheduled-tasks-every-minute (scheduled_tasks.check)",
                "[2026-12-29 16:00:14,000: INFO/MainProcess] beat: Starting...",
            ],
        )
        self._write_log(
            "file-server",
            [
                "2026-12-29 16:00:25,000 INFO __main__ - FTP 服务已启动: port=21 user=ftp root=/tmp/ftp",
                "2026-12-29 16:00:24,000 INFO __main__ - TFTP 下载完成: file=a.bin client=10.0.0.1 bytes=10",
                "2026-12-29 16:00:23,000 INFO __main__ - 收到信号 2，准备停止文件服务器",
            ],
        )
        self._write_log(
            "radius-server",
            [
                "2026-12-29 16:00:30,000 INFO __main__ - RADIUS 服务已启动：认证 UDP 0.0.0.0:1812，计费 UDP 0.0.0.0:1813",
            ],
        )

    def test_parses_key_events_and_filters_noise(self) -> None:
        result = read_runtime_logs(page=1, page_size=100)
        items = result["items"]
        messages = [item["message"] for item in items]
        joined = "\n".join(messages)

        # 只有关键信息被保留，轮转备份不参与聚合
        self.assertEqual(result["total"], 18)
        self.assertNotIn("历史备份错误不应出现", joined)
        # 访问日志、正常健康检查汇总、普通 INFO 启动兼容提示均不展示
        self.assertNotIn("GET /health HTTP/1.1", joined)
        self.assertNotIn("正常 360 次，异常 0 次", joined)
        self.assertNotIn("已启用旧设备 SSH 算法兼容", joined)
        self.assertNotIn("TFTP 下载完成", joined)
        self.assertNotIn("启动参数：url=", joined)
        self.assertNotIn("Task scheduled_tasks.check[abc] received", joined)
        self.assertNotIn("Task scheduled_tasks.check[abc] succeeded", joined)
        self.assertNotIn("Scheduler: Sending due task", joined)
        self.assertNotIn(".> app:", joined)

        # 异常堆栈合并到同一条错误记录中
        error_item = next(item for item in items if "Exception in ASGI application" in item["message"])
        self.assertEqual(error_item["level"], "ERROR")
        self.assertEqual(error_item["level_label"], "错误")
        self.assertEqual(error_item["service_label"], "API 服务")
        self.assertIn("Traceback (most recent call last):", error_item["message"])
        self.assertIn("RuntimeError: boom", error_item["message"])
        # 正常 / 异常健康检查汇总区分：异常计数大于 0 才保留
        self.assertTrue(any("正常 9 次，异常 1 次" in msg for msg in messages))
        self.assertTrue(any("正常 358 次，异常 2 次" in msg for msg in messages))
        # Uvicorn 无时间戳控制台关键行与看门狗 API 代码变更重启关键行均被识别
        self.assertTrue(any("Uvicorn running on" in msg for msg in messages))
        self.assertTrue(any("检测到 API 代码文件变更" in msg for msg in messages))
        self.assertTrue(any("API 代码变更防抖结束" in msg for msg in messages))
        self.assertTrue(any("Celery 运行模式已启用" in msg for msg in messages))
        self.assertTrue(any("celery@node1 ready." in msg for msg in messages))
        self.assertTrue(any("FTP 服务已启动" in msg for msg in messages))
        self.assertTrue(any("RADIUS 服务已启动" in msg for msg in messages))

        # 时间倒序排列
        timestamps = [item["timestamp"] for item in items]
        self.assertEqual(timestamps, sorted(timestamps, reverse=True))
        # 接口返回时间统一为带时区偏移的 ISO 8601
        for stamp in timestamps:
            self.assertRegex(
                stamp,
                r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}[+-]\d{2}:\d{2}$",
            )

    def test_service_level_keyword_filters_and_pagination(self) -> None:
        watchdog = read_runtime_logs(page=1, page_size=100, service="watchdog")
        self.assertEqual(watchdog["total"], 4)
        self.assertTrue(all(item["service"] == "watchdog" for item in watchdog["items"]))

        warnings = read_runtime_logs(page=1, page_size=100, level="warning")
        self.assertGreater(warnings["total"], 0)
        self.assertTrue(all(item["level"] == "WARNING" for item in warnings["items"]))

        errors = read_runtime_logs(page=1, page_size=100, level="error")
        self.assertEqual(errors["total"], 3)
        self.assertEqual(
            {item["level"] for item in errors["items"]},
            {"ERROR", "CRITICAL"},
        )

        # 多关键词按空格分隔且全部命中：中文关键信息 + 服务英文标识
        keyword_result = read_runtime_logs(page=1, page_size=100, keyword="watchdog 自动拉起")
        self.assertEqual(keyword_result["total"], 3)
        self.assertTrue(all("自动拉起" in item["message"] for item in keyword_result["items"]))
        # 同时支持按中文服务名 / 级别标签检索
        label_result = read_runtime_logs(page=1, page_size=100, keyword="文件服务器 信息")
        self.assertEqual(label_result["total"], 2)

        page1 = read_runtime_logs(page=1, page_size=3)
        page2 = read_runtime_logs(page=2, page_size=3)
        self.assertEqual(page1["total"], 18)
        self.assertEqual([item["id"] for item in page1["items"]], [1, 2, 3])
        self.assertEqual([item["id"] for item in page2["items"]], [4, 5, 6])
        self.assertNotEqual(
            [item["timestamp"] + item["message"] for item in page1["items"]],
            [item["timestamp"] + item["message"] for item in page2["items"]],
        )

        with self.assertRaises(ValueError):
            read_runtime_logs(service="unknown-service")
        with self.assertRaises(ValueError):
            read_runtime_logs(level="unknown-level")

    def test_cache_refreshes_and_logs_are_read_only(self) -> None:
        root = Path(self._tmp.name)
        before_files = sorted(
            str(path.relative_to(root)) for path in root.rglob("*")
        )
        first = read_runtime_logs(page=1, page_size=100)
        self.assertEqual(first["total"], 18)
        after_files = sorted(
            str(path.relative_to(root)) for path in root.rglob("*")
        )
        # 读取不创建新文件、不改写日志文件
        self.assertEqual(before_files, after_files)

        # 文件变化（mtime/size 改变）后缓存失效并展示新增关键日志
        api_path = root / "backend.log" / "api" / "api.log"
        old_text = api_path.read_text(encoding="utf-8")
        api_path.write_text(
            "2026-12-29 16:01:00,000 ERROR app.main - 新增错误日志\n" + old_text,
            encoding="utf-8",
        )
        second = read_runtime_logs(page=1, page_size=100)
        self.assertEqual(second["total"], 19)
        self.assertIn("新增错误日志", second["items"][0]["message"])

    def test_api_endpoint_and_validation(self) -> None:
        app = FastAPI()
        app.include_router(runtime_logs_router, prefix="/api/system")
        app.dependency_overrides[require_admin] = lambda: SimpleNamespace(
            id=1, username="admin", role="admin", is_active=True
        )
        client = TestClient(app)

        response = client.get(
            "/api/system/runtime-logs",
            params={"page": 1, "page_size": 10, "service": "api", "level": "error", "q": "boom"},
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["total"], 1)
        item = body["items"][0]
        self.assertEqual(
            set(item.keys()),
            {"id", "timestamp", "level", "level_label", "service", "service_label", "logger", "message"},
        )
        self.assertIn("RuntimeError: boom", item["message"])

        bad_service = client.get("/api/system/runtime-logs", params={"service": "nope"})
        self.assertEqual(bad_service.status_code, 400)
        bad_level = client.get("/api/system/runtime-logs", params={"level": "nope"})
        self.assertEqual(bad_level.status_code, 400)

        # 6 个服务的显示名保持与后端服务标识一致
        self.assertEqual(
            list(RUNTIME_LOG_SERVICE_LABELS.keys()),
            ["api", "file-server", "radius-server", "celery-worker", "celery-beat", "watchdog"],
        )
        self.assertIs(runtime_log_service.RUNTIME_LOG_SERVICE_LABELS, RUNTIME_LOG_SERVICE_LABELS)


if __name__ == "__main__":
    unittest.main()
