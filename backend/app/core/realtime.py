"""平台实时推送（SSE）核心总线。

设计目标：在不改动原有业务接口返回结构的前提下，把“数据发生变化”以轻量失效事件推送给浏览器，
由前端页面按主题重新拉取当前页面数据（页面接口仍是唯一数据源，避免推送与查询结果不一致）。

链路：
- 进程内订阅：API 进程中的后台线程 / 本地回退任务 / 请求处理发布事件，直接投递到同进程 SSE 连接；
- 跨进程广播：Celery Worker、独立文件服务器 / RADIUS 进程通过 Redis Pub/Sub 发布事件，
  API 进程内的桥接线程订阅后转发给本进程 SSE 连接；
- 数据库提交钩子：监听 SQLAlchemy 会话提交，按变更表映射主题并发布失效事件，
  覆盖所有后台任务逐设备进度更新、定时任务、通知发送、系统设置等写库路径，无需逐接口埋点。

可靠性约定：
- 发布路径只做内存入队与本地非阻塞投递，任何异常都不影响业务事务提交；
- 慢消费者队列满时丢弃最旧事件，避免单个浏览器标签页阻塞服务端；
- 无 Redis 或 Redis 短暂不可用时自动退避重连，本进程内任务事件仍可正常推送。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import queue
import socket
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import event
from sqlalchemy.orm import Session

from app.core.config import get_settings

logger = logging.getLogger(__name__)

# 跨进程事件通道（Redis Pub/Sub）与本地队列容量
REDIS_CHANNEL = "netauto:realtime:events"
_LOCAL_QUEUE_MAXSIZE = 256
_REDIS_QUEUE_MAXSIZE = 2048
# 发布失败日志限频（秒），避免 Redis 长时间不可用时刷屏
_REDIS_WARN_INTERVAL_SECONDS = 60.0

# 每个进程唯一标识：用于区分本进程本地投递与 Redis 回环消息，避免重复处理同一条事件
_INSTANCE_ID = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:12]}"

_lock = threading.Lock()
_sequence = 0

# 当前进程内的 SSE 订阅者：token -> _Subscriber
_subscribers: dict[int, "_Subscriber"] = {}
_subscriber_seq = 0


@dataclass
class _Subscriber:
    """单个 SSE 连接的订阅记录。

    loop 为 SSE 端点所在事件循环，queue 为该连接的异步事件队列；
    topics 为 None 表示不限制主题，否则只接收列出的主题。
    """

    loop: asyncio.AbstractEventLoop
    queue: "asyncio.Queue[dict[str, Any]]"
    topics: frozenset[str] | None = None


def _next_event_id() -> str:
    """生成本进程单调递增的事件号，用于 SSE id 字段。"""
    global _sequence
    with _lock:
        _sequence += 1
        return f"{_INSTANCE_ID}:{_sequence}"


def make_event(topic: str, data: Any = None) -> dict[str, Any]:
    """构造标准事件信封；不直接投递，供 SSE 心跳 / 发布函数复用。"""
    return {
        "id": _next_event_id(),
        "topic": topic,
        "at": datetime.now(timezone.utc).isoformat(),
        "origin": _INSTANCE_ID,
        "data": data,
    }


def _offer_event(
    target: "asyncio.Queue[dict[str, Any]]", envelope: dict[str, Any]
) -> None:
    """在事件循环线程内向连接队列投递事件；队列满时丢弃最旧事件，保证最新状态可到达。"""
    try:
        target.put_nowait(envelope)
    except asyncio.QueueFull:
        try:
            target.get_nowait()
        except asyncio.QueueEmpty:
            pass
        try:
            target.put_nowait(envelope)
        except asyncio.QueueFull:
            pass


def register_subscriber(
    loop: asyncio.AbstractEventLoop,
    topics: frozenset[str] | None = None,
) -> tuple[int, "asyncio.Queue[dict[str, Any]]"]:
    """注册 SSE 连接，返回 (订阅 token, 异步事件队列)。"""
    global _subscriber_seq
    # 队列必须有界：慢消费者（如休眠标签页）迟到的事件由 _offer_event 丢弃最旧消息，
    # 避免无界积压耗尽 API 进程内存。容量与跨进程 Redis 发布队列保持同一数量级。
    target: "asyncio.Queue[dict[str, Any]]" = asyncio.Queue(maxsize=_LOCAL_QUEUE_MAXSIZE)
    with _lock:
        _subscriber_seq += 1
        token = _subscriber_seq
        _subscribers[token] = _Subscriber(loop=loop, queue=target, topics=topics)
    return token, target


def unregister_subscriber(token: int) -> None:
    """移除 SSE 连接订阅；连接断开时必须在 finally 中调用，避免队列泄漏。"""
    with _lock:
        _subscribers.pop(token, None)


def local_subscriber_count(topic: str | None = None) -> int:
    """返回本进程当前订阅者数量，可按主题过滤；供调试 / 测试使用。"""
    with _lock:
        if topic is None:
            return len(_subscribers)
        return sum(
            1
            for sub in _subscribers.values()
            if sub.topics is None or topic in sub.topics
        )


def _dispatch_local(envelope: dict[str, Any]) -> None:
    """把事件投递到本进程所有匹配主题的 SSE 连接。"""
    topic = envelope.get("topic")
    with _lock:
        targets = list(_subscribers.values())
    for sub in targets:
        if sub.topics is not None and topic not in sub.topics:
            continue
        try:
            sub.loop.call_soon_threadsafe(_offer_event, sub.queue, envelope)
        except RuntimeError:
            # 事件循环已关闭（连接正在销毁），忽略即可
            continue


def _log_rate_limited(message: str, exc: BaseException | None = None) -> None:
    """限频输出 Redis 异常日志，避免重连循环刷屏。"""
    global _last_redis_warn_at
    now = time.monotonic()
    if now - _last_redis_warn_at < _REDIS_WARN_INTERVAL_SECONDS:
        return
    _last_redis_warn_at = now
    if exc is None:
        logger.warning(message)
    else:
        logger.warning("%s：%s", message, exc)


_last_redis_warn_at = 0.0
_redis_queue: "queue.Queue[dict[str, Any]] | None" = None
_redis_queue_lock = threading.Lock()
_redis_publisher_started = False


def _redis_publisher_loop() -> None:
    """后台发布线程：从有界队列取事件发布到 Redis；不可用时重建连接并退避重试。"""
    client = None
    while True:
        envelope = _redis_queue.get() if _redis_queue is not None else None
        if envelope is None:
            continue
        try:
            if client is None:
                import redis

                settings = get_settings()
                # 设置短连接/读写超时，Redis 不可用时不能拖住事件发布队列
                client = redis.Redis.from_url(
                    settings.redis_url,
                    socket_connect_timeout=2,
                    socket_timeout=2,
                    health_check_interval=30,
                )
            client.publish(
                REDIS_CHANNEL,
                json.dumps(envelope, ensure_ascii=False, separators=(",", ":")),
            )
        except Exception as exc:  # noqa: BLE001 - 发布失败只降级，不影响业务
            _log_rate_limited("实时事件发布到 Redis 失败，将自动重试", exc)
            if client is not None:
                try:
                    client.close()
                except Exception:
                    pass
                client = None
            # 避免 Redis 故障时空转占满 CPU
            time.sleep(1.0)


def _ensure_redis_publisher() -> None:
    """惰性启动进程级 Redis 发布线程。"""
    global _redis_queue, _redis_publisher_started
    settings = get_settings()
    if not settings.realtime_redis_enabled:
        return
    with _redis_queue_lock:
        if _redis_queue is None:
            _redis_queue = queue.Queue(maxsize=_REDIS_QUEUE_MAXSIZE)
        if _redis_publisher_started:
            return
        _redis_publisher_started = True
        thread = threading.Thread(
            target=_redis_publisher_loop,
            name="netauto-realtime-publisher",
            daemon=True,
        )
        thread.start()


def _enqueue_redis(envelope: dict[str, Any]) -> None:
    """将事件放入 Redis 发布队列；队列满时丢弃最旧事件以保护内存。"""
    _ensure_redis_publisher()
    target = _redis_queue
    if target is None:
        return
    try:
        target.put_nowait(envelope)
    except queue.Full:
        try:
            target.get_nowait()
        except queue.Empty:
            pass
        try:
            target.put_nowait(envelope)
        except queue.Full:
            pass


def publish_realtime(topic: str, data: Any = None) -> None:
    """发布一个实时失效事件。

    本进程 SSE 立即收到；同时投递到 Redis 供其他 API Worker / 浏览器接收。
    函数保证不向调用方抛出异常，业务代码可以在事务提交后安全调用。
    """
    try:
        if not topic or not isinstance(topic, str) or len(topic) > 64:
            return
        envelope = make_event(topic, data)
        _dispatch_local(envelope)
        _enqueue_redis(envelope)
    except Exception:  # noqa: BLE001 - 实时推送失败不能影响业务主流程
        logger.exception("发布实时事件失败: topic=%s", topic)


def publish_realtime_many(topics: list[str] | set[str] | tuple[str, ...], data: Any = None) -> None:
    """一次发布多个主题事件；用于一次事务同时影响多个页面订阅主题的场景。"""
    for topic in sorted(set(topics)):
        publish_realtime(topic, data)


# ---------------------------------------------------------------------------
# Redis 订阅桥接：API 进程把其他进程（Celery Worker / 独立服务）发布的事件转发给本地 SSE 连接
# ---------------------------------------------------------------------------

_bridge_lock = threading.Lock()
_bridge_thread: threading.Thread | None = None
_bridge_stop: threading.Event | None = None
_bridge_client: Any = None


def _redis_bridge_loop(stop_event: threading.Event) -> None:
    """持续订阅 Redis 事件通道，断线后自动重连。"""
    global _bridge_client
    backoff = 1.0
    while not stop_event.is_set():
        client = None
        pubsub = None
        try:
            import redis

            settings = get_settings()
            client = redis.Redis.from_url(
                settings.redis_url,
                socket_connect_timeout=2,
                socket_timeout=1,
                health_check_interval=30,
            )
            _bridge_client = client
            pubsub = client.pubsub(ignore_subscribe_messages=True)
            pubsub.subscribe(REDIS_CHANNEL)
            backoff = 1.0
            while not stop_event.is_set():
                message = pubsub.get_message(timeout=1.0)
                if not message:
                    continue
                raw = message.get("data")
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8", errors="replace")
                try:
                    envelope = json.loads(raw)
                except (TypeError, ValueError):
                    continue
                if not isinstance(envelope, dict):
                    continue
                # 跳过本进程自己发布的事件：本地已即时投递，避免重复触发页面刷新
                if envelope.get("origin") == _INSTANCE_ID:
                    continue
                _dispatch_local(envelope)
        except Exception as exc:  # noqa: BLE001 - 桥接线程不可中断业务
            _log_rate_limited("实时事件 Redis 订阅桥接异常，将自动重连", exc)
            stop_event.wait(backoff)
            backoff = min(backoff * 2, 10.0)
        finally:
            if pubsub is not None:
                try:
                    pubsub.close()
                except Exception:
                    pass
            if client is not None:
                try:
                    client.close()
                except Exception:
                    pass
            if _bridge_client is client:
                _bridge_client = None


def start_realtime_bridge() -> None:
    """启动 API 进程的 Redis 订阅桥接线程（幂等）。"""
    global _bridge_thread, _bridge_stop
    settings = get_settings()
    if not settings.realtime_redis_enabled:
        return
    with _bridge_lock:
        if _bridge_thread is not None and _bridge_thread.is_alive():
            return
        _bridge_stop = threading.Event()
        _bridge_thread = threading.Thread(
            target=_redis_bridge_loop,
            args=(_bridge_stop,),
            name="netauto-realtime-bridge",
            daemon=True,
        )
        _bridge_thread.start()


def stop_realtime_bridge() -> None:
    """停止 Redis 订阅桥接线程，供应用关闭与测试清理使用。"""
    global _bridge_thread, _bridge_stop, _bridge_client
    with _bridge_lock:
        stop_event = _bridge_stop
        thread = _bridge_thread
        _bridge_stop = None
        _bridge_thread = None
    if stop_event is not None:
        stop_event.set()
    client = _bridge_client
    _bridge_client = None
    if client is not None:
        try:
            client.close()
        except Exception:
            pass
    if thread is not None and thread is not threading.current_thread():
        thread.join(timeout=3.0)


# ---------------------------------------------------------------------------
# SQLAlchemy 提交钩子：变更表 -> 页面订阅主题
# ---------------------------------------------------------------------------

# 表名到前端订阅主题的映射；每个主题对应一类页面数据，前端只做“收到失效事件 -> 重新拉取”
TABLE_TOPICS: dict[str, tuple[str, ...]] = {
    "config_templates": ("templates",),
    "template_versions": ("templates",),
    "batch_deploy_tasks": ("batch_deploy", "dashboard", "system_info"),
    "batch_deploy_targets": ("batch_deploy", "dashboard"),
    "backups": ("backups", "dashboard", "devices"),
    "collectors": ("collectors",),
    "collector_variants": ("collectors",),
    "collector_runs": ("collectors",),
    "collection_tasks": ("collectors", "system_info"),
    "transfer_jobs": ("transfers", "system_info"),
    "transfer_targets": ("transfers",),
    "scheduled_tasks": ("scheduled_tasks", "system_info"),
    "scheduled_task_targets": ("scheduled_tasks",),
    "scheduled_task_runs": ("scheduled_tasks", "system_info"),
    "config_check_rules": ("config_check",),
    "config_check_branches": ("config_check",),
    "config_check_steps": ("config_check",),
    "config_check_items": ("config_check",),
    "config_check_runs": ("config_check", "system_info"),
    "config_check_results": ("config_check",),
    "devices": ("devices", "dashboard", "system_info"),
    "radius_builtin_configs": ("radius",),
    "radius_routing_configs": ("radius",),
    "radius_external_servers": ("radius",),
    "radius_nas_clients": ("radius",),
    "radius_policies": ("radius",),
    "radius_sessions": ("radius",),
    "radius_runtime_states": ("radius",),
    "radius_audit_logs": ("radius",),
    "file_server_runtime_states": ("file_server",),
    "notification_channels": ("notifications",),
    "notification_logs": ("notifications",),
    "report_records": ("reports", "system_info"),
    "network_devices": ("network",),
    "dhcp_servers": ("network",),
    "command_templates": ("network",),
    "mac_whitelist": ("network",),
    "ip_binding": ("network",),
    "international_requests": ("network",),
    "network_deploy_tasks": ("network", "dashboard", "system_info"),
    "network_deploy_targets": ("network",),
    # 系统设置保存后：系统信息卡与文件服务器 / RADIUS 配置页可能需要同步
    "system_settings": ("system_info", "file_server", "radius"),
    "users": ("users", "sync_users", "system_info"),
    "ldap_sync_runs": ("sync_users", "users", "system_info"),
}

# 过滤掉不应触发任何页面刷新的表（刷新令牌会话写入频繁且与列表展示无关）
_IGNORED_TABLES = {"refresh_tokens"}

_PENDING_TABLES_KEY = "netauto_realtime_pending_tables"
_hooks_installed = False


def topics_for_tables(tables: set[str] | list[str] | tuple[str, ...]) -> set[str]:
    """按表名集合汇总需要推送的主题，供提交钩子与测试复用。"""
    topics: set[str] = set()
    for table in tables:
        if table in _IGNORED_TABLES:
            continue
        topics.update(TABLE_TOPICS.get(table, ()))
    return topics


def _remember_table(session: Session, table: str | None) -> None:
    if not table:
        return
    try:
        pending = session.info.setdefault(_PENDING_TABLES_KEY, set())
        if isinstance(pending, set):
            pending.add(table)
    except Exception:  # noqa: BLE001 - 记录失败不影响会话
        pass


def _on_before_flush(session: Session, _flush_context: Any, _instances: Any) -> None:
    """ORM 新增 / 修改 / 删除在 flush 时记录涉及的数据表。"""
    try:
        for obj in session.new:
            _remember_table(session, getattr(obj, "__tablename__", None))
        for obj in session.dirty:
            _remember_table(session, getattr(obj, "__tablename__", None))
        for obj in session.deleted:
            _remember_table(session, getattr(obj, "__tablename__", None))
    except Exception:  # noqa: BLE001
        logger.debug("收集 ORM 变更表失败", exc_info=True)


def _on_do_orm_execute(state: Any) -> None:
    """批量 Query.update()/delete() 不经过 flush 实例集合，从 ORM 语句映射器记录表名。"""
    try:
        if not (getattr(state, "is_update", False) or getattr(state, "is_delete", False)):
            return
        mapper = getattr(state, "bind_mapper", None)
        local_table = getattr(mapper, "local_table", None) if mapper is not None else None
        table = getattr(local_table, "name", None) if local_table is not None else None
        session = getattr(state, "session", None)
        if table and session is not None:
            _remember_table(session, table)
    except Exception:  # noqa: BLE001
        logger.debug("收集批量更新表失败", exc_info=True)


def _on_after_commit(session: Session) -> None:
    """事务成功提交后发布主题失效事件；提交失败（回滚）不会触发。"""
    try:
        tables = session.info.pop(_PENDING_TABLES_KEY, None)
        if not tables:
            return
        topics = topics_for_tables(tables)
        if topics:
            payload = {"tables": sorted(tables)}
            for topic in sorted(topics):
                publish_realtime(topic, payload)
    except Exception:  # noqa: BLE001 - 推送失败不能影响业务提交
        logger.exception("实时事件提交钩子执行失败")


def _on_after_rollback(session: Session) -> None:
    try:
        session.info.pop(_PENDING_TABLES_KEY, None)
    except Exception:  # noqa: BLE001
        pass


def install_db_realtime_hooks() -> None:
    """在全局 Session 类上安装提交钩子，供 API 与后台 Worker 进程同时生效（幂等）。"""
    global _hooks_installed
    if _hooks_installed:
        return
    event.listen(Session, "before_flush", _on_before_flush)
    event.listen(Session, "do_orm_execute", _on_do_orm_execute)
    event.listen(Session, "after_commit", _on_after_commit)
    event.listen(Session, "after_rollback", _on_after_rollback)
    _hooks_installed = True
