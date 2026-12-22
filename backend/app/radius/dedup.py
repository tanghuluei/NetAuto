"""RADIUS UDP 重传去重缓存。

NAS 在 UDP 丢包或超时会重传相同报文；若重复执行认证 / 计费会重复写审计日志、
重复维护计费会话，甚至导致外部 RADIUS 重复计费。本模块按「类型 + 来源地址 + 原始报文」
缓存短时间内的成功响应；并发到达的重复报文合并等待首个请求处理结果后直接回放。
"""

from __future__ import annotations

import hashlib
import threading
import time
from collections import OrderedDict
from typing import Callable


class RequestDedupCache:
    """带 TTL 与最大条目数的线程安全响应缓存，并合并并发在途的重复请求。"""

    def __init__(self, ttl_seconds: float = 5.0, max_entries: int = 4096) -> None:
        self.ttl_seconds = max(0.5, float(ttl_seconds))
        self.max_entries = max(64, int(max_entries))
        self._lock = threading.Lock()
        self._entries: "OrderedDict[str, tuple[float, bytes | None]]" = OrderedDict()
        self._inflight: dict[str, threading.Event] = {}
        self._inflight_started: dict[str, float] = {}

    @staticmethod
    def make_key(kind: str, source_ip: str, payload: bytes) -> str:
        """生成去重键：同一来源、同一类型、同一原始报文视为 NAS 重传。"""
        digest = hashlib.sha256(payload).hexdigest()
        return f"{kind}:{source_ip}:{digest}"

    def _purge_locked(self, now: float) -> None:
        expired = [
            key
            for key, (expires_at, _response) in self._entries.items()
            if expires_at <= now
        ]
        for key in expired:
            self._entries.pop(key, None)
        # 清理异常遗留的在途占位（例如处理线程被强杀）
        stale = [
            key
            for key, started in self._inflight_started.items()
            if now - started > max(self.ttl_seconds * 2, 10.0)
        ]
        for key in stale:
            self._inflight_started.pop(key, None)
            event = self._inflight.pop(key, None)
            if event is not None:
                event.set()

    def _store_locked(self, key: str, response: bytes | None, expires_at: float) -> None:
        self._entries[key] = (expires_at, response)
        self._entries.move_to_end(key)
        while len(self._entries) > self.max_entries:
            self._entries.popitem(last=False)

    def get_cached(self, key: str) -> tuple[bool, bytes | None]:
        """查询缓存，返回 (是否命中, 响应字节)；命中无响应（None）也视为已处理。"""
        now = time.monotonic()
        with self._lock:
            self._purge_locked(now)
            entry = self._entries.get(key)
            if entry is not None and entry[0] > now:
                self._entries.move_to_end(key)
                return True, entry[1]
            return False, None

    def get_or_process(
        self,
        key: str,
        factory: Callable[[], bytes | None],
        *,
        wait_timeout: float = 8.0,
    ) -> tuple[bytes | None, bool]:
        """返回 (响应, 是否来自缓存)。

        并发重复请求等待首个请求结果，避免重复认证 / 重复计费；等待超时后不抢占
        首个请求的在途占位，而是独立处理一次并返回，保证响应及时。
        """
        deadline = time.monotonic() + max(0.1, wait_timeout)
        while True:
            now = time.monotonic()
            with self._lock:
                self._purge_locked(now)
                entry = self._entries.get(key)
                if entry is not None and entry[0] > now:
                    self._entries.move_to_end(key)
                    return entry[1], True
                event = self._inflight.get(key)
                if event is None:
                    event = threading.Event()
                    self._inflight[key] = event
                    self._inflight_started[key] = now
                    leader = True
                    break
                leader = False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                # 等待超时：不触动首个请求的在途占位，降级为独立处理保证响应及时
                return factory(), False
            event.wait(remaining)
            # 被唤醒后回到循环顶部检查缓存 / 是否为下一任领队

        try:
            response = factory()
            with self._lock:
                self._store_locked(key, response, time.monotonic() + self.ttl_seconds)
            return response, False
        finally:
            with self._lock:
                current = self._inflight.get(key)
                if current is event:
                    self._inflight.pop(key, None)
                    self._inflight_started.pop(key, None)
                    event.set()

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            for event in self._inflight.values():
                event.set()
            self._inflight.clear()
            self._inflight_started.clear()

    @property
    def size(self) -> int:
        with self._lock:
            return len(self._entries)
