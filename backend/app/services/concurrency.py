"""进程内统一并发控制：单任务并发上限 32，进程内全局并发总上限 64。

所有涉及设备/网络访问的并发业务（采集、批量下发、文件传输、自动发现、
配置检查、定时备份 / 保存 / 巡检等）共享同一个进程内全局信号量：
- 单个任务按自身配置的并发数（1~32）创建线程池；
- 每个实际执行的工作单元在进入耗时操作前获取全局槽位，
  因此同一进程内所有业务同时在执行的并发工作单元总数不超过 64。
- Celery prefork 模式下每个子进程各自持有一份全局信号量（各自 64）。
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import ParamSpec, TypeVar

# 单个任务允许配置的最大并发数
MAX_TASK_CONCURRENCY = 32
# 单个进程内所有业务共享的全局并发上限
GLOBAL_MAX_CONCURRENCY = 64
# 并发数未配置时的统一默认值
DEFAULT_TASK_CONCURRENCY = 20

# 进程内全局并发槽位：由所有并发业务共享，限制同时在执行的工作单元总数
_global_slots = threading.BoundedSemaphore(GLOBAL_MAX_CONCURRENCY)


def clamp_task_concurrency(
    value: object, default: int = DEFAULT_TASK_CONCURRENCY
) -> int:
    """规范化任务并发数：非法值回退默认值，低于 1 自动取 1，高于 32 自动取 32。"""
    try:
        number = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        number = default
    return max(1, min(number, MAX_TASK_CONCURRENCY))


# 线程池提交的工作单元签名：保留被包装函数的参数与返回值类型
_P = ParamSpec("_P")
_R = TypeVar("_R")


@contextmanager
def global_concurrency_slot() -> Iterator[None]:
    """获取进程内全局并发槽位；退出上下文时释放，异常也会释放。"""
    with _global_slots:
        yield


def run_in_global_slot(func: Callable[_P, _R], *args: _P.args, **kwargs: _P.kwargs) -> _R:
    """在进程内全局并发槽位内执行 func，供各业务线程池统一提交工作单元。

    替代各业务分别定义“进入全局槽位再调用目标函数”的重复包装器。
    """
    with global_concurrency_slot():
        return func(*args, **kwargs)
