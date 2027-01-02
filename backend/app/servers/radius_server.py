"""独立 RADIUS 服务进程入口（python -m app.servers.radius_server）。

Docker 中由 servers 容器与文件服务器进程一起启动，也可在开发环境通过启动脚本
或手动运行。监听 UDP 认证 / 计费端口（默认 1812 / 1813，可由环境变量
RADIUS_AUTH_PORT / RADIUS_ACCT_PORT / RADIUS_BIND_HOST 覆盖数据库配置），
定期写入运行心跳与完整请求指标。

本版本增强：
- UDP 重传去重：相同来源、相同原始报文在 TTL 内回放缓存响应，并发重复请求合并等待；
- 完整指标：认证接受 / 拒绝 / 挑战 / 异常、计费成功 / 异常、去重命中、限流与过载丢弃；
- 监听配置热重载：管理页面修改监听地址 / 端口后自动重新绑定 UDP 端口并更新运行状态，
  绑定失败时保留原监听并记录 last_reload_error 供管理页面展示；
- 所有耗时探测在后台线程执行，不阻塞请求处理线程。
"""

from __future__ import annotations

import hashlib
import logging
import os
import signal
import socket
import socketserver
import threading
import time
import uuid
from datetime import datetime
from typing import Any, Callable

from app.core.config import get_settings
from app.core.db import SessionLocal, init_db
from app.core.log_setup import setup_logging
from app.core.self_heal import SelfHealMonitor
from app.models.base import utcnow
from app.radius.config import (
    get_radius_builtin_config_dict,
    get_radius_failover_config_dict,
)
from app.radius.constants import (
    MAX_PACKET_SIZE,
    RADIUS_ACCESS_ACCEPT,
    RADIUS_ACCESS_CHALLENGE,
    RADIUS_ACCESS_REJECT,
)
from app.radius.dedup import RequestDedupCache
from app.radius.gateway import (
    process_radius_access_request,
    process_radius_accounting_request,
)
from app.radius.probe import probe_configured_radius_external_servers
from app.radius.runtime import (
    mark_radius_runtime_stopped,
    update_radius_runtime_state,
)

logger = logging.getLogger(__name__)

# 心跳刷新间隔（秒），管理页面超过 RUNTIME_ONLINE_SECONDS 未收到心跳视为离线
HEARTBEAT_INTERVAL_SECONDS = 10
# 监听配置热重载检测间隔（秒）
CONFIG_RELOAD_CHECK_INTERVAL_SECONDS = 1.0
# RADIUS 认证/计费共享的并发处理上限，避免突发 UDP 请求打满线程与数据库连接池
MAX_CONCURRENT_REQUESTS = 64
# 单个来源 IP 每秒允许的请求数上限（固定窗口限流）
MAX_REQUESTS_PER_IP_PER_SECOND = 200
# NAS 重传去重缓存：TTL 5 秒、最多 4096 条
DEDUP_TTL_SECONDS = 5.0
DEDUP_MAX_ENTRIES = 4096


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

    def snapshot_drops(self) -> dict[str, int]:
        """返回限流 / 过载丢弃累计计数，供心跳写入运行状态表。"""
        with self._rate_lock:
            rate = int(self.dropped_rate_limit)
        with self._active_cond:
            overload = int(self.dropped_overload)
        return {"dropped_rate_limit": rate, "dropped_overload": overload}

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
        self.auth_challenges = 0
        self.auth_errors = 0
        self.acct_requests = 0
        self.acct_accepts = 0
        self.acct_errors = 0
        self.dedup_hits = 0

    def inc_auth_request(self) -> None:
        with self._lock:
            self.auth_requests += 1

    def record_auth_result(self, response_code: int | None) -> None:
        """按响应码累计认证结果；None 表示处理异常或校验失败未响应。"""
        with self._lock:
            if response_code == RADIUS_ACCESS_ACCEPT:
                self.auth_accepts += 1
            elif response_code == RADIUS_ACCESS_REJECT:
                self.auth_rejects += 1
            elif response_code == RADIUS_ACCESS_CHALLENGE:
                self.auth_challenges += 1
            else:
                self.auth_errors += 1

    def inc_auth_result(self, accepted: bool) -> None:
        """兼容旧调用：仅按是否接受累计计数。"""
        self.record_auth_result(
            RADIUS_ACCESS_ACCEPT if accepted else RADIUS_ACCESS_REJECT
        )

    def inc_acct_request(self) -> None:
        with self._lock:
            self.acct_requests += 1

    def record_acct_result(self, ok: bool) -> None:
        with self._lock:
            if ok:
                self.acct_accepts += 1
            else:
                self.acct_errors += 1

    def inc_dedup_hit(self) -> None:
        with self._lock:
            self.dedup_hits += 1

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return {
                "auth_requests": self.auth_requests,
                "auth_accepts": self.auth_accepts,
                "auth_rejects": self.auth_rejects,
                "auth_challenges": self.auth_challenges,
                "auth_errors": self.auth_errors,
                "acct_requests": self.acct_requests,
                "acct_accepts": self.acct_accepts,
                "acct_errors": self.acct_errors,
                "dedup_hits": self.dedup_hits,
            }


class RadiusUDPHandler(socketserver.BaseRequestHandler):
    """每个 UDP 请求在线程池中处理，使用独立数据库会话并接入重传去重缓存。"""

    def handle(self) -> None:
        data, sock = self.request
        source_ip = self.client_address[0]
        server: Any = self.server
        kind = server.kind
        stats: RuntimeStats = server.stats
        limiter: ConcurrencyLimiter = server.limiter
        dedup: RequestDedupCache = server.dedup
        # 单 IP 请求速率过高或共享并发槽位已满时直接丢弃请求，由 NAS 侧按 RADIUS 重传策略重试
        if not limiter.allow_source(source_ip):
            logger.warning("RADIUS %s 请求被限流丢弃（来源 %s）", kind, source_ip)
            return
        if not limiter.try_acquire():
            logger.warning("RADIUS %s 并发已达上限，丢弃请求（来源 %s）", kind, source_ip)
            return
        try:
            if kind == "auth":
                stats.inc_auth_request()
            else:
                stats.inc_acct_request()

            def _process_once() -> bytes | None:
                """真正执行一次认证 / 计费处理（独立数据库会话，异常回滚并返回无响应）。"""
                db = SessionLocal()
                try:
                    if kind == "auth":
                        # 分发入口按当前主用侧转发外部或交给内置处理，不可用时自动回退
                        return process_radius_access_request(db, data, source_ip)
                    return process_radius_accounting_request(db, data, source_ip)
                except Exception:
                    logger.exception("处理 RADIUS %s 请求失败（来源 %s）", kind, source_ip)
                    try:
                        db.rollback()
                    except Exception:
                        pass
                    return None
                finally:
                    db.close()

            dedup_key = RequestDedupCache.make_key(kind, source_ip, data)
            response, from_cache = dedup.get_or_process(
                dedup_key, _process_once, wait_timeout=8.0
            )
            if from_cache:
                stats.inc_dedup_hit()
            # 首次处理一定会记录结果；缓存命中且原始处理无响应时不重复累计异常
            if not (from_cache and response is None):
                if kind == "auth":
                    stats.record_auth_result(response[0] if response else None)
                else:
                    stats.record_acct_result(response is not None)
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
        dedup: RequestDedupCache,
        progress_callback: Callable[[], None] | None = None,
    ):
        self.kind = kind
        self.stats = stats
        self.limiter = limiter
        self.dedup = dedup
        # 监听循环进度回调：serve_forever 每轮 select 后调用 service_actions 时刷新自愈时间戳
        self._progress_callback = progress_callback
        super().__init__(server_address, handler_cls)

    def service_actions(self) -> None:
        """serve_forever 空闲轮询时也会定期调用，用于驱动应用内自愈进度时间戳。"""
        super().service_actions()
        callback = self._progress_callback
        if callback is not None:
            try:
                callback()
            except Exception:  # noqa: BLE001 - 进度回调异常不能中断 RADIUS 监听循环
                pass


class ThreadedRadiusUDPv6Server(ThreadedRadiusUDPServer):
    address_family = socket.AF_INET6


def _listen_config_hash(host: str, auth_port: int, acct_port: int) -> str:
    """生成已生效监听配置摘要，写入运行状态供管理页面核对热重载结果。"""
    raw = f"{host}:{auth_port}:{acct_port}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _has_listen_env_override() -> bool:
    return any(
        str(os.getenv(name) or "").strip()
        for name in ("RADIUS_BIND_HOST", "RADIUS_AUTH_PORT", "RADIUS_ACCT_PORT")
    )


def _read_listen_config(include_env: bool = True) -> tuple[str, int, int]:
    """读取监听配置；环境变量优先于数据库配置，便于容器端口映射与数据库配置保持一致。"""
    db = SessionLocal()
    try:
        config = get_radius_builtin_config_dict(db)
    finally:
        db.close()
    host = str(config.get("bind_host") or "0.0.0.0").strip() or "0.0.0.0"
    auth_port_raw = str(config.get("auth_port") or 1812)
    acct_port_raw = str(config.get("acct_port") or 1813)
    if include_env:
        host = str(os.getenv("RADIUS_BIND_HOST") or host).strip() or "0.0.0.0"
        auth_port_raw = os.getenv("RADIUS_AUTH_PORT") or auth_port_raw
        acct_port_raw = os.getenv("RADIUS_ACCT_PORT") or acct_port_raw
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


def _create_server_pair(
    host: str,
    auth_port: int,
    acct_port: int,
    *,
    stats: RuntimeStats,
    limiter: ConcurrencyLimiter,
    dedup: RequestDedupCache,
    progress_callback: Callable[[str], None] | None = None,
) -> tuple[ThreadedRadiusUDPServer, ThreadedRadiusUDPServer]:
    """绑定认证与计费两个 UDP 监听端口，任一失败时释放已绑定端口并抛出 OSError。

    progress_callback 在各自 serve_forever 监听循环推进时以 "auth" / "acct" 回调，
    供应用内自愈刷新对应监听循环的最后有效工作时间。
    """

    def _callback(kind: str) -> Callable[[], None] | None:
        if progress_callback is None:
            return None
        return lambda: progress_callback(kind)

    server_cls = ThreadedRadiusUDPv6Server if ":" in host else ThreadedRadiusUDPServer
    auth_server: ThreadedRadiusUDPServer | None = None
    acct_server: ThreadedRadiusUDPServer | None = None
    try:
        auth_server = server_cls(
            (host, auth_port),
            RadiusUDPHandler,
            kind="auth",
            stats=stats,
            limiter=limiter,
            dedup=dedup,
            progress_callback=_callback("auth"),
        )
        acct_server = server_cls(
            (host, acct_port),
            RadiusUDPHandler,
            kind="acct",
            stats=stats,
            limiter=limiter,
            dedup=dedup,
            progress_callback=_callback("acct"),
        )
    except OSError:
        if auth_server is not None:
            auth_server.server_close()
        if acct_server is not None:
            acct_server.server_close()
        raise
    return auth_server, acct_server


def _start_server_threads(
    auth_server: ThreadedRadiusUDPServer, acct_server: ThreadedRadiusUDPServer
) -> list[threading.Thread]:
    """启动两个 UDP 服务的 serve_forever 线程。"""
    threads: list[threading.Thread] = []
    for server, name in ((auth_server, "radius-auth"), (acct_server, "radius-acct")):
        thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.5},
            name=name,
            daemon=True,
        )
        thread.start()
        threads.append(thread)
    return threads


def _stop_server_pair(
    auth_server: ThreadedRadiusUDPServer | None,
    acct_server: ThreadedRadiusUDPServer | None,
    threads: list[threading.Thread] | None = None,
) -> None:
    """优雅停止一对 UDP 服务并回收线程。"""
    for server in (auth_server, acct_server):
        if server is None:
            continue
        try:
            server.shutdown()
        except Exception:
            logger.debug("停止 RADIUS UDP 服务异常", exc_info=True)
        try:
            server.server_close()
        except Exception:
            logger.debug("关闭 RADIUS UDP 套接字异常", exc_info=True)
    for thread in threads or []:
        try:
            thread.join(timeout=2.0)
        except Exception:
            pass


def _write_heartbeat(
    *,
    instance_id: str,
    started_at: datetime,
    stats: RuntimeStats,
    limiter: ConcurrencyLimiter,
    state_lock: threading.Lock,
    runtime_state: dict[str, Any],
) -> None:
    """写入运行心跳、已生效监听配置与完整请求指标。"""
    with state_lock:
        snapshot = dict(runtime_state)
    drops = limiter.snapshot_drops()
    db = SessionLocal()
    try:
        update_radius_runtime_state(
            db,
            instance_id=instance_id,
            hostname=socket.gethostname(),
            pid=os.getpid(),
            bind_host=str(snapshot.get("host") or ""),
            auth_port=int(snapshot.get("auth_port") or 0),
            acct_port=int(snapshot.get("acct_port") or 0),
            started_at=started_at,
            listen_config_hash=str(snapshot.get("listen_config_hash") or ""),
            config_reloaded_at=snapshot.get("config_reloaded_at"),
            last_reload_error=str(snapshot.get("last_reload_error") or ""),
            dropped_rate_limit=drops["dropped_rate_limit"],
            dropped_overload=drops["dropped_overload"],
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
    started_at: datetime,
    stats: RuntimeStats,
    limiter: ConcurrencyLimiter,
    state_lock: threading.Lock,
    runtime_state: dict[str, Any],
) -> None:
    while not stop_event.wait(HEARTBEAT_INTERVAL_SECONDS):
        _write_heartbeat(
            instance_id=instance_id,
            started_at=started_at,
            stats=stats,
            limiter=limiter,
            state_lock=state_lock,
            runtime_state=runtime_state,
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
    stats = RuntimeStats()
    limiter = ConcurrencyLimiter()
    dedup = RequestDedupCache(
        ttl_seconds=DEDUP_TTL_SECONDS, max_entries=DEDUP_MAX_ENTRIES
    )
    # 应用内自愈：认证 / 计费监听循环通过 service_actions 触达，主配置热重载循环每轮触达；
    # 任一关键循环超过 SELF_HEAL_TIMEOUT_SECONDS 无推进时进程主动退出（退出码 75）等待拉起
    self_heal = SelfHealMonitor("radius-server")

    def _report_radius_progress(kind: str) -> None:
        """把监听循环 / 配置循环进度写入自愈监控（kind 为 auth / acct 时对应其监听循环）。"""
        component = f"{kind}-loop" if kind in ("auth", "acct") else kind
        self_heal.touch(component)

    try:
        auth_server, acct_server = _create_server_pair(
            host,
            auth_port,
            acct_port,
            stats=stats,
            limiter=limiter,
            dedup=dedup,
            progress_callback=_report_radius_progress,
        )
    except OSError as exc:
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
    state_lock = threading.Lock()
    runtime_state: dict[str, Any] = {
        "host": host,
        "auth_port": auth_port,
        "acct_port": acct_port,
        "listen_config_hash": _listen_config_hash(host, auth_port, acct_port),
        "config_reloaded_at": None,
        "last_reload_error": "",
    }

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

    threads: list[threading.Thread] = []
    auth_thread: threading.Thread | None = None
    acct_thread: threading.Thread | None = None

    def _write_heartbeat_now() -> None:
        _write_heartbeat(
            instance_id=instance_id,
            started_at=started_at,
            stats=stats,
            limiter=limiter,
            state_lock=state_lock,
            runtime_state=runtime_state,
        )

    def _apply_reload(
        new_host: str, new_auth_port: int, new_acct_port: int
    ) -> None:
        """执行监听配置切换：优先并行绑定新端口，再停旧服务；失败保留原监听并记录错误。"""
        nonlocal auth_server, acct_server, auth_thread, acct_thread, threads
        old_host = str(runtime_state.get("host") or "")
        old_auth = int(runtime_state.get("auth_port") or 0)
        old_acct = int(runtime_state.get("acct_port") or 0)
        error_text = ""
        new_auth_srv: ThreadedRadiusUDPServer | None = None
        new_acct_srv: ThreadedRadiusUDPServer | None = None
        try:
            try:
                new_auth_srv, new_acct_srv = _create_server_pair(
                    new_host,
                    new_auth_port,
                    new_acct_port,
                    stats=stats,
                    limiter=limiter,
                    dedup=dedup,
                    progress_callback=_report_radius_progress,
                )
            except OSError as first_exc:
                # 新监听地址与旧监听地址端口重叠（如仅修改 bind_host）时先停旧服务再绑定
                if (new_auth_port, new_acct_port) != (old_auth, old_acct):
                    error_text = f"热重载绑定 {new_host}:{new_auth_port}/{new_acct_port} 失败：{first_exc}"
                    raise
                logger.info(
                    "RADIUS 监听地址变更需先停止旧监听 %s:%s/%s 再重新绑定",
                    old_host,
                    old_auth,
                    old_acct,
                )
                _stop_server_pair(auth_server, acct_server, threads)
                auth_server = None
                acct_server = None
                auth_thread = None
                acct_thread = None
                threads = []
                try:
                    new_auth_srv, new_acct_srv = _create_server_pair(
                        new_host,
                        new_auth_port,
                        new_acct_port,
                        stats=stats,
                        limiter=limiter,
                        dedup=dedup,
                        progress_callback=_report_radius_progress,
                    )
                except OSError as second_exc:
                    # 新配置仍不可用：尝试恢复旧监听，避免服务长期失去监听端口
                    error_text = (
                        f"热重载绑定 {new_host}:{new_auth_port}/{new_acct_port} 失败："
                        f"{second_exc}；已尝试恢复原监听 {old_host}:{old_auth}/{old_acct}"
                    )
                    try:
                        old_auth_srv, old_acct_srv = _create_server_pair(
                            old_host,
                            old_auth,
                            old_acct,
                            stats=stats,
                            limiter=limiter,
                            dedup=dedup,
                            progress_callback=_report_radius_progress,
                        )
                    except OSError as restore_exc:
                        error_text += f"；恢复原监听失败：{restore_exc}"
                        logger.error("%s", error_text)
                        with state_lock:
                            runtime_state["last_reload_error"] = error_text
                        _write_heartbeat_now()
                        return
                    auth_server, acct_server = old_auth_srv, old_acct_srv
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
                    auth_thread.start()
                    acct_thread.start()
                    threads = [auth_thread, acct_thread]
                    logger.error("%s", error_text)
                    with state_lock:
                        runtime_state["last_reload_error"] = error_text
                    _write_heartbeat_now()
                    return

            # 新监听已绑定，再异步线程服务并停止旧监听
            new_threads = _start_server_threads(new_auth_srv, new_acct_srv)
            old_auth_srv, old_acct_srv, old_threads = (
                auth_server,
                acct_server,
                threads,
            )
            auth_server, acct_server = new_auth_srv, new_acct_srv
            auth_thread, acct_thread = new_threads[0], new_threads[1]
            threads = new_threads
            _stop_server_pair(old_auth_srv, old_acct_srv, old_threads)
            with state_lock:
                runtime_state.update(
                    {
                        "host": new_host,
                        "auth_port": new_auth_port,
                        "acct_port": new_acct_port,
                        "listen_config_hash": _listen_config_hash(
                            new_host, new_auth_port, new_acct_port
                        ),
                        "config_reloaded_at": utcnow(),
                        "last_reload_error": "",
                    }
                )
            _write_heartbeat_now()
            logger.info(
                "RADIUS 监听配置热重载成功：认证 UDP %s:%s，计费 UDP %s:%s",
                new_host,
                new_auth_port,
                new_host,
                new_acct_port,
            )
        except Exception as exc:  # noqa: BLE001 - 热重载失败保留旧监听并写回错误
            if not error_text:
                error_text = f"热重载监听配置失败：{exc}"
            logger.exception("RADIUS 监听配置热重载失败，保留原监听")
            with state_lock:
                runtime_state["last_reload_error"] = error_text
            _write_heartbeat_now()

    try:
        _write_heartbeat_now()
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
        threads = [auth_thread, acct_thread]
        heartbeat_thread = threading.Thread(
            target=_heartbeat_loop,
            kwargs={
                "stop_event": stop_event,
                "instance_id": instance_id,
                "started_at": started_at,
                "stats": stats,
                "limiter": limiter,
                "state_lock": state_lock,
                "runtime_state": runtime_state,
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
        # 启动监听线程前先登记初始有效工作时间：若线程启动后在首次 service_actions 前就卡死，
        # 仍会在超时后被自愈判定；随后由各监听循环每轮推进自行刷新
        self_heal.touch("auth-loop")
        self_heal.touch("acct-loop")
        self_heal.touch("config-loop")
        auth_thread.start()
        acct_thread.start()
        heartbeat_thread.start()
        probe_thread.start()
        logger.info(
            "RADIUS 服务已启动：认证 UDP %s:%s，计费 UDP %s:%s",
            host,
            auth_port,
            host,
            acct_port,
        )
        last_env_warning = ""
        while not stop_event.wait(CONFIG_RELOAD_CHECK_INTERVAL_SECONDS):
            try:
                desired = _read_listen_config(include_env=True)
                with state_lock:
                    applied = (
                        runtime_state["host"],
                        int(runtime_state["auth_port"]),
                        int(runtime_state["acct_port"]),
                    )
                if desired != applied:
                    _apply_reload(*desired)
                elif _has_listen_env_override():
                    # 环境变量固定监听参数时数据库修改无法生效，明确提示管理员
                    db_desired = _read_listen_config(include_env=False)
                    if db_desired != applied:
                        message = (
                            "检测到数据库监听配置已修改，但环境变量 RADIUS_BIND_HOST / "
                            "RADIUS_AUTH_PORT / RADIUS_ACCT_PORT 覆盖了监听参数，请移除环境变量后重启服务"
                        )
                        if message != last_env_warning:
                            last_env_warning = message
                            with state_lock:
                                runtime_state["last_reload_error"] = message
                            _write_heartbeat_now()
            except SystemExit:
                logger.exception("读取热重载监听配置失败，保留当前监听")
            except Exception:
                logger.exception("RADIUS 监听配置热重载检测异常")
            # 捕获配置读取 / 热重载异常后主循环仍在推进，刷新配置循环时间戳
            self_heal.touch("config-loop")
    except KeyboardInterrupt:
        pass
    finally:
        # 优雅关闭阶段先停止自愈监控，避免停机清理耗时超过阈值时被误判为卡死
        self_heal.stop()
        stop_event.set()
        _stop_server_pair(auth_server, acct_server, threads)
        # 等待在途请求处理完成，避免停机时直接关闭数据库会话
        if not limiter.wait_idle(timeout=5.0):
            logger.warning("RADIUS 停机时仍有在途请求未结束")
        # 刷新最终计数并清除在线心跳
        _write_heartbeat_now()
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
