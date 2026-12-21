"""后台任务心跳：执行期间定期刷新记录 heartbeat_at，避免长耗时任务被误判为中断。"""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterable
from contextlib import contextmanager

from app.core.db import SessionLocal
from app.models.base import utcnow

logger = logging.getLogger(__name__)

# 心跳刷新间隔（秒）；僵尸回收阈值 12 小时，60 秒刷新一次即可准确区分存活与中断
TASK_HEARTBEAT_INTERVAL_SECONDS = 60
# 排队超时阈值（小时）：任务派发丢失或 Worker 长期不可用
STALE_PENDING_TASK_HOURS = 6
# 执行超时阈值（小时）：按最近心跳（无心跳时按开始 / 创建时间）判断 Worker 异常中断
STALE_RUNNING_TASK_HOURS = 12


class TaskHeartbeat:
    """在独立线程中使用独立短会话定期刷新单条任务记录的 heartbeat_at。"""

    def __init__(
        self,
        model,
        record_id: int,
        *,
        statuses: Iterable[str] = ("running",),
        interval: float = TASK_HEARTBEAT_INTERVAL_SECONDS,
    ) -> None:
        self.model = model
        self.record_id = record_id
        self.statuses = tuple(statuses)
        self.interval = max(1.0, float(interval))
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _touch(self) -> None:
        """写入一次心跳；条件限定任务仍处于执行状态，避免覆盖已回写的终态。"""
        db = SessionLocal()
        try:
            query = db.query(self.model).filter(self.model.id == self.record_id)
            if self.statuses:
                query = query.filter(self.model.status.in_(self.statuses))
            query.update({"heartbeat_at": utcnow()}, synchronize_session=False)
            db.commit()
        except Exception:
            db.rollback()
            logger.warning(
                "刷新后台任务心跳失败: %s#%s",
                getattr(self.model, "__tablename__", self.model),
                self.record_id,
                exc_info=True,
            )
        finally:
            db.close()

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            self._touch()

    def start(self) -> None:
        # 开始执行时立即写入一次心跳，后续按间隔刷新
        self._touch()
        thread = threading.Thread(
            target=self._run,
            name=(
                f"task-heartbeat-"
                f"{getattr(self.model, '__tablename__', 'task')}-{self.record_id}"
            ),
            daemon=True,
        )
        self._thread = thread
        thread.start()

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=5)
        self._thread = None


@contextmanager
def task_heartbeat(
    model,
    record_id: int,
    *,
    statuses: Iterable[str] = ("running",),
    interval: float | None = None,
):
    """任务执行期间保持心跳的上下文管理器；退出时停止心跳线程。"""
    heartbeat = TaskHeartbeat(
        model,
        record_id,
        statuses=statuses,
        interval=interval or TASK_HEARTBEAT_INTERVAL_SECONDS,
    )
    heartbeat.start()
    try:
        yield heartbeat
    finally:
        heartbeat.stop()
