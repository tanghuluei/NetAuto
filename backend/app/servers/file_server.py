"""独立 FTP / TFTP 文件服务器进程入口（python -m app.servers.file_server）。

- FTP 使用 pyftpdlib，强制账号密码登录，禁止匿名访问；
- TFTP 使用自研 UDP 实现（RFC 1350，兼容 blksize / timeout / tsize 选项）；
- FTP 与 TFTP 共用「服务器配置 → 文件服务器」中的共享根目录，支持上传、下载与覆盖；
- 作为独立进程运行，每秒轮询数据库配置并按变化自动重启对应服务，定期写入运行心跳；
- 监听地址 / 端口可由环境变量覆盖（FILE_SERVER_BIND_HOST / FTP_PORT /
  FTP_PASSIVE_PORTS / TFTP_PORT），便于容器端口映射。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import signal
import socket
import struct
import threading
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.crypto import decrypt_value
from app.core.db import SessionLocal, init_db
from app.core.log_setup import setup_logging
from app.core.runtime_status import remove_service_status, write_service_status
from app.models import FileServerRuntimeState, SystemSetting
from app.models.base import utcnow

logger = logging.getLogger(__name__)

ROOT_DIR_KEY = "server_config.file_server.root_dir"
FTP_ENABLED_KEY = "server_config.file_server.ftp_enabled"
FTP_PORT_KEY = "server_config.file_server.ftp_port"
FTP_USERNAME_KEY = "server_config.file_server.ftp_username"
FTP_PASSWORD_KEY = "server_config.file_server.ftp_password"
FTP_PASSIVE_PORTS_KEY = "server_config.file_server.ftp_passive_ports"
TFTP_ENABLED_KEY = "server_config.file_server.tftp_enabled"
TFTP_PORT_KEY = "server_config.file_server.tftp_port"

# 心跳刷新间隔（秒），管理页面超过 RUNTIME_ONLINE_SECONDS 未收到心跳视为离线
HEARTBEAT_INTERVAL_SECONDS = 10
RUNTIME_ONLINE_SECONDS = 45
# 配置轮询间隔（秒）与保存接口等待进程应用配置的最长时间（秒）
CONFIG_POLL_INTERVAL_SECONDS = 1.0
CONFIG_APPLY_WAIT_SECONDS = 3.5

FTP_DEFAULT_PASSIVE_PORTS = "30000-30100"
# FTP 默认账号密码为 ftp/ftp（与 settings_service 中的配置定义保持一致）
FTP_DEFAULT_USERNAME = "ftp"
FTP_DEFAULT_PASSWORD = "ftp"
TFTP_DEFAULT_BLKSIZE = 512
TFTP_MIN_BLKSIZE = 8
TFTP_MAX_BLKSIZE = 65464
TFTP_DEFAULT_TIMEOUT = 3
TFTP_MIN_TIMEOUT = 1
# 单块等待超时上限收敛为 60 秒，避免客户端协商 255 秒导致线程长期占用
TFTP_MAX_TIMEOUT = 60
TFTP_MAX_RETRIES = 5
TFTP_MAX_TRANSFERS = 32
# 单次 TFTP 会话最长持续时间（秒），防止异常客户端长期占用传输线程
TFTP_SESSION_MAX_SECONDS = 600
# 最终块 ACK 发出后短暂等待重传，避免 ACK 丢失导致客户端超时
TFTP_FINAL_ACK_GRACE_SECONDS = 1.0

_OP_RRQ = 1
_OP_WRQ = 2
_OP_DATA = 3
_OP_ACK = 4
_OP_ERROR = 5
_OP_OACK = 6

_ERR_UNDEFINED = 0
_ERR_NOT_FOUND = 1
_ERR_ACCESS = 2
_ERR_DISK_FULL = 3
_ERR_ILLEGAL_OP = 4
_ERR_UNKNOWN_TID = 5

# 仅开放目录浏览/切换、下载与上传覆盖；禁止删除、重命名、建目录、改权限与改时间
_FTP_PERMISSIONS = "elrw"


@dataclass
class FileServerConfig:
    """从「服务器配置 → 文件服务器」读取后的 FTP/TFTP 运行配置。"""

    root_dir: str
    ftp_enabled: bool
    ftp_port: int
    ftp_username: str
    ftp_password: str
    ftp_password_error: str
    ftp_passive_ports: str
    tftp_enabled: bool
    tftp_port: int
    # 监听地址默认 0.0.0.0，Docker / 排查时可由环境变量覆盖
    bind_host: str = "0.0.0.0"


def _setting_default(key: str, fallback: Any) -> Any:
    """复用文件服务器配置定义中的默认值，避免默认值多处维护。"""
    try:
        from app.services.settings_service import DEFINITION_BY_KEY

        definition = DEFINITION_BY_KEY.get(key)
        if definition is not None:
            return definition.get("default", fallback)
    except Exception:
        pass
    return fallback


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _as_int(value: Any, fallback: int) -> int:
    if isinstance(value, bool):
        return fallback
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback


def parse_port_range(raw: Any) -> tuple[int, int]:
    """解析 FTP 被动端口范围：单个端口或 起始-结束。"""
    text = str(raw or "").strip()
    match = re.fullmatch(r"(\d+)\s*(?:-\s*(\d+))?", text)
    if not match:
        raise ValueError("FTP 被动端口范围格式应为 起始-结束 或单个端口")
    start = int(match.group(1))
    end = int(match.group(2) or start)
    if start < 1 or end > 65535 or start > end:
        raise ValueError("FTP 被动端口范围必须在 1~65535 之间，且起始端口不能大于结束端口")
    return start, end


def resolve_root_dir(raw_dir: Any) -> Path:
    """共享根目录：相对路径基于 DATA_DIR，也支持绝对路径；不存在时自动创建。"""
    text = str(raw_dir or "").strip()
    if not text:
        raise ValueError("共享根目录不能为空")
    path = Path(text).expanduser()
    if not path.is_absolute():
        path = get_settings().data_path / path
    path = path.resolve()
    if path.exists() and not path.is_dir():
        raise ValueError("共享根目录指向的是文件，请填写目录路径")
    path.mkdir(parents=True, exist_ok=True)
    return path


def load_file_server_config(db: Session | None = None) -> FileServerConfig:
    """读取数据库中的 FTP/TFTP 配置；数据库未写入时使用默认值。"""
    own_session = db is None
    session = db or SessionLocal()
    try:
        rows = (
            session.query(SystemSetting)
            .filter(
                SystemSetting.key.like(
                    r"server\_config.file\_server.%", escape="\\"
                )
            )
            .all()
        )
        stored = {row.key: row.value for row in rows}
    finally:
        if own_session:
            session.close()

    def value(key: str, fallback: Any) -> Any:
        if key in stored and stored[key] is not None:
            return stored[key]
        return _setting_default(key, fallback)

    encrypted_password = stored.get(FTP_PASSWORD_KEY) or ""
    ftp_password = ""
    ftp_password_error = ""
    if encrypted_password:
        try:
            ftp_password = decrypt_value(str(encrypted_password))
        except Exception:
            # 密钥变更或历史脏数据时不让整个配置读取失败，状态接口提示重新填写密码
            ftp_password_error = "FTP 密码解密失败，请在「服务器配置 → 文件服务器」中重新填写 FTP 密码"
    else:
        # 未单独保存密码时使用默认密码 ftp，保证首次启用即可用 ftp/ftp 登录
        ftp_password = str(_setting_default(FTP_PASSWORD_KEY, FTP_DEFAULT_PASSWORD) or FTP_DEFAULT_PASSWORD)

    return FileServerConfig(
        root_dir=str(value(ROOT_DIR_KEY, "file_server")),
        ftp_enabled=_as_bool(value(FTP_ENABLED_KEY, True)),
        ftp_port=_as_int(value(FTP_PORT_KEY, 21), 21),
        ftp_username=str(value(FTP_USERNAME_KEY, FTP_DEFAULT_USERNAME)),
        ftp_password=ftp_password,
        ftp_password_error=ftp_password_error,
        ftp_passive_ports=str(
            value(FTP_PASSIVE_PORTS_KEY, FTP_DEFAULT_PASSIVE_PORTS)
        ),
        tftp_enabled=_as_bool(value(TFTP_ENABLED_KEY, True)),
        tftp_port=_as_int(value(TFTP_PORT_KEY, 69), 69),
    )


def file_server_config_hash(config: FileServerConfig) -> str:
    """计算配置摘要，供独立进程判断是否需要重启服务及保存接口等待应用结果。"""
    payload = {
        "root_dir": config.root_dir,
        "ftp_enabled": bool(config.ftp_enabled),
        "ftp_port": int(config.ftp_port),
        "ftp_username": config.ftp_username,
        "ftp_password": config.ftp_password,
        "ftp_password_error": config.ftp_password_error,
        "ftp_passive_ports": config.ftp_passive_ports,
        "tftp_enabled": bool(config.tftp_enabled),
        "tftp_port": int(config.tftp_port),
    }
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _env_override_int(name: str, fallback: int) -> int:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return fallback
    try:
        return int(str(raw).strip())
    except ValueError:
        logger.warning("环境变量 %s=%r 不是有效端口，沿用配置文件端口 %s", name, raw, fallback)
        return fallback


def apply_file_server_env_overrides(config: FileServerConfig) -> FileServerConfig:
    """环境变量只覆盖监听地址 / 端口范围，配置开关与其他项仍以数据库为准。"""
    bind_host = str(os.getenv("FILE_SERVER_BIND_HOST") or "0.0.0.0").strip() or "0.0.0.0"
    passive_ports = str(os.getenv("FTP_PASSIVE_PORTS") or "").strip()
    return replace(
        config,
        bind_host=bind_host,
        ftp_port=_env_override_int("FTP_PORT", int(config.ftp_port)),
        ftp_passive_ports=passive_ports or config.ftp_passive_ports,
        tftp_port=_env_override_int("TFTP_PORT", int(config.tftp_port)),
    )


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


class FtpServerRuntime:
    """pyftpdlib 后台线程运行包装。"""

    def __init__(
        self,
        root: Path,
        port: int,
        username: str,
        password: str,
        passive_start: int,
        passive_end: int,
        bind_host: str = "0.0.0.0",
    ) -> None:
        try:
            from pyftpdlib.authorizers import DummyAuthorizer
            from pyftpdlib.handlers import FTPHandler
            from pyftpdlib.servers import ThreadedFTPServer
        except ImportError as exc:
            raise RuntimeError(
                "未安装 pyftpdlib，请先安装 backend/requirements.txt 中的依赖"
            ) from exc

        authorizer = DummyAuthorizer()
        authorizer.add_user(username, password, str(root.resolve()), perm=_FTP_PERMISSIONS)

        # 每个服务使用独立 Handler 子类，避免修改 pyftpdlib 全局类属性影响其他实例
        class _NetAutoFTPHandler(FTPHandler):
            pass

        _NetAutoFTPHandler.authorizer = authorizer
        _NetAutoFTPHandler.banner = "NetAuto FTP server ready."
        _NetAutoFTPHandler.passive_ports = range(passive_start, passive_end + 1)

        server = ThreadedFTPServer((bind_host, port), _NetAutoFTPHandler)
        server.max_cons = 256
        server.max_cons_per_ip = 64
        self.server = server
        self.port = port
        self._thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"timeout": 0.2, "handle_exit": False},
            name=f"netauto-ftp-{port}",
            daemon=True,
        )

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        try:
            self.server.close_all()
        except Exception:
            logger.debug("关闭 FTP 服务时出现异常", exc_info=True)
        self._thread.join(timeout=5)


def _pack_error(code: int, message: str) -> bytes:
    return struct.pack("!HH", _OP_ERROR, code) + message.encode("utf-8") + b"\x00"


def _pack_ack(block: int) -> bytes:
    return struct.pack("!HH", _OP_ACK, block & 0xFFFF)


def _pack_data(block: int, payload: bytes) -> bytes:
    return struct.pack("!HH", _OP_DATA, block & 0xFFFF) + payload


def _pack_oack(options: list[tuple[str, str]]) -> bytes:
    body = b"".join(
        key.encode("ascii") + b"\x00" + value.encode("ascii") + b"\x00"
        for key, value in options
    )
    return struct.pack("!H", _OP_OACK) + body


def _parse_tftp_request(
    payload: bytes,
) -> tuple[int, str, str, dict[str, str]]:
    """解析 RRQ / WRQ：操作码 + 文件名\0 + 模式\0 + 可选选项键值对。"""
    if len(payload) < 4:
        raise ValueError("TFTP 请求长度不合法")
    opcode = struct.unpack("!H", payload[:2])[0]
    parts = payload[2:].split(b"\x00")
    if len(parts) < 2:
        raise ValueError("TFTP 请求缺少文件名或模式")
    filename = parts[0].decode("utf-8", errors="replace")
    mode = parts[1].decode("ascii", errors="ignore").strip().lower()
    raw_options = parts[2:]
    if raw_options and raw_options[-1] == b"":
        raw_options = raw_options[:-1]
    if len(raw_options) % 2 != 0:
        raise ValueError("TFTP 选项键值对不完整")
    options: dict[str, str] = {}
    for index in range(0, len(raw_options), 2):
        key = raw_options[index].decode("ascii", errors="ignore").strip().lower()
        val = raw_options[index + 1].decode("ascii", errors="ignore").strip()
        if key:
            options[key] = val
    return opcode, filename, mode, options


def _resolve_tftp_path(root: Path, raw_name: str) -> Path:
    """把 TFTP 文件名安全映射到共享根目录内，拒绝绝对路径与目录穿越。"""
    name = (raw_name or "").replace("\\", "/").strip()
    if not name or name.startswith("/") or re.match(r"^[A-Za-z]:", name):
        raise PermissionError("非法文件名")
    parts: list[str] = []
    for part in name.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise PermissionError("文件名不能包含上级目录")
        parts.append(part)
    if not parts:
        raise PermissionError("非法文件名")
    # root 与候选路径都先 resolve，兼容 Windows 8.3 短路径与符号链接
    resolved_root = root.resolve()
    candidate = resolved_root.joinpath(*parts).resolve()
    try:
        candidate.relative_to(resolved_root)
    except ValueError as exc:
        # 解析符号链接后仍必须位于共享根目录内
        raise PermissionError("文件不在共享根目录内") from exc
    if candidate == resolved_root:
        raise PermissionError("非法文件名")
    return candidate


def _negotiate_tftp_options(
    options: dict[str, str], *, is_read: bool, file_size: int | None
) -> tuple[list[tuple[str, str]], int, int]:
    """协商 TFTP 选项，返回 (OACK 选项列表, 块大小, 超时秒数)。"""
    accepted: list[tuple[str, str]] = []
    blksize = TFTP_DEFAULT_BLKSIZE
    timeout = TFTP_DEFAULT_TIMEOUT
    for key, raw_value in options.items():
        if key == "blksize":
            try:
                value = int(raw_value)
            except (TypeError, ValueError):
                continue
            if TFTP_MIN_BLKSIZE <= value <= TFTP_MAX_BLKSIZE:
                blksize = value
                accepted.append(("blksize", str(value)))
        elif key == "timeout":
            try:
                value = int(raw_value)
            except (TypeError, ValueError):
                continue
            if TFTP_MIN_TIMEOUT <= value <= TFTP_MAX_TIMEOUT:
                timeout = value
                accepted.append(("timeout", str(value)))
        elif key == "tsize":
            try:
                value = int(raw_value)
            except (TypeError, ValueError):
                continue
            if is_read:
                # 读请求的 tsize 通常为 0，服务端返回文件实际大小
                if value >= 0 and file_size is not None:
                    accepted.append(("tsize", str(file_size)))
            elif value >= 0:
                # 写请求由客户端声明文件大小，服务端按 RFC 2349 原样确认
                accepted.append(("tsize", str(value)))
    return accepted, blksize, timeout


class TftpServerRuntime:
    """轻量 TFTP UDP 服务，每个传输使用独立端口与线程。"""

    def __init__(self, root: Path, port: int, bind_host: str = "0.0.0.0") -> None:
        self.root = root.resolve()
        self.port = port
        self._address_family = socket.AF_INET6 if ":" in bind_host else socket.AF_INET
        self._stop_event = threading.Event()
        self._semaphore = threading.BoundedSemaphore(TFTP_MAX_TRANSFERS)
        self._threads_lock = threading.Lock()
        self._threads: set[threading.Thread] = set()
        # 同一目标路径的写入串行化，避免两个上传并发 os.replace 互相覆盖
        self._path_locks_guard = threading.Lock()
        self._path_locks: dict[str, threading.Lock] = {}
        self._cleanup_stale_parts()

        listener = socket.socket(self._address_family, socket.SOCK_DGRAM)
        try:
            listener.bind((bind_host, port))
        except Exception:
            listener.close()
            raise
        # 较短的接收超时便于停机时及时退出
        listener.settimeout(0.5)
        self._listener = listener
        self._thread = threading.Thread(
            target=self._serve,
            name=f"netauto-tftp-{port}",
            daemon=True,
        )

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        try:
            self._listener.close()
        except OSError:
            pass
        self._thread.join(timeout=3)
        with self._threads_lock:
            workers = list(self._threads)
        for worker in workers:
            worker.join(timeout=0.5)

    def _serve(self) -> None:
        while not self._stop_event.is_set():
            try:
                payload, client = self._listener.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError:
                if self._stop_event.is_set():
                    break
                logger.exception("TFTP 监听套接字异常")
                break
            if len(payload) < 2:
                continue
            opcode = struct.unpack("!H", payload[:2])[0]
            if opcode not in (_OP_RRQ, _OP_WRQ):
                self._send_error(self._listener, client, _ERR_ILLEGAL_OP, "非法 TFTP 操作")
                continue
            if not self._semaphore.acquire(blocking=False):
                self._send_error(self._listener, client, _ERR_UNDEFINED, "服务器繁忙，请稍后重试")
                continue
            try:
                worker = threading.Thread(
                    target=self._run_session,
                    args=(payload, client),
                    name=f"netauto-tftp-session-{client[0]}:{client[1]}",
                    daemon=True,
                )
                with self._threads_lock:
                    self._threads.add(worker)
                worker.start()
            except Exception:
                self._semaphore.release()
                logger.exception("创建 TFTP 传输线程失败")

    def _cleanup_stale_parts(self) -> None:
        """启动时清理异常退出遗留的 TFTP 临时分片文件。"""
        try:
            for part in self.root.rglob(".netauto-tftp-*.part"):
                try:
                    if part.is_file():
                        part.unlink()
                except OSError:
                    continue
        except OSError:
            logger.debug("清理 TFTP 临时文件失败", exc_info=True)

    def _path_lock(self, path: Path) -> threading.Lock:
        key = str(path)
        with self._path_locks_guard:
            lock = self._path_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._path_locks[key] = lock
            return lock

    def _run_session(self, payload: bytes, client: tuple[str, int]) -> None:
        session_sock = socket.socket(self._address_family, socket.SOCK_DGRAM)
        try:
            session_sock.bind(("::" if self._address_family == socket.AF_INET6 else "0.0.0.0", 0))
            deadline = time.monotonic() + TFTP_SESSION_MAX_SECONDS
            self._process_request(session_sock, payload, client, deadline)
        except Exception:
            logger.exception("TFTP 传输异常: client=%s:%s", client[0], client[1])
        finally:
            try:
                session_sock.close()
            except OSError:
                pass
            self._semaphore.release()
            with self._threads_lock:
                self._threads.discard(threading.current_thread())

    def _process_request(
        self,
        session_sock: socket.socket,
        payload: bytes,
        client: tuple[str, int],
        deadline: float,
    ) -> None:
        try:
            opcode, filename, mode, options = _parse_tftp_request(payload)
        except ValueError as exc:
            self._send_error(session_sock, client, _ERR_ILLEGAL_OP, str(exc))
            return
        if mode not in ("octet", "netascii"):
            self._send_error(session_sock, client, _ERR_ILLEGAL_OP, "不支持的传输模式")
            return
        if opcode == _OP_RRQ:
            self._handle_read(session_sock, client, filename, options, deadline)
        elif opcode == _OP_WRQ:
            self._handle_write(session_sock, client, filename, options, deadline)

    def _handle_read(
        self,
        session_sock: socket.socket,
        client: tuple[str, int],
        filename: str,
        options: dict[str, str],
        deadline: float,
    ) -> None:
        try:
            path = _resolve_tftp_path(self.root, filename)
        except PermissionError as exc:
            self._send_error(session_sock, client, _ERR_ACCESS, str(exc))
            return
        if not path.is_file():
            self._send_error(session_sock, client, _ERR_NOT_FOUND, "文件不存在")
            return
        try:
            file_size = path.stat().st_size
        except OSError:
            self._send_error(session_sock, client, _ERR_NOT_FOUND, "文件不存在")
            return

        accepted, blksize, timeout = _negotiate_tftp_options(
            options, is_read=True, file_size=file_size
        )
        with path.open("rb") as handle:
            if accepted:
                if not self._send_and_wait_ack(
                    session_sock, client, _pack_oack(accepted), 0, timeout, deadline
                ):
                    logger.warning("TFTP 下载协商失败: file=%s client=%s", filename, client[0])
                    return
            block = 1
            sent_bytes = 0
            while not self._stop_event.is_set() and time.monotonic() < deadline:
                chunk = handle.read(blksize)
                if not self._send_and_wait_ack(
                    session_sock,
                    client,
                    _pack_data(block, chunk),
                    block,
                    timeout,
                    deadline,
                ):
                    logger.warning("TFTP 下载中断: file=%s client=%s", filename, client[0])
                    return
                sent_bytes += len(chunk)
                if len(chunk) < blksize:
                    break
                block = (block + 1) & 0xFFFF
        logger.info(
            "TFTP 下载完成: file=%s client=%s bytes=%s",
            filename,
            client[0],
            sent_bytes,
        )

    def _handle_write(
        self,
        session_sock: socket.socket,
        client: tuple[str, int],
        filename: str,
        options: dict[str, str],
        deadline: float,
    ) -> None:
        try:
            path = _resolve_tftp_path(self.root, filename)
        except PermissionError as exc:
            self._send_error(session_sock, client, _ERR_ACCESS, str(exc))
            return
        if path.exists() and path.is_dir():
            self._send_error(session_sock, client, _ERR_ACCESS, "目标路径是目录")
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            self._send_error(session_sock, client, _ERR_ACCESS, "无法创建目标目录")
            return

        accepted, blksize, timeout = _negotiate_tftp_options(
            options, is_read=False, file_size=None
        )
        temp_path = path.parent / f".netauto-tftp-{uuid4().hex}.part"
        # 同一目标路径同时只允许一个上传在最终替换阶段落盘，避免并发上传互相覆盖
        with self._path_lock(path):
            handle = None
            replaced = False
            try:
                handle = temp_path.open("wb")
                if accepted:
                    last_response = _pack_oack(accepted)
                    if not self._send_and_wait_ack(
                        session_sock, client, last_response, 0, timeout, deadline
                    ):
                        logger.warning("TFTP 上传协商失败: file=%s client=%s", filename, client[0])
                        return
                else:
                    last_response = _pack_ack(0)
                    if not self._sendto(session_sock, last_response, client):
                        return

                expected_block = 1
                retries = 0
                received_bytes = 0
                while not self._stop_event.is_set() and time.monotonic() < deadline:
                    incoming, state = self._recv_from_client(session_sock, client, timeout)
                    if state == "stopped":
                        return
                    if state == "error":
                        return
                    if state == "timeout":
                        retries += 1
                        if retries > TFTP_MAX_RETRIES:
                            logger.warning("TFTP 上传超时: file=%s client=%s", filename, client[0])
                            return
                        if not self._sendto(session_sock, last_response, client):
                            return
                        continue
                    if len(incoming) < 4:
                        continue
                    incoming_opcode = struct.unpack("!H", incoming[:2])[0]
                    if incoming_opcode == _OP_ERROR:
                        logger.info("TFTP 客户端取消上传: file=%s client=%s", filename, client[0])
                        return
                    if incoming_opcode != _OP_DATA:
                        continue
                    block = struct.unpack("!H", incoming[2:4])[0]
                    chunk = incoming[4:]
                    if block == expected_block:
                        handle.write(chunk)
                        received_bytes += len(chunk)
                        ack = _pack_ack(block)
                        if len(chunk) < blksize:
                            # 写入临时文件完成后原子替换，避免失败时破坏原文件
                            handle.close()
                            handle = None
                            os.replace(temp_path, path)
                            replaced = True
                            self._sendto(session_sock, ack, client)
                            self._wait_final_duplicate(
                                session_sock, client, block, ack, timeout
                            )
                            logger.info(
                                "TFTP 上传完成: file=%s client=%s bytes=%s",
                                filename,
                                client[0],
                                received_bytes,
                            )
                            return
                        expected_block = (expected_block + 1) & 0xFFFF
                        last_response = ack
                        retries = 0
                        if not self._sendto(session_sock, last_response, client):
                            return
                    elif block == ((expected_block - 1) & 0xFFFF):
                        # 客户端未收到上一次 ACK 而重传上一块，只补发 ACK，不重复写入
                        self._sendto(session_sock, _pack_ack(block), client)
                        retries = 0
            except OSError:
                logger.exception("TFTP 写入异常: file=%s", filename)
                self._send_error(session_sock, client, _ERR_DISK_FULL, "写入文件失败")
            finally:
                if handle is not None:
                    try:
                        handle.close()
                    except OSError:
                        pass
                if not replaced and temp_path.exists():
                    try:
                        temp_path.unlink()
                    except OSError:
                        pass

    def _wait_final_duplicate(
        self,
        session_sock: socket.socket,
        client: tuple[str, int],
        final_block: int,
        ack: bytes,
        timeout: int,
    ) -> None:
        """最终 ACK 发出后短暂等待重复的最终块并重发 ACK。"""
        deadline = time.monotonic() + min(TFTP_FINAL_ACK_GRACE_SECONDS, float(timeout))
        while not self._stop_event.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            incoming, state = self._recv_from_client(session_sock, client, remaining)
            if state != "ok":
                return
            if len(incoming) < 4:
                continue
            opcode = struct.unpack("!H", incoming[:2])[0]
            if opcode == _OP_ERROR:
                return
            if opcode == _OP_DATA:
                block = struct.unpack("!H", incoming[2:4])[0]
                if block == final_block:
                    self._sendto(session_sock, ack, client)

    def _recv_from_client(
        self,
        session_sock: socket.socket,
        client: tuple[str, int],
        timeout: float,
    ) -> tuple[bytes | None, str]:
        deadline = time.monotonic() + max(float(timeout), 0.0)
        while not self._stop_event.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None, "timeout"
            session_sock.settimeout(min(remaining, 0.5))
            try:
                payload, addr = session_sock.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError:
                if self._stop_event.is_set():
                    return None, "stopped"
                return None, "error"
            if addr[0] != client[0] or addr[1] != client[1]:
                continue
            return payload, "ok"
        return None, "stopped"

    def _send_and_wait_ack(
        self,
        session_sock: socket.socket,
        client: tuple[str, int],
        packet: bytes,
        expected_block: int,
        timeout: int,
        session_deadline: float | None = None,
    ) -> bool:
        """发送 OACK / DATA 并在超时后重传，直到收到期望块号的 ACK。"""
        for _ in range(TFTP_MAX_RETRIES + 1):
            if session_deadline is not None and time.monotonic() >= session_deadline:
                return False
            if not self._sendto(session_sock, packet, client):
                return False
            while not self._stop_event.is_set():
                effective_timeout = timeout
                if session_deadline is not None:
                    remaining = session_deadline - time.monotonic()
                    if remaining <= 0:
                        return False
                    effective_timeout = min(float(timeout), remaining)
                incoming, state = self._recv_from_client(session_sock, client, effective_timeout)
                if state == "stopped":
                    return False
                if state == "timeout":
                    break
                if state == "error":
                    return False
                if len(incoming) < 4:
                    continue
                opcode = struct.unpack("!H", incoming[:2])[0]
                if opcode == _OP_ERROR:
                    return False
                if opcode != _OP_ACK:
                    continue
                block = struct.unpack("!H", incoming[2:4])[0]
                if block == (expected_block & 0xFFFF):
                    return True
                # 重传的旧 ACK 或其他块忽略，继续等待当前块 ACK
        return False

    def _sendto(
        self, sock: socket.socket, packet: bytes, client: tuple[str, int]
    ) -> bool:
        try:
            sock.sendto(packet, client)
            return True
        except OSError:
            logger.debug("TFTP 发送数据失败: client=%s", client, exc_info=True)
            return False

    def _send_error(
        self,
        sock: socket.socket,
        client: tuple[str, int],
        code: int,
        message: str,
    ) -> None:
        self._sendto(sock, _pack_error(code, message), client)


class FileServerManager:
    """管理 FTP 与 TFTP 的运行状态；配置变化时按需重启对应服务。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._root_dir = ""
        self._ftp: FtpServerRuntime | None = None
        self._ftp_key: tuple[Any, ...] | None = None
        self._tftp: TftpServerRuntime | None = None
        self._tftp_key: tuple[Any, ...] | None = None
        self._ftp_status: dict[str, Any] = {
            "enabled": False,
            "running": False,
            "port": 21,
            "username": "",
            "passive_ports": FTP_DEFAULT_PASSIVE_PORTS,
            "error": "",
        }
        self._tftp_status: dict[str, Any] = {
            "enabled": False,
            "running": False,
            "port": 69,
            "error": "",
        }

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "root_dir": self._root_dir,
                "ftp": dict(self._ftp_status),
                "tftp": dict(self._tftp_status),
            }

    def apply(self, config: FileServerConfig) -> dict[str, Any]:
        with self._lock:
            root_path: Path | None = None
            root_error = ""
            try:
                root_path = resolve_root_dir(config.root_dir)
                self._root_dir = str(root_path)
            except Exception as exc:
                error_text = str(exc) or exc.__class__.__name__
                root_error = f"共享根目录不可用：{error_text}"
                self._root_dir = str(config.root_dir or "")
                logger.warning("共享根目录不可用: %s (%s)", config.root_dir, error_text)

            self._apply_ftp(config, root_path, root_error)
            self._apply_tftp(config, root_path, root_error)
            return self.get_status()

    def stop_all(self) -> None:
        with self._lock:
            self._stop_ftp()
            self._stop_tftp()
            self._ftp_status["running"] = False
            self._tftp_status["running"] = False

    def _stop_ftp(self) -> None:
        if self._ftp is not None:
            try:
                self._ftp.stop()
            except Exception:
                logger.exception("停止 FTP 服务失败")
            self._ftp = None
        self._ftp_key = None

    def _stop_tftp(self) -> None:
        if self._tftp is not None:
            try:
                self._tftp.stop()
            except Exception:
                logger.exception("停止 TFTP 服务失败")
            self._tftp = None
        self._tftp_key = None

    def _apply_ftp(
        self,
        config: FileServerConfig,
        root_path: Path | None,
        root_error: str,
    ) -> None:
        username = str(config.ftp_username or "").strip()
        status: dict[str, Any] = {
            "enabled": bool(config.ftp_enabled),
            "running": False,
            "port": config.ftp_port,
            "username": username,
            "passive_ports": config.ftp_passive_ports,
            "error": "",
        }
        if not config.ftp_enabled:
            self._stop_ftp()
            self._ftp_status = status
            return

        error = ""
        passive_range: tuple[int, int] | None = None
        if root_error:
            error = root_error
        elif not username:
            error = "FTP 账号不能为空"
        elif not config.ftp_password:
            error = config.ftp_password_error or "启用 FTP 前请先设置 FTP 密码"
        elif not (1 <= int(config.ftp_port) <= 65535):
            error = "FTP 端口必须在 1~65535 之间"
        else:
            try:
                passive_range = parse_port_range(config.ftp_passive_ports)
            except ValueError as exc:
                error = str(exc)

        if error:
            self._stop_ftp()
            status["error"] = error
            self._ftp_status = status
            return

        assert root_path is not None and passive_range is not None
        key = (
            str(root_path),
            config.bind_host,
            int(config.ftp_port),
            username,
            config.ftp_password,
            passive_range,
        )
        if self._ftp is not None and self._ftp_key == key:
            status["running"] = True
            self._ftp_status = status
            return

        self._stop_ftp()
        status["passive_ports"] = f"{passive_range[0]}-{passive_range[1]}"
        try:
            runtime = FtpServerRuntime(
                root=root_path,
                port=int(config.ftp_port),
                username=username,
                password=config.ftp_password,
                passive_start=passive_range[0],
                passive_end=passive_range[1],
                bind_host=config.bind_host,
            )
            runtime.start()
            self._ftp = runtime
            self._ftp_key = key
            status["running"] = True
            logger.info(
                "FTP 服务已启动: port=%s user=%s root=%s passive=%s-%s",
                config.ftp_port,
                username,
                root_path,
                passive_range[0],
                passive_range[1],
            )
        except Exception as exc:
            logger.exception("启动 FTP 服务失败")
            status["error"] = f"FTP 服务启动失败：{exc}"
        self._ftp_status = status

    def _apply_tftp(
        self,
        config: FileServerConfig,
        root_path: Path | None,
        root_error: str,
    ) -> None:
        status: dict[str, Any] = {
            "enabled": bool(config.tftp_enabled),
            "running": False,
            "port": config.tftp_port,
            "error": "",
        }
        if not config.tftp_enabled:
            self._stop_tftp()
            self._tftp_status = status
            return

        error = ""
        if root_error:
            error = root_error
        elif not (1 <= int(config.tftp_port) <= 65535):
            error = "TFTP 端口必须在 1~65535 之间"
        if error:
            self._stop_tftp()
            status["error"] = error
            self._tftp_status = status
            return

        assert root_path is not None
        key = (str(root_path), config.bind_host, int(config.tftp_port))
        if self._tftp is not None and self._tftp_key == key:
            status["running"] = True
            self._tftp_status = status
            return

        self._stop_tftp()
        try:
            runtime = TftpServerRuntime(
                root=root_path,
                port=int(config.tftp_port),
                bind_host=config.bind_host,
            )
            runtime.start()
            self._tftp = runtime
            self._tftp_key = key
            status["running"] = True
            logger.info(
                "TFTP 服务已启动: port=%s root=%s", config.tftp_port, root_path
            )
        except Exception as exc:
            logger.exception("启动 TFTP 服务失败")
            status["error"] = f"TFTP 服务启动失败：{exc}"
        self._tftp_status = status


# ==================== 运行时状态心跳 ====================
def update_file_server_runtime_state(
    db: Session,
    *,
    instance_id: str,
    hostname: str,
    pid: int,
    started_at: datetime | None,
    config_hash: str,
    status: dict[str, Any],
) -> None:
    """独立文件服务器进程定期写入心跳与 FTP/TFTP 运行状态。"""
    state = db.get(FileServerRuntimeState, 1)
    now = utcnow()
    if state is None:
        state = FileServerRuntimeState(id=1)
        db.add(state)
    ftp = status.get("ftp") if isinstance(status.get("ftp"), dict) else {}
    tftp = status.get("tftp") if isinstance(status.get("tftp"), dict) else {}
    state.instance_id = instance_id or ""
    state.hostname = hostname or ""
    state.pid = int(pid or 0)
    state.root_dir = str(status.get("root_dir") or "")
    state.ftp_enabled = bool(ftp.get("enabled"))
    state.ftp_running = bool(ftp.get("running"))
    state.ftp_port = int(ftp.get("port") or 0)
    state.ftp_username = str(ftp.get("username") or "")
    state.ftp_passive_ports = str(ftp.get("passive_ports") or "")
    state.ftp_error = str(ftp.get("error") or "")
    state.tftp_enabled = bool(tftp.get("enabled"))
    state.tftp_running = bool(tftp.get("running"))
    state.tftp_port = int(tftp.get("port") or 0)
    state.tftp_error = str(tftp.get("error") or "")
    state.config_hash = config_hash or ""
    state.started_at = started_at
    state.heartbeat_at = now
    state.updated_at = now
    db.commit()


def mark_file_server_runtime_stopped(db: Session, instance_id: str = "") -> None:
    """进程退出时清除在线心跳，避免管理页面误判服务仍在运行。"""
    state = db.get(FileServerRuntimeState, 1)
    if state is None:
        return
    if instance_id and state.instance_id and state.instance_id != instance_id:
        return
    state.ftp_running = False
    state.tftp_running = False
    state.heartbeat_at = None
    state.updated_at = utcnow()
    db.commit()


def get_file_server_status(db: Session | None = None) -> dict[str, Any]:
    """读取文件服务器进程心跳与运行状态，供管理页面展示。

    进程离线时返回数据库中的最新配置并标记 running=False，避免展示过期运行状态。
    """
    own_session = db is None
    session = db or SessionLocal()
    try:
        config = load_file_server_config(session)
        state = session.get(FileServerRuntimeState, 1)
    finally:
        if own_session:
            session.close()

    now = utcnow()
    heartbeat = _as_utc(state.heartbeat_at) if state is not None else None
    online = bool(
        heartbeat is not None and (now - heartbeat).total_seconds() <= RUNTIME_ONLINE_SECONDS
    )
    if online and state is not None:
        message = "文件服务器进程运行中"
        root_dir = state.root_dir or str(config.root_dir)
        ftp_status = {
            "enabled": bool(state.ftp_enabled),
            "running": bool(state.ftp_running),
            "port": int(state.ftp_port or config.ftp_port),
            "username": state.ftp_username or config.ftp_username,
            "passive_ports": state.ftp_passive_ports or config.ftp_passive_ports,
            "error": state.ftp_error or "",
        }
        tftp_status = {
            "enabled": bool(state.tftp_enabled),
            "running": bool(state.tftp_running),
            "port": int(state.tftp_port or config.tftp_port),
            "error": state.tftp_error or "",
        }
    else:
        if state is None:
            message = "未检测到文件服务器进程心跳，请确认独立文件服务器进程已启动"
        elif heartbeat is None:
            message = "文件服务器进程已停止（无有效心跳）"
        else:
            message = "文件服务器进程心跳超时，请确认独立文件服务器进程正在运行"
        root_dir = str(config.root_dir)
        ftp_status = {
            "enabled": bool(config.ftp_enabled),
            "running": False,
            "port": int(config.ftp_port),
            "username": config.ftp_username,
            "passive_ports": config.ftp_passive_ports,
            "error": "",
        }
        tftp_status = {
            "enabled": bool(config.tftp_enabled),
            "running": False,
            "port": int(config.tftp_port),
            "error": "",
        }
    return {
        "online": online,
        "message": message,
        "hostname": state.hostname if state is not None else "",
        "pid": int(state.pid or 0) if state is not None else 0,
        "started_at": state.started_at if state is not None else None,
        "heartbeat_at": state.heartbeat_at if state is not None else None,
        "config_hash": state.config_hash if state is not None else "",
        "root_dir": root_dir,
        "ftp": ftp_status,
        "tftp": tftp_status,
    }


def wait_for_file_server_apply(
    expected_config_hash: str, timeout: float = CONFIG_APPLY_WAIT_SECONDS
) -> bool:
    """保存配置后短暂等待独立进程应用最新配置；进程离线时立即返回 False。"""
    if not expected_config_hash:
        return False
    deadline = time.monotonic() + max(float(timeout), 0.0)
    # 整个等待期间复用同一个数据库会话，每次轮询前刷新查询缓存，避免高频创建连接
    session = SessionLocal()
    try:
        while True:
            try:
                session.expire_all()
                state = session.get(FileServerRuntimeState, 1)
                if state is not None:
                    heartbeat = _as_utc(state.heartbeat_at)
                    now = utcnow()
                    online = bool(
                        heartbeat is not None
                        and (now - heartbeat).total_seconds() <= RUNTIME_ONLINE_SECONDS
                    )
                    if not online:
                        return False
                    if state.config_hash == expected_config_hash:
                        return True
            except Exception:
                logger.debug("检查文件服务器配置应用状态失败", exc_info=True)
                try:
                    session.rollback()
                except Exception:
                    pass
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.15)
    finally:
        session.close()


def _write_heartbeat(
    *,
    instance_id: str,
    started_at: datetime,
    config_hash: str,
    status: dict[str, Any],
) -> None:
    db = SessionLocal()
    try:
        update_file_server_runtime_state(
            db,
            instance_id=instance_id,
            hostname=socket.gethostname(),
            pid=os.getpid(),
            started_at=started_at,
            config_hash=config_hash,
            status=status,
        )
    except Exception:
        logger.exception("写入文件服务器运行心跳失败")
        try:
            db.rollback()
        except Exception:
            pass
    finally:
        db.close()


def _publish_runtime_status(status: dict[str, Any], bind_host: str) -> None:
    """把实际监听端口写入本地状态文件，供本地看门狗做端口健康检查（不依赖数据库）。"""
    try:
        ftp = status.get("ftp") or {}
        tftp = status.get("tftp") or {}
        write_service_status(
            "file-server",
            {
                "bind_host": bind_host,
                "ftp": {
                    "enabled": bool(ftp.get("enabled")),
                    "running": bool(ftp.get("running")),
                    "port": int(ftp.get("port") or 0),
                },
                "tftp": {
                    "enabled": bool(tftp.get("enabled")),
                    "running": bool(tftp.get("running")),
                    "port": int(tftp.get("port") or 0),
                },
            },
        )
    except Exception:  # noqa: BLE001 - 状态文件写入失败不影响文件服务器运行
        logger.debug("写入文件服务器本地运行时状态失败", exc_info=True)


def run_server() -> None:
    """独立文件服务器主循环：轮询配置、管理 FTP/TFTP 并写入心跳。"""
    settings = get_settings()
    # 独立文件服务器写入 logs/backend.log/file-server/file-server.log
    setup_logging(service="file-server")
    if settings.auto_create_tables:
        init_db()
    instance_id = uuid4().hex
    started_at = utcnow()
    stop_event = threading.Event()
    manager = FileServerManager()
    last_config_hash = ""
    last_heartbeat = 0.0
    current_bind_host = "0.0.0.0"
    failure_count = 0

    def _handle_signal(signum, _frame):
        logger.info("收到信号 %s，准备停止文件服务器", signum)
        stop_event.set()

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _handle_signal)
            except ValueError:
                pass

    try:
        while not stop_event.is_set():
            now = time.monotonic()
            try:
                config = load_file_server_config()
                config_hash = file_server_config_hash(config)
                if config_hash != last_config_hash:
                    effective_config = apply_file_server_env_overrides(config)
                    status = manager.apply(effective_config)
                    last_config_hash = config_hash
                    current_bind_host = effective_config.bind_host
                    _publish_runtime_status(status, current_bind_host)
                    _write_heartbeat(
                        instance_id=instance_id,
                        started_at=started_at,
                        config_hash=config_hash,
                        status=status,
                    )
                    last_heartbeat = now
                    logger.info(
                        "文件服务器配置已应用: FTP=%s TFTP=%s",
                        "运行" if status["ftp"].get("running") else (status["ftp"].get("error") or "关闭"),
                        "运行" if status["tftp"].get("running") else (status["tftp"].get("error") or "关闭"),
                    )
                elif now - last_heartbeat >= HEARTBEAT_INTERVAL_SECONDS:
                    status = manager.get_status()
                    _publish_runtime_status(status, current_bind_host)
                    _write_heartbeat(
                        instance_id=instance_id,
                        started_at=started_at,
                        config_hash=last_config_hash,
                        status=status,
                    )
                    last_heartbeat = now
                failure_count = 0
            except Exception:
                # 配置读取/服务应用失败时指数退避，避免每秒重复报错刷屏并放大数据库压力
                failure_count += 1
                logger.exception("读取或应用文件服务器配置失败（连续第 %s 次）", failure_count)
                stop_event.wait(min(30.0, CONFIG_POLL_INTERVAL_SECONDS * (2 ** min(failure_count, 5))))
                continue
            stop_event.wait(CONFIG_POLL_INTERVAL_SECONDS)
    except KeyboardInterrupt:
        pass
    finally:
        stop_event.set()
        manager.stop_all()
        remove_service_status("file-server", pid=os.getpid())
        _write_heartbeat(
            instance_id=instance_id,
            started_at=started_at,
            config_hash=last_config_hash,
            status=manager.get_status(),
        )
        db = SessionLocal()
        try:
            mark_file_server_runtime_stopped(db, instance_id)
        except Exception:
            logger.exception("清理文件服务器运行心跳失败")
            try:
                db.rollback()
            except Exception:
                pass
        finally:
            db.close()
        logger.info("文件服务器已停止")


def main() -> None:
    run_server()


if __name__ == "__main__":
    main()
