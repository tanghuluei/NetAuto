"""独立 RADIUS 服务进程入口（python -m app.servers.radius_server）。

Docker 中由 servers 容器与文件服务器进程一起启动，也可在开发环境通过启动脚本
或手动运行。监听 UDP 认证 / 计费端口（默认 1812 / 1813，可由环境变量
RADIUS_AUTH_PORT / RADIUS_ACCT_PORT / RADIUS_BIND_HOST 覆盖数据库配置），
定期写入运行心跳。
"""

from __future__ import annotations

import logging
import os
import signal
import socket
import socketserver
import threading
import time
import uuid
from datetime import datetime
from typing import Any

from app.core.config import get_settings
from app.core.db import SessionLocal, init_db
from app.core.log_setup import setup_logging
from app.core.runtime_status import remove_service_status, write_service_status
from app.models.base import utcnow
from app.services.radius_service import (
    get_radius_builtin_config_dict,
    get_radius_failover_config_dict,
    mark_radius_runtime_stopped,
    probe_configured_radius_external_servers,
    process_radius_access_request,
    process_radius_accounting_request,
    update_radius_runtime_state,
)
from app.services.radius_protocol import (
    MAX_PACKET_SIZE,
    RADIUS_ACCESS_ACCEPT,
)

logger = logging.getLogger(__name__)

# 心跳刷新间隔（秒），管理页面超过 RUNTIME_ONLINE_SECONDS 未收到心跳视为离线
HEARTBEAT_INTERVAL_SECONDS = 10
# RADIUS 认证/计费共享的并发处理上限，避免突发 UDP 请求打满线程与数据库连接池
MAX_CONCURRENT_REQUESTS = 64
# 单个来源 IP 每秒允许的请求数上限（固定窗口限流）
MAX_REQUESTS_PER_IP_PER_SECOND = 200


class ConcurrencyLimiter:
    """跨认证/计费服务共享的并发槽位与单 IP 限流器。"""

    def __init__(self, max_concurrent: int = MAX_CONCURRENT_REQUESTS) -> None:
        self._semaphore = threading.BoundedSemaphore(max(1, max_concurrent))
        self._active = 0
        self._active_cond = threading.Condition()
        self._rate_lock = threading.Lock()
        self._rate_windows: dict[str, tuple[int, int]] = {}
        self.dropped_overload = 0
        self.dropped_rate_limit = 0

    def try_acquire(self) -> bool:
        if not self._semaphore.acquire(blocking=False):
            with self._active_cond:
                self.dropped_overload += 1
            return False
        with self._active_cond:
            self._active += 1
        return True

    def release(self) -> None:
        with self._active_cond:
            if self._active > 0:
                self._active -= 1
            self._active_cond.notify_all()
        self._semaphore.release()

    def allow_source(self, source_ip: str) -> bool:
        """按秒级固定窗口限制单个来源 IP，拒绝时返回 False。"""
        now = int(time.monotonic())
        with self._rate_lock:
            # 定期清理过期窗口，防止来源 IP 字典无限增长
            if len(self._rate_windows) > 1024:
                expired = [ip for ip, (window, _) in self._rate_windows.items() if window != now]
                for ip in expired[:512]:
                    self._rate_windows.pop(ip, None)
            window, count = self._rate_windows.get(source_ip, (now, 0))
            if window != now:
                window, count = now, 0
            count += 1
            self._rate_windows[source_ip] = (window, count)
            if count > MAX_REQUESTS_PER_IP_PER_SECOND:
                self.dropped_rate_limit += 1
                return False
            return True

    def wait_idle(self, timeout: float = 5.0) -> bool:
        """停机时等待在途请求处理完成，返回是否全部结束。"""
        deadline = time.monotonic() + timeout
        with self._active_cond:
            while self._active > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._active_cond.wait(min(remaining, 0.2))
            return True


class RuntimeStats:
    """线程安全的请求计数，随心跳写入 radius_runtime_states。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.auth_requests = 0
        self.auth_accepts = 0
        self.auth_rejects = 0
        self.acct_requests = 0

    def inc_auth_request(self) -> None:
        with self._lock:
            self.auth_requests += 1

    def inc_auth_result(self, accepted: bool) -> None:
        with self._lock:
            if accepted:
                self.auth_accepts += 1
            else:
                self.auth_rejects += 1

    def inc_acct_request(self) -> None:
        with self._lock:
            self.acct_requests += 1

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return {
                "auth_requests": self.auth_requests,
                "auth_accepts": self.auth_accepts,
                "auth_rejects": self.auth_rejects,
                "acct_requests": self.acct_requests,
            }


class RadiusUDPHandler(socketserver.BaseRequestHandler):
    """每个 UDP 请求在线程池中处理，使用独立数据库会话。"""

    def handle(self) -> None:
        data, sock = self.request
        source_ip = self.client_address[0]
        server: Any = self.server
        kind = server.kind
        stats: RuntimeStats = server.stats
        limiter: ConcurrencyLimiter = server.limiter
        # 单 IP 请求速率过高或共享并发槽位已满时直接丢弃请求，由 NAS 侧按 RADIUS 重传策略重试
        if not limiter.allow_source(source_ip):
            logger.warning("RADIUS %s 请求被限流丢弃（来源 %s）", kind, source_ip)
            return
        if not limiter.try_acquire():
            logger.warning("RADIUS %s 并发已达上限，丢弃请求（来源 %s）", kind, source_ip)
            return
        try:
            response: bytes | None = None
            db = SessionLocal()
            try:
                if kind == "auth":
                    stats.inc_auth_request()
                    # 分发入口按当前主用侧转发外部或交给内置处理，不可用时自动回退
                    response = process_radius_access_request(db, data, source_ip)
                    if response:
                        stats.inc_auth_result(response[0] == RADIUS_ACCESS_ACCEPT)
                else:
                    stats.inc_acct_request()
                    response = process_radius_accounting_request(db, data, source_ip)
            except Exception:
                logger.exception("处理 RADIUS %s 请求失败（来源 %s）", kind, source_ip)
                try:
                    db.rollback()
                except Exception:
                    pass
                response = None
            finally:
                db.close()
            if response:
                try:
                    sock.sendto(response, self.client_address)
                except OSError:
                    logger.exception("发送 RADIUS %s 响应失败（目标 %s）", kind, source_ip)
        finally:
            limiter.release()


class ThreadedRadiusUDPServer(socketserver.ThreadingUDPServer):
    # Windows 上 SO_REUSEADDR 语义会允许端口被重复占用，仅非 Windows 平台启用快速复用
    allow_reuse_address = os.name != "nt"
    daemon_threads = True
    # 控制请求线程队列长度，避免突发流量无限创建线程
    request_queue_size = 128

    def __init__(
        self,
        server_address,
        handler_cls,
        *,
        kind: str,
        stats: RuntimeStats,
        limiter: ConcurrencyLimiter,
    ):
        self.kind = kind
        self.stats = stats
        self.limiter = limiter
        super().__init__(server_address, handler_cls)


class ThreadedRadiusUDPv6Server(ThreadedRadiusUDPServer):
    address_family = socket.AF_INET6


def _read_listen_config() -> tuple[str, int, int]:
    """环境变量优先于数据库配置，便于容器端口映射与数据库配置保持一致。"""
    db = SessionLocal()
    try:
        config = get_radius_builtin_config_dict(db)
    finally:
        db.close()
    host = str(os.getenv("RADIUS_BIND_HOST") or config.get("bind_host") or "0.0.0.0").strip()
    auth_port_raw = os.getenv("RADIUS_AUTH_PORT") or str(config.get("auth_port") or 1812)
    acct_port_raw = os.getenv("RADIUS_ACCT_PORT") or str(config.get("acct_port") or 1813)
    try:
        auth_port = int(auth_port_raw)
        acct_port = int(acct_port_raw)
    except ValueError as exc:
        raise SystemExit(f"RADIUS 端口配置不正确：{auth_port_raw} / {acct_port_raw}") from exc
    if auth_port < 1 or auth_port > 65535 or acct_port < 1 or acct_port > 65535:
        raise SystemExit("RADIUS 端口必须在 1-65535 之间")
    if auth_port == acct_port:
        raise SystemExit("RADIUS 认证端口与计费端口不能相同")
    return host, auth_port, acct_port


def _write_heartbeat(
    *,
    instance_id: str,
    auth_port: int,
    acct_port: int,
    started_at: datetime,
    stats: RuntimeStats,
) -> None:
    db = SessionLocal()
    try:
        update_radius_runtime_state(
            db,
            instance_id=instance_id,
            hostname=socket.gethostname(),
            pid=os.getpid(),
            auth_port=auth_port,
            acct_port=acct_port,
            started_at=started_at,
            **stats.snapshot(),
        )
    except Exception:
        logger.exception("写入 RADIUS 运行心跳失败")
        try:
            db.rollback()
        except Exception:
            pass
    finally:
        db.close()


def _heartbeat_loop(
    stop_event: threading.Event,
    *,
    instance_id: str,
    auth_port: int,
    acct_port: int,
    started_at: datetime,
    stats: RuntimeStats,
) -> None:
    while not stop_event.wait(HEARTBEAT_INTERVAL_SECONDS):
        _write_heartbeat(
            instance_id=instance_id,
            auth_port=auth_port,
            acct_port=acct_port,
            started_at=started_at,
            stats=stats,
        )


def _external_probe_loop(stop_event: threading.Event) -> None:
    """按数据库配置的探测间隔周期探活所有已启用外部 RADIUS，支持运行时调整间隔。"""
    while not stop_event.is_set():
        interval = 30
        db = SessionLocal()
        try:
            routing = get_radius_failover_config_dict(db)
            interval = max(5, int(routing.get("probe_interval_seconds") or 30))
            probe_configured_radius_external_servers(db)
        except Exception:
            logger.exception("外部 RADIUS 主动心跳探测循环异常")
            try:
                db.rollback()
            except Exception:
                pass
        finally:
            db.close()
        stop_event.wait(interval)


def run_server() -> None:
    settings = get_settings()
    # 独立 RADIUS 服务写入 logs/backend.log/radius-server/radius-server.log
    setup_logging(service="radius-server")
    if settings.auto_create_tables:
        init_db()
    host, auth_port, acct_port = _read_listen_config()
    server_cls = ThreadedRadiusUDPv6Server if ":" in host else ThreadedRadiusUDPServer
    stats = RuntimeStats()
    limiter = ConcurrencyLimiter()
    auth_server: ThreadedRadiusUDPServer | None = None
    acct_server: ThreadedRadiusUDPServer | None = None
    try:
        auth_server = server_cls(
            (host, auth_port),
            RadiusUDPHandler,
            kind="auth",
            stats=stats,
            limiter=limiter,
        )
        acct_server = server_cls(
            (host, acct_port),
            RadiusUDPHandler,
            kind="acct",
            stats=stats,
            limiter=limiter,
        )
    except OSError as exc:
        if auth_server is not None:
            auth_server.server_close()
        if acct_server is not None:
            acct_server.server_close()
        logger.error(
            "RADIUS 服务启动失败，无法监听 UDP %s:%s/%s：%s",
            host,
            auth_port,
            acct_port,
            exc,
        )
        raise SystemExit(1) from exc

    instance_id = uuid.uuid4().hex
    started_at = utcnow()
    stop_event = threading.Event()

    def _handle_signal(signum, _frame):
        logger.info("收到信号 %s，准备停止 RADIUS 服务", signum)
        stop_event.set()

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _handle_signal)
            except ValueError:
                pass

    try:
        _write_heartbeat(
            instance_id=instance_id,
            auth_port=auth_port,
            acct_port=acct_port,
            started_at=started_at,
            stats=stats,
        )
        auth_thread = threading.Thread(
            target=auth_server.serve_forever,
            kwargs={"poll_interval": 0.5},
            name="radius-auth",
            daemon=True,
        )
        acct_thread = threading.Thread(
            target=acct_server.serve_forever,
            kwargs={"poll_interval": 0.5},
            name="radius-acct",
            daemon=True,
        )
        heartbeat_thread = threading.Thread(
            target=_heartbeat_loop,
            kwargs={
                "stop_event": stop_event,
                "instance_id": instance_id,
                "auth_port": auth_port,
                "acct_port": acct_port,
                "started_at": started_at,
                "stats": stats,
            },
            name="radius-heartbeat",
            daemon=True,
        )
        probe_thread = threading.Thread(
            target=_external_probe_loop,
            kwargs={"stop_event": stop_event},
            name="radius-external-probe",
            daemon=True,
        )
        auth_thread.start()
        acct_thread.start()
        heartbeat_thread.start()
        probe_thread.start()
        try:
            # 记录实际监听端口，供本地看门狗在不访问数据库的前提下做端口健康检查
            write_service_status(
                "radius-server",
                {
                    "bind_host": host,
                    "auth_port": auth_port,
                    "acct_port": acct_port,
                },
            )
        except Exception:  # noqa: BLE001 - 状态文件写入失败不影响 RADIUS 服务运行
            logger.debug("写入 RADIUS 本地运行时状态失败", exc_info=True)
        logger.info(
            "RADIUS 服务已启动：认证 UDP %s:%s，计费 UDP %s:%s",
            host,
            auth_port,
            host,
            acct_port,
        )
        while not stop_event.is_set():
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        stop_event.set()
        for server in (auth_server, acct_server):
            try:
                server.shutdown()
                server.server_close()
            except Exception:
                pass
        # 等待在途请求处理完成，避免停机时直接关闭数据库会话
        if not limiter.wait_idle(timeout=5.0):
            logger.warning("RADIUS 停机时仍有在途请求未结束")
        # 刷新最终计数并清除在线心跳
        _write_heartbeat(
            instance_id=instance_id,
            auth_port=auth_port,
            acct_port=acct_port,
            started_at=started_at,
            stats=stats,
        )
        remove_service_status("radius-server", pid=os.getpid())
        db = SessionLocal()
        try:
            mark_radius_runtime_stopped(db, instance_id)
        finally:
            db.close()
        logger.info("RADIUS 服务已停止")


def main() -> None:
    run_server()


if __name__ == "__main__":
    main()
