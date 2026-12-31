"""文件传输：支持 FTP / SCP / SFTP / TFTP，上传与下载双向。

设计要点：
- 一个作业（TransferJob）对应一次「协议 + 方向 + 文件 + 设备集合」的传输；
- 每个「设备 × 文件」是一条 TransferTarget，独立记录进度、速率与结果；
- 传输线程直接写库，前端轮询读取，因此不需要 SSE。
"""

import logging
import os
import posixpath
import re
import shlex
import shutil
import socket
import struct
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import case, func
from sqlalchemy.orm import Session, selectinload

from app.core.config import get_settings
from app.core.crypto import decrypt_value, encrypt_value
from app.core.db import SessionLocal
from app.drivers.ssh_compat import enable_legacy_ssh_algorithms
from app.models import Device, TransferJob, TransferTarget
from app.models.base import utcnow
from app.services.concurrency import clamp_task_concurrency, global_concurrency_slot
from app.services.locks import endpoint_lock
from app.services.task_heartbeat import TaskHeartbeat

CHUNK = 64 * 1024
DEFAULT_PORTS = {"sftp": 22, "scp": 22, "ftp": 21, "tftp": 69}
# SCP / SFTP 通道空闲超时默认值（秒），实际值由系统设置 device.transfer_io_timeout 控制：
# 超过该时间无任何收发即判定设备无响应，避免传输途中设备掉线时
# chan.recv / sendall 永久阻塞（paramiko 默认 timeout=None）
DEFAULT_TRANSFER_IO_TIMEOUT = 10
# 上传 / 下载任务完成后，服务端作业目录中的中转文件保留天数
TRANSFER_FILE_RETENTION_DAYS = 3
TRANSFER_FINISHED_STATUSES = ("success", "partial", "incomplete", "failed", "cancelled")
# 中转文件清理每批处理作业数：按 ID 分批避免一次性加载全部历史作业
TRANSFER_CLEANUP_BATCH_SIZE = 500

logger = logging.getLogger(__name__)


def _format_exception(exc: BaseException) -> str:
    """把异常转为可展示的中文/英文错误文本，避免空消息导致前端看不到失败原因。"""
    message = str(exc).strip()
    if message:
        return message
    if isinstance(exc, EOFError):
        return "设备关闭了 SSH 连接（EOFError，可能不支持当前传输命令或会话被拒绝）"
    if isinstance(exc, socket.timeout):
        return "连接超时（设备在规定时间内无响应）"
    return f"{exc.__class__.__name__}（设备未返回详细错误信息）"


def transfer_root() -> Path:
    root = get_settings().data_path / "transfers"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _transfer_io_timeout() -> int:
    """读取系统设置中的 SCP / SFTP 通道空闲超时（秒），异常或未配置时回退默认值。"""
    from app.services.settings_service import get_runtime_settings

    try:
        value = int(getattr(get_runtime_settings(), "transfer_io_timeout", 0) or 0)
    except (TypeError, ValueError):
        value = 0
    return value if value > 0 else DEFAULT_TRANSFER_IO_TIMEOUT


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def cleanup_expired_transfer_files(
    now: datetime | None = None,
    retention_days: int = TRANSFER_FILE_RETENTION_DAYS,
) -> int:
    """定期清理任务完成超过保留期的上传 / 下载中转文件。

    返回本次清理的作业目录数量；同时清空作业 local_dir 与目标 local_path，
    前端据此隐藏已过期下载按钮，避免点击后 404。
    """
    db = SessionLocal()
    cleaned = 0
    try:
        current = _as_utc(now or utcnow())
        cutoff = current - timedelta(days=retention_days)
        # 在 SQL 层按完成时间与终态过滤并按 ID 分批，selectinload 预加载目标消除 N+1；
        # 每批最多提交一次，避免历史作业增多后清理变慢或长时间持有写事务。
        last_id = 0
        while True:
            jobs = (
                db.query(TransferJob)
                .options(selectinload(TransferJob.targets))
                .filter(
                    TransferJob.id > last_id,
                    TransferJob.finished_at.isnot(None),
                    TransferJob.finished_at < cutoff,
                    TransferJob.status.in_(TRANSFER_FINISHED_STATUSES),
                )
                .order_by(TransferJob.id)
                .limit(TRANSFER_CLEANUP_BATCH_SIZE)
                .all()
            )
            if not jobs:
                break
            last_id = jobs[-1].id
            batch_changed = False
            for job in jobs:
                root = transfer_root() / str(job.id)
                if root.exists():
                    try:
                        shutil.rmtree(root)
                        cleaned += 1
                    except OSError:
                        logger.exception("清理传输中转目录失败: job=%s path=%s", job.id, root)
                        continue
                # 无论目录是否已不存在，都清空数据库中的本地路径，保持历史记录与磁盘一致
                targets = job.targets or []
                has_local_path = bool(job.local_dir) or any(
                    bool(target.local_path) for target in targets
                )
                if has_local_path:
                    job.local_dir = ""
                    for target in targets:
                        target.local_path = ""
                    batch_changed = True
            if batch_changed:
                db.commit()
        return cleaned
    finally:
        db.close()


def _fmt_size(size: int) -> str:
    value = float(size or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.0f}{unit}" if unit == "B" else f"{value:.1f}{unit}"
        value /= 1024
    return f"{value:.1f}TB"


def _local_size(path: str) -> int:
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


class FileIncompleteError(RuntimeError):
    """传输完成但实际文件大小与预期不一致，目标标记为文件不完整。"""


def _verify_size(actual: int, expected: int, label: str) -> None:
    if actual != expected:
        raise FileIncompleteError(
            f"文件不完整：{label}实际 {actual} 字节，预期 {expected} 字节"
        )


class _Progress:
    """把传输字节数限频写回数据库，同时计算瞬时速率。"""

    def __init__(self, target_id: int, total: int) -> None:
        self.target_id = target_id
        self.total = max(int(total or 0), 0)
        self.current = 0
        self._last_at = 0.0
        self._last_bytes = 0
        self._last_write = 0.0

    def __call__(self, transferred: int) -> None:
        self.current = transferred
        now = time.time()
        if now - self._last_write < 0.4 and transferred < self.total:
            return
        if self._last_at:
            speed = (transferred - self._last_bytes) / max(now - self._last_at, 1e-6)
        else:
            speed = 0.0
        if speed < 0:
            speed = 0.0
        self._last_at = now
        self._last_bytes = transferred
        self._last_write = now
        db = SessionLocal()
        try:
            # 仅更新进度字段，使用条件更新避免覆盖已结束目标的状态
            db.query(TransferTarget).filter(
                TransferTarget.id == self.target_id,
                TransferTarget.status == "running",
            ).update(
                {
                    TransferTarget.transferred: transferred,
                    TransferTarget.speed: round(speed, 1),
                },
                synchronize_session=False,
            )
            db.commit()
        except Exception:
            db.rollback()
        finally:
            db.close()


def _device_credentials(
    device: Device, credential: tuple[str, str] | None = None
) -> tuple[str, str, str]:
    """优先使用传输作业填写的账号密码，未填写时回退设备管理中的凭据。"""
    if credential is not None:
        username, password = credential
        if not username or not password:
            raise RuntimeError("传输作业未填写完整的登录账号和密码")
        return username, password, ""
    if not device.username or not device.password_enc:
        raise RuntimeError("设备未配置登录账号或密码，请在传输作业中填写或到设备管理补充")
    return device.username, decrypt_value(device.password_enc), ""


def _job_credential(job: TransferJob) -> tuple[str, str] | None:
    """解析作业级凭据；用户名留空表示沿用各设备自身凭据。"""
    username = (getattr(job, "username", "") or "").strip()
    if not username:
        return None
    password = decrypt_value(getattr(job, "password_enc", "") or "")
    if not password:
        raise RuntimeError("传输作业未填写登录密码")
    return username, password


def _port_for(device: Device, protocol: str) -> int:
    if protocol in ("sftp", "scp"):
        return device.port or 22
    return DEFAULT_PORTS.get(protocol, 22)


# ---------------------------------------------------------------- SFTP / SCP SSH


class _ScpRemotePathError(RuntimeError):
    """SCP 远端路径不存在或不可访问，用于在候选路径之间回退重试。"""


def _close_ssh_connection(connection) -> None:
    if connection is None:
        return
    try:
        # Netmiko 连接使用 disconnect，Paramiko SSHClient 使用 close
        disconnect = getattr(connection, "disconnect", None)
        if callable(disconnect):
            disconnect()
        else:
            connection.close()
    except Exception:
        pass


def _open_transfer_ssh_client(
    device: Device,
    protocol: str,
    override_port: int | None = None,
    credential: tuple[str, str] | None = None,
):
    """建立独立的 Paramiko SSH 传输连接（供 SFTP / SCP 直接打开文件通道）。

    不复用 Netmiko ConnectHandler：Netmiko 会先占用一条交互式 shell 通道并做登录预处理，
    而部分设备（如华为）单条 SSH 连接只允许一个通道，或 SFTP 子系统在已有 shell 通道时
    被拒绝，表现为 "Unable to open channel." / "Channel closed."。传输连接只打开
    SFTP / SCP 所需的单条通道，避免通道冲突。
    """
    import paramiko

    enable_legacy_ssh_algorithms()
    username, password, _ = _device_credentials(device, credential)
    port = override_port or _port_for(device, protocol)
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    endpoint = f"{device.host}:{port}"
    try:
        client.connect(
            hostname=device.host,
            port=port,
            username=username,
            password=password,
            timeout=20,
            banner_timeout=20,
            auth_timeout=20,
            allow_agent=False,
            look_for_keys=False,
        )
    except socket.timeout as exc:
        _close_ssh_connection(client)
        raise RuntimeError(
            f"SSH 连接 {endpoint} 超时（20 秒无响应，请检查网络、防火墙或端口）"
        ) from exc
    except Exception as exc:
        _close_ssh_connection(client)
        raise RuntimeError(
            f"SSH 连接 {endpoint} 失败: {_format_exception(exc)}"
        ) from exc
    return client


def _ruijie_remote_paths(device: Device, remote: str) -> list[str]:
    """生成锐捷 RGOS 远端路径候选列表。

    RGOS 命令行文件路径使用 `flash:/config.text` 这类带冒号的写法，但 SSH shell / scp
    实际工作目录是 /data，直接传入会被解析成 /data/flash:/config.text（冒号被当成文件名）。
    因此对锐捷设备把 `flash:/xxx` 转为真实文件系统路径 /data/flash/xxx，并保留去掉冒号
    的相对写法和原始路径作为回退；其他厂商保持用户填写的路径不变。
    """
    raw = (remote or "").strip()
    vendor = (getattr(device, "vendor", "") or "").lower()
    if not raw or "ruijie" not in vendor:
        return [raw]
    match = re.match(r"^([A-Za-z][A-Za-z0-9_-]*):(.*)$", raw)
    if not match:
        return [raw]
    drive, rest = match.group(1), match.group(2).lstrip("/")
    rest = posixpath.normpath(rest) if rest else ""
    if rest == ".":
        rest = ""
    # 不同 RGOS 版本的 flash 可能挂载在 /data/flash 或直接就是 /data，
    # 因此依次尝试 /data/flash/...、/data/...、flash/...、...（相对 cwd）与原始写法。
    if rest:
        raw_candidates = (
            f"/data/{drive}/{rest}",
            f"/data/{rest}",
            f"{drive}/{rest}",
            rest,
            raw,
        )
    else:
        raw_candidates = (
            f"/data/{drive}/",
            "/data/",
            f"{drive}/",
            "./",
            raw,
        )
    candidates: list[str] = []
    for candidate in raw_candidates:
        if candidate not in candidates:
            candidates.append(candidate)
    return candidates


def _sftp_client(
    device: Device,
    protocol: str,
    override_port: int | None = None,
    credential: tuple[str, str] | None = None,
):
    connection = _open_transfer_ssh_client(device, protocol, override_port, credential)
    try:
        sftp = connection.open_sftp()
        # paramiko 通道默认不设超时，断开后会一直阻塞，这里统一设置空闲超时
        sftp.get_channel().settimeout(_transfer_io_timeout())
    except Exception as exc:
        _close_ssh_connection(connection)
        detail = _format_exception(exc)
        raise RuntimeError(
            f"SFTP 通道打开失败: {detail}（请确认设备已开启 SFTP 服务且账号有 SFTP 权限；"
            "若设备不支持 SFTP 可改用 SCP）"
        ) from exc
    return connection, sftp


def _sftp_resolve_existing(sftp, device: Device, remote: str):
    """在候选路径中查找远端存在的文件，返回实际路径与 stat 结果。"""
    candidates = _ruijie_remote_paths(device, remote)
    last_exc: Exception | None = None
    for candidate in candidates:
        try:
            return candidate, sftp.stat(candidate)
        except socket.timeout:
            raise
        except (IOError, OSError) as exc:
            last_exc = exc
    if len(candidates) > 1:
        raise RuntimeError(
            f"远端文件不存在或无法访问: {remote}（已尝试: {', '.join(candidates)}）"
        ) from last_exc
    if last_exc is not None:
        raise RuntimeError(
            f"无法访问远端文件: {remote}（{_format_exception(last_exc)}）"
        ) from last_exc
    raise RuntimeError(f"无法访问远端文件: {remote}")


def _sftp_resolve_upload_path(sftp, device: Device, remote: str) -> str:
    """为上传选择可用的远端路径：锐捷优先使用父目录存在的候选路径。"""
    candidates = _ruijie_remote_paths(device, remote)
    if len(candidates) == 1:
        return candidates[0]
    for candidate in candidates:
        parent = posixpath.dirname(candidate.rstrip("/")) or "."
        try:
            sftp.stat(parent)
            return candidate
        except socket.timeout:
            raise
        except (IOError, OSError):
            continue
    return candidates[0]


def _sftp_put(
    device, local, remote, progress, resume=False, override_port=None, credential=None
) -> None:
    connection, sftp = _sftp_client(device, "sftp", override_port, credential)
    try:
        remote = _sftp_resolve_upload_path(sftp, device, remote)
        local_size = os.path.getsize(local)
        offset = 0
        if resume:
            try:
                remote_size = int(sftp.stat(remote).st_size or 0)
            except (IOError, OSError):
                remote_size = 0
            if 0 < remote_size < local_size:
                offset = remote_size
            elif remote_size == local_size and local_size > 0:
                # 上次已完成写入但状态未落库时，直接校验并返回
                progress(local_size)
                _verify_size(int(sftp.stat(remote).st_size or 0), local_size, "远端文件")
                return
        with open(local, "rb") as source:
            if offset:
                source.seek(offset)
            with sftp.open(remote, "r+" if offset else "wb") as target_file:
                if offset:
                    target_file.seek(offset)
                sent = offset
                while True:
                    chunk = source.read(CHUNK)
                    if not chunk:
                        break
                    target_file.write(chunk)
                    sent += len(chunk)
                    progress(sent)
        _verify_size(int(sftp.stat(remote).st_size or 0), local_size, "远端文件")
    except socket.timeout as exc:
        raise RuntimeError(
            f"SFTP 传输超时：{_transfer_io_timeout()} 秒内设备无响应，可能已中途掉线"
        ) from exc
    finally:
        try:
            sftp.close()
        finally:
            _close_ssh_connection(connection)


def _sftp_get(
    device, remote, local, progress, resume=False, override_port=None, credential=None
) -> None:
    connection, sftp = _sftp_client(device, "sftp", override_port, credential)
    try:
        remote, attrs = _sftp_resolve_existing(sftp, device, remote)
        remote_size = int(attrs.st_size or 0)
        local_size = _local_size(local)
        offset = 0
        if resume:
            if 0 < local_size < remote_size:
                offset = local_size
            elif local_size == remote_size and local_size > 0:
                progress(remote_size)
                _verify_size(_local_size(local), remote_size, "本地文件")
                return
        with sftp.open(remote, "rb") as source:
            if offset:
                source.seek(offset)
            with open(local, "ab" if offset else "wb") as target_file:
                received = offset
                while True:
                    chunk = source.read(CHUNK)
                    if not chunk:
                        break
                    target_file.write(chunk)
                    received += len(chunk)
                    progress(received)
        _verify_size(_local_size(local), remote_size, "本地文件")
    except socket.timeout as exc:
        raise RuntimeError(
            f"SFTP 传输超时：{_transfer_io_timeout()} 秒内设备无响应，可能已中途掉线"
        ) from exc
    finally:
        try:
            sftp.close()
        finally:
            _close_ssh_connection(connection)


def _sftp_stat(device, remote, override_port=None, credential=None) -> int:
    connection, sftp = _sftp_client(device, "sftp", override_port, credential)
    try:
        remote, attrs = _sftp_resolve_existing(sftp, device, remote)
        return int(attrs.st_size or 0)
    finally:
        try:
            sftp.close()
        finally:
            _close_ssh_connection(connection)


# ---------------------------------------------------------------- SCP


def _scp_transport(
    device: Device,
    override_port: int | None = None,
    credential: tuple[str, str] | None = None,
):
    return _open_transfer_ssh_client(device, "scp", override_port, credential)


def _scp_session(connection):
    # 传输连接为独立 Paramiko SSHClient；兼容旧的 Netmiko 连接对象写法
    ssh_client = getattr(connection, "remote_conn_pre", connection)
    transport = ssh_client.get_transport() if ssh_client is not None else None
    if transport is None:
        raise RuntimeError("SSH 连接未建立，无法创建 SCP 会话")
    chan = transport.open_session()
    # 设置通道空闲超时，recv / sendall 超时抛出 socket.timeout，而不是永久阻塞
    chan.settimeout(_transfer_io_timeout())
    return chan


def _scp_expect_ok(chan) -> None:
    code = chan.recv(1)
    if not code:
        raise RuntimeError("SCP 会话意外关闭")
    if code == b"\x00":
        return
    message = b""
    while True:
        chunk = chan.recv(1)
        if not chunk or chunk == b"\n":
            break
        message += chunk
    raise RuntimeError("SCP 返回错误: " + message.decode("utf-8", "replace"))


def _scp_put(
    device, local, remote, progress, resume=False, override_port=None, credential=None
) -> None:
    size = os.path.getsize(local)
    candidates = _ruijie_remote_paths(device, remote)
    errors: list[str] = []
    for candidate in candidates:
        # 每个候选路径使用独立连接：部分设备在 SCP 命令报错后会直接关闭当前 SSH 连接，
        # 复用连接重试会导致后续候选路径收到空错误（EOFError）
        connection = _scp_transport(device, override_port, credential)
        try:
            remote_target = candidate.rstrip("/")
            name = posixpath.basename(remote_target) or os.path.basename(local)
            if "/" in remote_target:
                remote_dir = remote_target.rsplit("/", 1)[0] + "/"
            else:
                remote_dir = "."
            chan = _scp_session(connection)
            chan.exec_command("scp -t " + shlex.quote(remote_dir))
            _scp_expect_ok(chan)
            chan.sendall(f"C0644 {size} {name}\n".encode())
            _scp_expect_ok(chan)
            sent = 0
            with open(local, "rb") as handle:
                while True:
                    chunk = handle.read(CHUNK)
                    if not chunk:
                        break
                    chan.sendall(chunk)
                    sent += len(chunk)
                    progress(sent)
            if sent != size:
                raise FileIncompleteError(
                    f"文件不完整：已发送 {sent} 字节，预期 {size} 字节"
                )
            chan.sendall(b"\x00")
            _scp_expect_ok(chan)
            chan.close()
            return
        except socket.timeout as exc:
            raise RuntimeError(
                f"SCP 传输超时：{_transfer_io_timeout()} 秒内设备无响应，可能已中途掉线"
            ) from exc
        except Exception as exc:
            errors.append(f"{candidate}: {_format_exception(exc)}")
        finally:
            _close_ssh_connection(connection)
    if len(candidates) > 1:
        raise RuntimeError(
            f"SCP 上传失败（已尝试: {', '.join(candidates)}）：" + "；".join(errors)
        )
    raise RuntimeError(errors[0] if errors else f"SCP 上传失败: {remote}")


def _scp_get_once(connection, remote: str, local: str, progress) -> None:
    """执行一次 SCP 远端文件拉取；远端路径错误抛出 _ScpRemotePathError 供上层回退。"""
    chan = _scp_session(connection)
    try:
        chan.exec_command("scp -f " + shlex.quote(remote))
        chan.sendall(b"\x00")
        first = chan.recv(1)
        if not first:
            raise RuntimeError("SCP 会话意外关闭")
        line = first
        while True:
            ch = chan.recv(1)
            if not ch:
                raise RuntimeError("SCP 会话意外关闭")
            if ch == b"\n":
                break
            line += ch
        if first in (b"\x01", b"\x02"):
            # SCP 协议以 \x01 / \x02 开头返回服务端错误文本，如路径不存在
            message = line[1:].decode("utf-8", "replace").strip()
            raise _ScpRemotePathError("SCP 返回错误: " + message)
        parts = line.decode("utf-8", "replace").split(" ", 2)
        if not parts or not parts[0].startswith("C") or len(parts) < 3:
            raise RuntimeError("SCP 返回内容无法解析: " + line.decode("utf-8", "replace"))
        size = int(parts[1])
        chan.sendall(b"\x00")
        received = 0
        with open(local, "wb") as handle:
            while received < size:
                chunk = chan.recv(min(CHUNK, size - received))
                if not chunk:
                    raise RuntimeError("SCP 传输中断")
                handle.write(chunk)
                received += len(chunk)
                progress(received)
        _verify_size(received, size, "已接收文件")
        _verify_size(_local_size(local), size, "本地文件")
        _scp_expect_ok(chan)
        chan.sendall(b"\x00")
    finally:
        try:
            chan.close()
        except Exception:
            pass


def _scp_get(
    device, remote, local, progress, resume=False, override_port=None, credential=None
) -> None:
    candidates = _ruijie_remote_paths(device, remote)
    errors: list[str] = []
    for candidate in candidates:
        # 每个候选路径独立建链，避免设备在首个路径报错后关闭连接导致后续重试无错误信息
        connection = _scp_transport(device, override_port, credential)
        try:
            _scp_get_once(connection, candidate, local, progress)
            return
        except socket.timeout as exc:
            raise RuntimeError(
                f"SCP 传输超时：{_transfer_io_timeout()} 秒内设备无响应，可能已中途掉线"
            ) from exc
        except Exception as exc:
            errors.append(f"{candidate}: {_format_exception(exc)}")
        finally:
            _close_ssh_connection(connection)
    if len(candidates) > 1:
        raise RuntimeError(
            f"SCP 下载失败（已尝试: {', '.join(candidates)}）：" + "；".join(errors)
        )
    raise RuntimeError(errors[0] if errors else f"SCP 下载失败: {remote}")


# ---------------------------------------------------------------- FTP


def _ftp_connect(
    device: Device,
    override_port: int | None = None,
    credential: tuple[str, str] | None = None,
):
    from ftplib import FTP

    username, password, _ = _device_credentials(device, credential)
    ftp = FTP()
    ftp.connect(device.host, override_port or _port_for(device, "ftp"), timeout=30)
    ftp.login(username, password)
    return ftp


def _ftp_remote_size(ftp, remote: str) -> int | None:
    """读取远端文件大小；服务端不支持 SIZE 或文件不存在时返回 None。"""
    try:
        ftp.voidcmd("TYPE I")
        size = ftp.size(remote)
        return int(size) if size is not None else None
    except Exception:
        return None


def _ftp_put(
    device, local, remote, progress, resume=False, override_port=None, credential=None
) -> None:
    ftp = _ftp_connect(device, override_port, credential)
    local_size = os.path.getsize(local)
    sent = 0
    try:
        ftp.voidcmd("TYPE I")
        offset = 0
        if resume:
            remote_size = _ftp_remote_size(ftp, remote)
            if remote_size is not None and 0 < remote_size < local_size:
                offset = remote_size
            elif remote_size == local_size and local_size > 0:
                progress(local_size)
                _verify_size(remote_size, local_size, "远端文件")
                return
        sent = offset
        with open(local, "rb") as handle:
            if offset:
                handle.seek(offset)

            def _cb(block):
                nonlocal sent
                sent += len(block)
                progress(sent)

            kwargs = {"rest": offset} if offset else {}
            ftp.storbinary(
                "STOR " + remote, handle, blocksize=CHUNK, callback=_cb, **kwargs
            )
        _verify_size(sent, local_size, "已发送文件")
        remote_final = _ftp_remote_size(ftp, remote)
        if remote_final is not None:
            _verify_size(remote_final, local_size, "远端文件")
    finally:
        try:
            ftp.quit()
        except Exception:
            ftp.close()


def _ftp_get(
    device, remote, local, progress, resume=False, override_port=None, credential=None
) -> None:
    ftp = _ftp_connect(device, override_port, credential)
    received = 0
    remote_size: int | None = None
    try:
        ftp.voidcmd("TYPE I")
        remote_size = _ftp_remote_size(ftp, remote)
        local_size = _local_size(local)
        offset = 0
        if resume and remote_size is not None:
            if 0 < local_size < remote_size:
                offset = local_size
            elif local_size == remote_size and local_size > 0:
                progress(remote_size)
                _verify_size(_local_size(local), remote_size, "本地文件")
                return
        received = offset
        with open(local, "ab" if offset else "wb") as handle:
            def _cb(block):
                nonlocal received
                handle.write(block)
                received += len(block)
                progress(received)

            kwargs = {"rest": offset} if offset else {}
            ftp.retrbinary("RETR " + remote, _cb, blocksize=CHUNK, **kwargs)
        local_final = _local_size(local)
        _verify_size(received, local_final, "本地文件")
        if remote_size is not None:
            _verify_size(local_final, remote_size, "本地文件")
    finally:
        try:
            ftp.quit()
        except Exception:
            ftp.close()


def _ftp_size(device, remote, override_port=None, credential=None) -> int:
    ftp = _ftp_connect(device, override_port, credential)
    try:
        try:
            ftp.voidcmd("TYPE I")
            return int(ftp.size(remote) or 0)
        except Exception:
            return 0
    finally:
        try:
            ftp.quit()
        except Exception:
            ftp.close()


# ---------------------------------------------------------------- TFTP


def _tftp_error(packet: bytes) -> str:
    try:
        return packet[4:-1].decode("utf-8", "replace")
    except Exception:
        return "未知错误"


def _tftp_put(device, local, remote, progress, resume=False, override_port=None) -> None:
    data = Path(local).read_bytes()
    filename = posixpath.basename(remote.rstrip("/")) or os.path.basename(local)
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(6)
    sent = 0
    try:
        request = struct.pack("!H", 2) + filename.encode() + b"\x00octet\x00"
        sock.sendto(request, (device.host, override_port or _port_for(device, "tftp")))
        block = 0
        while True:
            response, addr = sock.recvfrom(1024)
            opcode = struct.unpack("!H", response[:2])[0]
            if opcode == 5:
                raise RuntimeError("TFTP 错误: " + _tftp_error(response))
            if opcode != 4:
                raise RuntimeError("TFTP 响应异常")
            ack = struct.unpack("!H", response[2:4])[0]
            if ack != block:
                continue
            block = (block + 1) % 65536
            chunk = data[sent : sent + 512]
            sent += len(chunk)
            sock.sendto(struct.pack("!HH", 3, block) + chunk, addr)
            progress(sent)
            if len(chunk) < 512:
                # 等待最后一个 DATA 块的 ACK，确认服务端已完整接收文件
                while True:
                    final, _ = sock.recvfrom(1024)
                    final_opcode = struct.unpack("!H", final[:2])[0]
                    if final_opcode == 5:
                        raise RuntimeError("TFTP 错误: " + _tftp_error(final))
                    if final_opcode != 4:
                        raise RuntimeError("TFTP 响应异常")
                    final_ack = struct.unpack("!H", final[2:4])[0]
                    if final_ack == block:
                        break
                break
        _verify_size(sent, len(data), "已发送文件")
    finally:
        sock.close()


def _tftp_get(device, remote, local, progress, resume=False, override_port=None) -> None:
    filename = posixpath.basename(remote.rstrip("/"))
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(6)
    total = 0
    try:
        request = struct.pack("!H", 1) + filename.encode() + b"\x00octet\x00"
        sock.sendto(request, (device.host, override_port or _port_for(device, "tftp")))
        with open(local, "wb") as handle:
            while True:
                response, addr = sock.recvfrom(1024 + 4)
                opcode = struct.unpack("!H", response[:2])[0]
                if opcode == 5:
                    raise RuntimeError("TFTP 错误: " + _tftp_error(response))
                if opcode != 3:
                    raise RuntimeError("TFTP 响应异常")
                block = struct.unpack("!H", response[2:4])[0]
                payload = response[4:]
                sock.sendto(struct.pack("!HH", 4, block), addr)
                handle.write(payload)
                total += len(payload)
                progress(total)
                if len(payload) < 512:
                    break
        _verify_size(_local_size(local), total, "本地文件")
    finally:
        sock.close()


# ---------------------------------------------------------------- 调度


def _stat_remote(
    device, protocol: str, remote: str, override_port, credential=None
) -> int:
    try:
        if protocol == "sftp":
            return _sftp_stat(device, remote, override_port, credential)
        if protocol == "ftp":
            return _ftp_size(device, remote, override_port, credential)
    except Exception:
        return 0
    return 0


def _run_target(target_id: int) -> None:
    db = SessionLocal()
    target: TransferTarget | None = None
    progress: _Progress | None = None
    heartbeat: TaskHeartbeat | None = None
    try:
        target = db.get(TransferTarget, target_id)
        if target is None:
            return
        job = db.get(TransferJob, target.job_id)
        if job is None:
            return
        if job.status == "cancelled":
            # 原子跳过 pending 目标，避免取消后仍被并发执行者传输
            db.query(TransferTarget).filter(
                TransferTarget.id == target_id,
                TransferTarget.status == "pending",
            ).update(
                {"status": "skipped", "message": "作业已取消"},
                synchronize_session=False,
            )
            db.commit()
            return

        device = db.get(Device, target.device_id) if target.device_id else None
        if device is None:
            raise RuntimeError("目标设备不存在或已被删除")

        # 重试时 started_at 已有值：保留该标记用于判断本次是否允许断点续传
        resume = target.started_at is not None
        # 原子抢占 pending -> running，重复派发时只有一方执行
        claimed = (
            db.query(TransferTarget)
            .filter(
                TransferTarget.id == target_id,
                TransferTarget.status == "pending",
            )
            .update(
                {
                    TransferTarget.status: "running",
                    TransferTarget.started_at: utcnow(),
                    TransferTarget.transferred: 0,
                    TransferTarget.speed: 0.0,
                },
                synchronize_session=False,
            )
            == 1
        )
        db.commit()
        if not claimed:
            return
        db.refresh(target)
        heartbeat = TaskHeartbeat(TransferTarget, target_id)
        heartbeat.start()

        protocol = job.protocol
        override_port = getattr(job, "port", None) or None
        # TFTP 不使用账号密码，其余协议可使用作业凭据或各设备自身凭据
        credential = None if protocol == "tftp" else _job_credential(job)
        # 设备级传输统一持有设备锁，避免与配置下发/备份/采集并发访问同一设备
        with endpoint_lock(device.host, override_port or device.port):
            if job.direction == "download":
                size = _stat_remote(
                    device, protocol, target.remote_path, override_port, credential
                )
                if size:
                    target.file_size = size
                    db.commit()

            progress = _Progress(target.id, target.file_size or 0)
            os.makedirs(os.path.dirname(target.local_path) or ".", exist_ok=True)

            if job.direction == "upload":
                if protocol == "sftp":
                    _sftp_put(
                        device, target.local_path, target.remote_path, progress,
                        resume, override_port, credential,
                    )
                elif protocol == "scp":
                    _scp_put(
                        device, target.local_path, target.remote_path, progress,
                        resume, override_port, credential,
                    )
                elif protocol == "ftp":
                    _ftp_put(
                        device, target.local_path, target.remote_path, progress,
                        resume, override_port, credential,
                    )
                elif protocol == "tftp":
                    _tftp_put(
                        device, target.local_path, target.remote_path, progress,
                        resume, override_port,
                    )
                else:
                    raise RuntimeError(f"不支持的协议: {protocol}")
                # 完成后校验源文件未被改动，并同步实际大小
                expected_size = os.path.getsize(target.local_path)
                if target.file_size:
                    _verify_size(expected_size, target.file_size, "本地源文件")
                target.file_size = expected_size
                target.transferred = expected_size
            else:
                if protocol == "sftp":
                    _sftp_get(
                        device, target.remote_path, target.local_path, progress,
                        resume, override_port, credential,
                    )
                elif protocol == "scp":
                    _scp_get(
                        device, target.remote_path, target.local_path, progress,
                        resume, override_port, credential,
                    )
                elif protocol == "ftp":
                    _ftp_get(
                        device, target.remote_path, target.local_path, progress,
                        resume, override_port, credential,
                    )
                elif protocol == "tftp":
                    _tftp_get(
                        device, target.remote_path, target.local_path, progress,
                        resume, override_port,
                    )
                else:
                    raise RuntimeError(f"不支持的协议: {protocol}")
                if not os.path.exists(target.local_path):
                    raise RuntimeError("传输完成但未找到本地文件")
                actual_size = os.path.getsize(target.local_path)
                if target.file_size:
                    _verify_size(actual_size, target.file_size, "本地文件")
                target.file_size = actual_size
                target.transferred = actual_size

        db.query(TransferTarget).filter(TransferTarget.id == target_id).update(
            {
                TransferTarget.status: "success",
                TransferTarget.file_size: target.file_size,
                TransferTarget.transferred: target.transferred,
                TransferTarget.speed: 0.0,
                TransferTarget.finished_at: utcnow(),
                TransferTarget.message: (
                    f"传输完成（{_fmt_size(target.transferred)}，文件大小校验通过）"
                ),
            },
            synchronize_session=False,
        )
        db.commit()
    except Exception as exc:
        message = _format_exception(exc)
        # 记录完整堆栈到服务日志，便于设备/协议异常时排查；数据库保存可读的错误信息
        logger.exception(
            "传输目标执行失败: target=%s device_host=%s message=%s",
            target_id,
            getattr(target, "device_host", "") if target is not None else "",
            message,
        )
        if target is not None:
            try:
                db.rollback()
                # 大小校验不一致单独标记文件不完整，其他传输异常保持失败
                values = {
                    "status": "incomplete" if isinstance(exc, FileIncompleteError) else "failed",
                    "message": message,
                    "finished_at": utcnow(),
                    "speed": 0.0,
                }
                if progress is not None:
                    values["transferred"] = progress.current
                db.query(TransferTarget).filter(
                    TransferTarget.id == target_id,
                    TransferTarget.status == "running",
                ).update(values, synchronize_session=False)
                db.commit()
            except Exception:
                db.rollback()
    finally:
        if heartbeat is not None:
            heartbeat.stop()
        if target is not None:
            try:
                _refresh_job(db, target.job_id)
            except Exception:
                db.rollback()
        db.close()


def _refresh_job(db: Session, job_id: int) -> None:
    """按目标状态聚合刷新作业汇总（仅更新汇总字段，状态使用条件更新避免回退）。"""
    rows = (
        db.query(
            TransferTarget.status,
            func.count(TransferTarget.id),
            func.coalesce(func.sum(TransferTarget.file_size), 0),
            func.coalesce(
                func.sum(
                    case(
                        (
                            (TransferTarget.status == "success")
                            & (TransferTarget.file_size > 0),
                            TransferTarget.file_size,
                        ),
                        else_=func.coalesce(TransferTarget.transferred, 0),
                    )
                ),
                0,
            ),
        )
        .filter(TransferTarget.job_id == job_id)
        .group_by(TransferTarget.status)
        .all()
    )
    if not rows:
        return
    total_files = 0
    total_bytes = 0
    transferred_bytes = 0
    statuses: set[str] = set()
    for status, count, bytes_sum, transferred_sum in rows:
        total_files += int(count or 0)
        total_bytes += int(bytes_sum or 0)
        transferred_bytes += int(transferred_sum or 0)
        statuses.add(status)

    active = bool(statuses & {"pending", "running"})
    job = db.get(TransferJob, job_id)
    if job is None:
        return
    values: dict = {
        "total_files": total_files,
        "total_bytes": total_bytes,
        "transferred_bytes": transferred_bytes,
    }
    new_status: str | None = None
    if active:
        new_status = "running"
    elif job.status == "cancelled":
        new_status = None
    elif statuses == {"success"}:
        new_status = "success"
    elif statuses <= {"incomplete", "skipped"} and "incomplete" in statuses:
        new_status = "incomplete"
    elif "success" in statuses:
        new_status = "partial"
    elif "incomplete" in statuses:
        new_status = "incomplete"
    else:
        new_status = "failed"
    if new_status is not None:
        values["status"] = new_status
        if new_status != "running":
            values["finished_at"] = func.coalesce(TransferJob.finished_at, utcnow())

    # 仅在未取消或进行中时刷新状态；已取消作业不回写终态
    query = db.query(TransferJob).filter(TransferJob.id == job_id)
    if not active and job.status == "cancelled":
        query = query.filter(TransferJob.status != "cancelled")
    if not active:
        query = query.filter(TransferJob.status != "cancelled")
    query.update(values, synchronize_session=False)

    failed = [
        t
        for t in db.query(TransferTarget)
        .filter(TransferTarget.job_id == job_id, TransferTarget.status == "failed")
        .order_by(TransferTarget.id)
        .limit(5)
        .all()
    ]
    incomplete = [
        t
        for t in db.query(TransferTarget)
        .filter(TransferTarget.job_id == job_id, TransferTarget.status == "incomplete")
        .order_by(TransferTarget.id)
        .limit(5)
        .all()
    ]
    if not active and (failed or incomplete) and job.status != "cancelled":
        parts: list[str] = []
        if failed:
            parts.append(
                f"{len(failed)} 个文件传输失败：" + "；".join(
                    f"{t.device_name or t.device_host} {t.file_name}: {t.message}"
                    for t in failed
                )
            )
        if incomplete:
            parts.append(
                f"{len(incomplete)} 个文件不完整：" + "；".join(
                    f"{t.device_name or t.device_host} {t.file_name}: {t.message}"
                    for t in incomplete
                )
            )
        db.query(TransferJob).filter(
            TransferJob.id == job_id, TransferJob.status != "cancelled"
        ).update({"message": "；".join(parts)}, synchronize_session=False)
    db.commit()


def _run_target_with_global_slot(target_id: int) -> None:
    """在进程内全局并发槽位内执行单个传输目标。"""
    with global_concurrency_slot():
        _run_target(target_id)


def run_transfer_job(job_id: int) -> None:
    db = SessionLocal()
    heartbeat: TaskHeartbeat | None = None
    try:
        job = db.get(TransferJob, job_id)
        if job is None:
            return
        # 原子抢占：pending -> running；重复派发不会重置已在运行/已完成的作业
        claimed = (
            db.query(TransferJob)
            .filter(
                TransferJob.id == job_id,
                TransferJob.status.in_(("pending", "queued")),
            )
            .update(
                {
                    TransferJob.status: "running",
                    TransferJob.started_at: func.coalesce(
                        TransferJob.started_at, utcnow()
                    ),
                },
                synchronize_session=False,
            )
            == 1
        )
        db.commit()
        db.refresh(job)
        if not claimed:
            # 非 pending/queued 的作业（运行中/已完成/已取消）不重复执行
            return
        heartbeat = TaskHeartbeat(TransferJob, job_id)
        heartbeat.start()
        target_ids = [
            row[0]
            for row in db.query(TransferTarget.id)
            .filter(
                TransferTarget.job_id == job_id,
                TransferTarget.status == "pending",
            )
            .all()
        ]
        concurrency = clamp_task_concurrency(job.concurrency, default=5)
        if not target_ids:
            _refresh_job(db, job_id)
            return
        with ThreadPoolExecutor(
            max_workers=min(concurrency, len(target_ids)),
            thread_name_prefix=f"transfer-{job_id}",
        ) as pool:
            futures = [
                pool.submit(_run_target_with_global_slot, tid) for tid in target_ids
            ]
            for future in as_completed(futures):
                try:
                    future.result()
                except Exception:
                    logger.exception("传输目标线程异常: job=%s", job_id)
        _refresh_job(db, job_id)
    except Exception:
        try:
            db.rollback()
            db.query(TransferJob).filter(
                TransferJob.id == job_id,
                TransferJob.status == "running",
            ).update(
                {
                    TransferJob.status: "failed",
                    TransferJob.message: traceback.format_exc()[-2000:],
                    TransferJob.finished_at: utcnow(),
                },
                synchronize_session=False,
            )
            db.commit()
        except Exception:
            db.rollback()
    finally:
        if heartbeat is not None:
            heartbeat.stop()
        db.close()


def _prepare_transfer_inputs(
    db: Session,
    payload,
    upload_paths: list[str] | None,
    existing_job: TransferJob | None = None,
) -> dict:
    """校验并归一化传输作业配置；编辑时允许沿用旧作业已保存的上传文件与密码。"""
    devices = (
        db.query(Device)
        .filter(Device.id.in_(payload.device_ids or []))
        .order_by(Device.id)
        .all()
    )
    if not devices:
        raise ValueError("请至少选择一台目标设备")

    direction = payload.direction
    protocol = payload.protocol
    remote_path = (payload.remote_path or "").strip()
    if not remote_path:
        raise ValueError("请填写远程路径")

    source_mode = "none"
    local_paths: list[str] = []
    if direction == "upload":
        if upload_paths:
            local_paths = [p for p in upload_paths if p and os.path.isfile(p)]
            if not local_paths:
                raise ValueError("上传文件为空")
            source_mode = "incoming"
        elif existing_job is not None and existing_job.direction == "upload":
            # 编辑上传作业但未重新选择文件：沿用旧作业目录中仍存在的文件
            seen: set[str] = set()
            for target in existing_job.targets or []:
                path = target.local_path
                if path and os.path.isfile(path) and path not in seen:
                    seen.add(path)
                    local_paths.append(path)
            if not local_paths:
                raise ValueError("请选择要上传的文件（原上传文件已不存在）")
            source_mode = "reuse"
        else:
            raise ValueError("请选择要上传的文件")

    # 作业级登录凭据：SFTP/SCP/FTP 可填写，留空时执行阶段回退设备管理中的凭据
    login_username = (getattr(payload, "username", "") or "").strip()
    login_password = getattr(payload, "password", "") or ""
    if protocol == "tftp":
        login_username = ""
        password_enc = ""
    else:
        same_username = (
            existing_job is not None
            and login_username == (existing_job.username or "")
            and bool(login_username)
        )
        if same_username and not login_password and existing_job.password_enc:
            # 编辑时未修改账号且密码留空：保留原加密密码
            password_enc = existing_job.password_enc
        else:
            if login_username and not login_password:
                raise ValueError("请填写登录密码")
            if login_password and not login_username:
                raise ValueError("请填写登录账号")
            password_enc = encrypt_value(login_password)

    return {
        "devices": devices,
        "direction": direction,
        "protocol": protocol,
        "remote_path": remote_path,
        "source_mode": source_mode,
        "local_paths": local_paths,
        "login_username": login_username,
        "login_password": login_password,
        "password_enc": password_enc,
    }


def _store_upload_files(source_paths: list[str], root: Path) -> list[str]:
    """把浏览器上传的临时文件移动到作业目录，返回作业目录内的文件路径。"""
    root.mkdir(parents=True, exist_ok=True)
    stored_paths: list[str] = []
    used_names: set[str] = set()
    for source in source_paths:
        name = os.path.basename(source)
        stem, ext = os.path.splitext(name)
        candidate = name
        index = 2
        while candidate in used_names:
            candidate = f"{stem} ({index}){ext}"
            index += 1
        used_names.add(candidate)
        destination = root / candidate
        if os.path.abspath(source) != os.path.abspath(destination):
            shutil.move(source, destination)
        stored_paths.append(str(destination))
    return stored_paths


def _add_transfer_targets(
    db: Session,
    job: TransferJob,
    devices: list[Device],
    direction: str,
    remote_path: str,
    stored_paths: list[str],
    root: Path,
) -> None:
    if direction == "upload":
        for device in devices:
            for path in stored_paths:
                remote = posixpath.join(remote_path, os.path.basename(path))
                db.add(
                    TransferTarget(
                        job_id=job.id,
                        device_id=device.id,
                        device_name=device.name,
                        device_host=device.host,
                        file_name=os.path.basename(path),
                        local_path=path,
                        remote_path=remote,
                        file_size=os.path.getsize(path),
                        status="pending",
                    )
                )
        return
    for device in devices:
        local_dir = root / f"device-{device.id}"
        file_name = posixpath.basename(remote_path.rstrip("/"))
        db.add(
            TransferTarget(
                job_id=job.id,
                device_id=device.id,
                device_name=device.name,
                device_host=device.host,
                file_name=file_name,
                local_path=str(local_dir / file_name),
                remote_path=remote_path,
                file_size=0,
                status="pending",
            )
        )


def create_transfer_job(
    db: Session, payload, username: str, upload_paths: list[str] | None = None
) -> TransferJob:
    prepared = _prepare_transfer_inputs(db, payload, upload_paths)
    direction = prepared["direction"]
    protocol = prepared["protocol"]
    job = TransferJob(
        name=(payload.name or "").strip()
        or f"{'上传' if direction == 'upload' else '下载'} {protocol.upper()}",
        protocol=protocol,
        direction=direction,
        remote_path=prepared["remote_path"],
        local_dir="",
        port=getattr(payload, "port", None),
        concurrency=clamp_task_concurrency(payload.concurrency, default=5),
        username=prepared["login_username"],
        password_enc=prepared["password_enc"],
        status="pending",
        created_by=username,
    )
    db.add(job)
    db.flush()

    root = transfer_root() / str(job.id)
    root.mkdir(parents=True, exist_ok=True)
    job.local_dir = str(root)
    stored_paths = (
        _store_upload_files(prepared["local_paths"], root)
        if direction == "upload"
        else []
    )
    _add_transfer_targets(
        db,
        job,
        prepared["devices"],
        direction,
        prepared["remote_path"],
        stored_paths,
        root,
    )
    db.commit()
    db.refresh(job)
    _refresh_job(db, job.id)
    db.refresh(job)
    return job


def update_transfer_job(
    db: Session,
    job: TransferJob,
    payload,
    username: str,
    upload_paths: list[str] | None = None,
) -> TransferJob:
    """编辑传输作业并重置目标，保存后由调用方重新派发执行。"""
    prepared = _prepare_transfer_inputs(db, payload, upload_paths, existing_job=job)
    direction = prepared["direction"]
    protocol = prepared["protocol"]
    root = transfer_root() / str(job.id)

    if direction == "upload" and prepared["source_mode"] == "incoming":
        if root.exists():
            shutil.rmtree(root)
        stored_paths = _store_upload_files(prepared["local_paths"], root)
    elif direction == "upload":
        # 沿用旧文件时保留原作业目录
        root.mkdir(parents=True, exist_ok=True)
        stored_paths = prepared["local_paths"]
    else:
        if root.exists():
            shutil.rmtree(root)
        root.mkdir(parents=True, exist_ok=True)
        stored_paths = []

    db.query(TransferTarget).filter(TransferTarget.job_id == job.id).delete(
        synchronize_session=False
    )
    db.flush()
    db.expire(job, ["targets"])

    job.name = (
        (payload.name or "").strip()
        or f"{'上传' if direction == 'upload' else '下载'} {protocol.upper()}"
    )
    job.protocol = protocol
    job.direction = direction
    job.remote_path = prepared["remote_path"]
    job.local_dir = str(root)
    job.port = getattr(payload, "port", None)
    job.concurrency = clamp_task_concurrency(payload.concurrency, default=5)
    job.username = prepared["login_username"]
    job.password_enc = prepared["password_enc"]
    job.status = "pending"
    job.total_files = 0
    job.total_bytes = 0
    job.transferred_bytes = 0
    job.started_at = None
    job.finished_at = None
    job.heartbeat_at = None
    job.message = ""

    _add_transfer_targets(
        db,
        job,
        prepared["devices"],
        direction,
        prepared["remote_path"],
        stored_paths,
        root,
    )
    db.commit()
    db.refresh(job)
    _refresh_job(db, job.id)
    db.expire(job, ["targets"])
    db.refresh(job)
    return job