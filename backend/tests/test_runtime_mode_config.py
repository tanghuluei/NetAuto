"""运行模式配置与环境变量兼容单元测试（仅使用标准库 unittest）。"""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

# 允许从 backend 目录或项目根目录直接发现测试
BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.config import Settings  # noqa: E402


class TestRuntimeModeConfig(unittest.TestCase):
    def test_runtime_mode_preferred_over_legacy_task_mode(self) -> None:
        # 同时配置新旧变量时以 RUNTIME_MODE 为准
        with mock.patch.dict(
            os.environ, {"RUNTIME_MODE": "celery", "TASK_MODE": "eager"}, clear=True
        ):
            self.assertEqual(Settings(_env_file=None).runtime_mode, "celery")

    def test_legacy_task_mode_env_still_supported(self) -> None:
        # 兼容旧部署仅保留 TASK_MODE 的情况
        with mock.patch.dict(os.environ, {"TASK_MODE": "celery"}, clear=True):
            self.assertEqual(Settings(_env_file=None).runtime_mode, "celery")

    def test_runtime_mode_normalized_and_default_eager(self) -> None:
        with mock.patch.dict(os.environ, {"RUNTIME_MODE": " Celery "}, clear=True):
            self.assertEqual(Settings(_env_file=None).runtime_mode, "celery")
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(Settings(_env_file=None).runtime_mode, "eager")


if __name__ == "__main__":
    unittest.main()
