"""实时推送（SSE）接口。

前端使用 fetch + Bearer Token 读取事件流（EventSource 无法设置 Authorization 请求头，
若把令牌放到 URL 查询串会进入代理 / 访问日志，因此不采用 EventSource）。
服务端在连接期间不持有数据库会话：连接认证只做一次短事务校验，之后每 30 秒复查
账号启用状态与令牌版本；Access Token 到期或会话失效时主动结束流，由前端刷新令牌后重连。
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from app.core.db import SessionLocal
from app.core.deps import oauth2_scheme, requires_password_change
from app.core.realtime import (
    make_event,
    register_subscriber,
    unregister_subscriber,
)
from app.core.security import decode_token
from app.models import User

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/realtime", tags=["实时推送"])

# 心跳与系统信息兜底刷新间隔（秒）：心跳携带服务器时间，系统信息页收到后静默刷新在线状态 / 任务数
HEARTBEAT_SECONDS = 10
SYSTEM_INFO_TICK_SECONDS = 15
# 期间每 30 秒复查一次账号状态与 token_version，保证禁用 / 改密后长连接尽快断开
SUBJECT_CHECK_SECONDS = 30.0
# 单用户最大并发 SSE 连接数，防止异常页面 / 脚本耗尽连接资源
MAX_CONNECTIONS_PER_USER = 10
# 可选主题过滤最多允许的主题数量，避免超长查询串
MAX_TOPIC_FILTERS = 32

_credential_exc = HTTPException(
    status_code=status.HTTP_401_UNAUTHORIZED,
    detail="登录状态无效或已过期",
    headers={"WWW-Authenticate": "Bearer"},
)

_password_change_exc = HTTPException(
    status_code=status.HTTP_403_FORBIDDEN,
    detail="当前账号需先修改密码后再继续操作",
)

_connection_lock = threading.Lock()
_active_connections: dict[int, int] = {}


def _acquire_connection(user_id: int) -> bool:
    """占用一个用户 SSE 连接名额；超过上限返回 False。"""
    with _connection_lock:
        current = _active_connections.get(user_id, 0)
        if current >= MAX_CONNECTIONS_PER_USER:
            return False
        _active_connections[user_id] = current + 1
        return True


def _release_connection(user_id: int) -> None:
    """释放用户 SSE 连接名额，计数归零时清理键。"""
    with _connection_lock:
        current = _active_connections.get(user_id, 0)
        if current <= 1:
            _active_connections.pop(user_id, None)
        else:
            _active_connections[user_id] = current - 1


def _authenticate_stream(token: str) -> tuple[int, int, float]:
    """短事务校验 SSE 访问令牌，返回 (user_id, token_version, exp 时间戳)。

    不复用 get_current_user 的依赖注入，避免流式响应期间持有数据库会话。
    """
    try:
        payload = decode_token(token)
    except Exception:
        raise _credential_exc
    if payload.get("type", "access") != "access":
        raise _credential_exc
    username = payload.get("sub")
    if not username:
        raise _credential_exc
    try:
        token_version = int(payload.get("ver", 0))
        expires_at = float(payload.get("exp") or 0)
    except (TypeError, ValueError):
        raise _credential_exc
    db: Session = SessionLocal()
    try:
        user = db.query(User).filter(User.username == username).first()
        if (
            user is None
            or not user.is_active
            or int(user.token_version or 0) != token_version
        ):
            raise _credential_exc
        if requires_password_change(user):
            # 待改密状态禁止建立实时推送连接，改密后由前端使用新令牌重连
            raise _password_change_exc
        return int(user.id), token_version, expires_at
    finally:
        db.close()


def _stream_subject_valid(user_id: int, token_version: int) -> bool:
    """流存活期间复查账号是否仍启用、令牌版本是否未变化。"""
    db: Session = SessionLocal()
    try:
        user = db.get(User, user_id)
        return bool(
            user is not None
            and user.is_active
            and int(user.token_version or 0) == token_version
            and not requires_password_change(user)
        )
    except Exception:
        # 数据库瞬时异常时保留连接，令牌过期与下次复查仍会兜底
        logger.debug("SSE 连接账号状态复查失败", exc_info=True)
        return True
    finally:
        db.close()


def _sse_frame(envelope: dict) -> bytes:
    """把事件信封编码为 SSE 帧：一行 id + 一行 data，空行结束。"""
    data = json.dumps(envelope, ensure_ascii=False, separators=(",", ":"), default=str)
    event_id = str(envelope.get("id") or "")
    return f"id: {event_id}\ndata: {data}\n\n".encode("utf-8")


def _server_time_envelope() -> dict:
    """构造当前服务器时间事件，供前端校准时钟并驱动秒级本地递增显示。"""
    now = datetime.now(timezone.utc)
    return make_event(
        "server_time",
        {"server_time": now.isoformat(), "timestamp": int(now.timestamp() * 1000)},
    )


def _parse_topic_filter(raw: str | None) -> frozenset[str] | None:
    """解析可选 topics 查询参数；为空表示接收全部主题。"""
    if not raw:
        return None
    topics = {item.strip() for item in raw.split(",") if item.strip()}
    if len(topics) > MAX_TOPIC_FILTERS:
        raise HTTPException(status_code=400, detail="订阅主题数量过多")
    if any(len(item) > 64 for item in topics):
        raise HTTPException(status_code=400, detail="订阅主题名称过长")
    return frozenset(topics)


@router.get("/events")
async def realtime_events(
    request: Request,
    token: str = Depends(oauth2_scheme),
    topics: str | None = Query(default=None, description="可选：逗号分隔的事件主题过滤"),
):
    """SSE 实时事件流：推送数据变更主题、服务器时间心跳与系统信息刷新信号。"""
    user_id, token_version, expires_at = _authenticate_stream(token)
    topic_filter = _parse_topic_filter(topics)
    if not _acquire_connection(user_id):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="实时连接数过多，请关闭多余页面后重试",
        )

    async def event_stream():
        loop = asyncio.get_running_loop()
        token_id, queue = register_subscriber(loop, topic_filter)
        send_system_tick = topic_filter is None or "system_info" in topic_filter
        last_subject_check = time.monotonic()
        next_heartbeat = loop.time()
        next_system_tick = loop.time() + SYSTEM_INFO_TICK_SECONDS
        try:
            while True:
                # 统一用短超时轮询断开状态，保证客户端关闭后尽快释放订阅与连接名额
                now_loop = loop.time()
                deadline = min(next_heartbeat, next_system_tick) if send_system_tick else next_heartbeat
                timeout = max(0.05, min(deadline - now_loop, 5.0))
                envelope = None
                try:
                    envelope = await asyncio.wait_for(queue.get(), timeout=timeout)
                except asyncio.TimeoutError:
                    envelope = None

                if envelope is not None:
                    yield _sse_frame(envelope)

                if await request.is_disconnected():
                    break
                if expires_at and time.time() >= expires_at:
                    # Access Token 到期：主动结束流，前端收到流结束会使用 Refresh Cookie 换新令牌重连
                    break
                mono = time.monotonic()
                if mono - last_subject_check >= SUBJECT_CHECK_SECONDS:
                    last_subject_check = mono
                    if not await asyncio.to_thread(
                        _stream_subject_valid, user_id, token_version
                    ):
                        break

                now_loop = loop.time()
                if now_loop >= next_heartbeat:
                    next_heartbeat = now_loop + HEARTBEAT_SECONDS
                    yield _sse_frame(_server_time_envelope())
                if send_system_tick and now_loop >= next_system_tick:
                    next_system_tick = now_loop + SYSTEM_INFO_TICK_SECONDS
                    # 服务器端推送系统信息刷新信号（当前连接无需前端定时轮询）
                    yield _sse_frame(make_event("system_info", {"reason": "tick"}))
        except asyncio.CancelledError:
            raise
        finally:
            unregister_subscriber(token_id)
            _release_connection(user_id)

    headers = {
        "Cache-Control": "no-cache, no-transform",
        "Connection": "keep-alive",
        # 关闭 Nginx / 其他反向代理响应缓冲，确保事件即时到达浏览器
        "X-Accel-Buffering": "no",
    }
    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers=headers,
    )
