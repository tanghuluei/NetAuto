"""文件传输：支持 FTP / SCP / SFTP / TFTP，上传与下载双向。

设计要点：
- 一个作业（TransferJob）对应一次「协议 + 方向 + 文件 + 设备集合」的传输；
- 每个「设备 × 文件」是一条 TransferTarget，独立记录进度、速率与结果；
- 传输线程直接写库，前端轮询读取，因此不需要 SSE。
"""

import os
import posixpath
import shlex
import shutil
import socket
import struct
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.crypto import decrypt_value
from app.core.db import SessionLocal
from app.drivers.ssh_compat import ensure_legacy_ssh_algorithms
from app.models import Device, TransferJob, TransferTarget
from app.models.base import utcnow

CHUNK = 64 * 1024
DEFAULT_PORTS = {"sftp": 22, "scp": 22, "ftp": 21, "tftp": 69}


def transfer_root() -> Path:
    root = get_settings().data_path / "transfers"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _fmt_size(size: int) -> str:
    value = float(size or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.0f}{unit}" if unit == "B" else f"{value:.1f}{unit}"
        value /= 1024
    return f"{value:.1f}TB"


class _Progress:
    """把传输字节数限频写回数据库，同时计算瞬时速率。"""

    def __init__(self, target_id: int, total: int) -> None:
        self.target_id = target_id
        self.total = max(int(total or 0), 0)
        self._last_at = 0.0
        self._last_bytes = 0
        self._last_write = 0.0

    def __call__(self, transferred: int) -> None:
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
            target = db.get(TransferTarget, self.target_id)
            if target is not None:
                target.transferred = transferred
                target.speed = round(speed, 1)
                db.commit()
        except Exception:
            db.rollback()
        finally:
            db.close()


def _device_credentials(device: Device) -> tuple[str, str, str]:
    if not device.username or not device.password_enc:
        raise RuntimeError("设备未配置登录账号或密码")
    return device.username, decrypt_value(device.password_enc), ""


def _port_for(device: Device, protocol: str) -> int:
    if protocol in ("sftp", "scp"):
        return device.port or 22
    return DEFAULT_PORTS.get(protocol, 22)


# ---------------------------------------------------------------- SFTP


def _sftp_client(device: Device, protocol: str, override_port: int | None = None):
    import paramiko

    ensure_legacy_ssh_algorithms()
    username, password, _ = _device_credentials(device)
    port = override_port or _port_for(device, protocol)
    transport = paramiko.Transport((device.host, port))
    transport.banner_timeout = 20
    transport.connect(username=username, password=password)
    return transport, paramiko.SFTPClient.from_transport(transport)


def _sftp_put(device, local, remote, progress, override_port=None) -> None:
    transport, sftp = _sftp_client(device, "sftp", override_port)
    try:
        sftp.put(local, remote, callback=lambda done, total: progress(done))
    finally:
        sftp.close()
        transport.close()


def _sftp_get(device, remote, local, progress, override_port=None) -> None:
    transport, sftp = _sftp_client(device, "sftp", override_port)
    try:
        sftp.get(remote, local, callback=lambda done, total: progress(done))
    finally:
        sftp.close()
        transport.close()


def _sftp_stat(device, remote, override_port=None) -> int:
    transport, sftp = _sftp_client(device, "sftp", override_port)
    try:
        return int(sftp.stat(remote).st_size or 0)
    finally:
        sftp.close()
        transport.close()


# ---------------------------------------------------------------- SCP


def _scp_transport(device: Device, override_port: int | None = None):
    import paramiko

    ensure_legacy_ssh_algorithms()
    username, password, _ = _device_credentials(device)
    port = override_port or _port_for(device, "scp")
    transport = paramiko.Transport((device.host, port))
    transport.banner_timeout = 20
    transport.connect(username=username, password=password)
    return transport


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


def _scp_put(device, local, remote, progress, override_port=None) -> None:
    size = os.path.getsize(local)
    name = os.path.basename(local)
    remote_dir = posixpath.dirname(remote.rstrip("/")) or "."
    transport = _scp_transport(device, override_port)
    try:
        chan = transport.open_session()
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
        chan.sendall(b"\x00")
        _scp_expect_ok(chan)
        chan.close()
    finally:
        transport.close()


def _scp_get(device, remote, local, progress, override_port=None) -> None:
    transport = _scp_transport(device, override_port)
    try:
        chan = transport.open_session()
        chan.exec_command("scp -f " + shlex.quote(remote))
        chan.sendall(b"\x00")
        line = b""
        while True:
            ch = chan.recv(1)
            if not ch:
                raise RuntimeError("SCP 会话意外关闭")
            if ch == b"\n":
                break
            line += ch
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
        _scp_expect_ok(chan)
        chan.sendall(b"\x00")
        chan.close()
    finally:
        transport.close()


# ---------------------------------------------------------------- FTP


def _ftp_connect(device: Device, override_port: int | None = None):
    from ftplib import FTP

    username, password, _ = _device_credentials(device)
    ftp = FTP()
    ftp.connect(device.host, override_port or _port_for(device, "ftp"), timeout=30)
    ftp.login(username, password)
    return ftp


def _ftp_put(device, local, remote, progress, override_port=None) -> None:
    ftp = _ftp_connect(device, override_port)
    sent = 0
    try:
        with open(local, "rb") as handle:
            def _cb(block):
                nonlocal sent
                sent += len(block)
                progress(sent)

            ftp.storbinary("STOR " + remote, handle, blocksize=CHUNK, callback=_cb)
    finally:
        try:
            ftp.quit()
        except Exception:
            ftp.close()


def _ftp_get(device, remote, local, progress, override_port=None) -> None:
    ftp = _ftp_connect(device, override_port)
    received = 0
    try:
        with open(local, "wb") as handle:
            def _cb(block):
                nonlocal received
                handle.write(block)
                received += len(block)
                progress(received)

            ftp.retrbinary("RETR " + remote, _cb, blocksize=CHUNK)
    finally:
        try:
            ftp.quit()
        except Exception:
            ftp.close()


def _ftp_size(device, remote, override_port=None) -> int:
    ftp = _ftp_connect(device, override_port)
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


def _tftp_put(device, local, remote, progress, override_port=None) -> None:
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
                try:
                    sock.recvfrom(1024)
                except socket.timeout:
                    pass
                break
    finally:
        sock.close()


def _tftp_get(device, remote, local, progress, override_port=None) -> None:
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
    finally:
        sock.close()


# ---------------------------------------------------------------- 调度


def _stat_remote(device, protocol: str, remote: str, override_port) -> int:
    try:
        if protocol == "sftp":
            return _sftp_stat(device, remote, override_port)
        if protocol == "ftp":
            return _ftp_size(device, remote, override_port)
    except Exception:
        return 0
    return 0


def _run_target(target_id: int) -> None:
    db = SessionLocal()
    target: TransferTarget | None = None
    try:
        target = db.get(TransferTarget, target_id)
        if target is None or target.status != "pending":
            return
        job = db.get(TransferJob, target.job_id)
        if job is None:
            return
        if job.status == "cancelled":
            target.status = "skipped"
            target.message = "作业已取消"
            db.commit()
            return

        device = db.get(Device, target.device_id) if target.device_id else None
        if device is None:
            raise RuntimeError("目标设备不存在或已被删除")

        target.status = "running"
        target.started_at = utcnow()
        target.transferred = 0
        target.speed = 0.0
        db.commit()

        protocol = job.protocol
        override_port = getattr(job, "port", None) or None
        if job.direction == "download":
            size = _stat_remote(device, protocol, target.remote_path, override_port)
            if size:
                target.file_size = size
                db.commit()

        progress = _Progress(target.id, target.file_size or 0)
        os.makedirs(os.path.dirname(target.local_path) or ".", exist_ok=True)

        if job.direction == "upload":
            if protocol == "sftp":
                _sftp_put(device, target.local_path, target.remote_path, progress, override_port)
            elif protocol == "scp":
                _scp_put(device, target.local_path, target.remote_path, progress, override_port)
            elif protocol == "ftp":
                _ftp_put(device, target.local_path, target.remote_path, progress, override_port)
            elif protocol == "tftp":
                _tftp_put(device, target.local_path, target.remote_path, progress, override_port)
            else:
                raise RuntimeError(f"不支持的协议: {protocol}")
        else:
            if protocol == "sftp":
                _sftp_get(device, target.remote_path, target.local_path, progress, override_port)
            elif protocol == "scp":
                _scp_get(device, target.remote_path, target.local_path, progress, override_port)
            elif protocol == "ftp":
                _ftp_get(device, target.remote_path, target.local_path, progress, override_port)
            elif protocol == "tftp":
                _tftp_get(device, target.remote_path, target.local_path, progress, override_port)
            else:
                raise RuntimeError(f"不支持的协议: {protocol}")
            if not target.file_size and os.path.exists(target.local_path):
                target.file_size = os.path.getsize(target.local_path)

        target.transferred = target.file_size or target.transferred
        target.status = "success"
        target.finished_at = utcnow()
        target.message = f"传输完成（{_fmt_size(target.transferred)}）"
        device.status = "online"
        device.last_seen_at = utcnow()
        db.commit()
    except Exception as exc:
        if target is not None:
            try:
                target.status = "failed"
                target.message = str(exc)
                target.finished_at = utcnow()
                target.speed = 0.0
                db.commit()
            except Exception:
                db.rollback()
    finally:
        if target is not None:
            try:
                _refresh_job(db, target.job_id)
            except Exception:
                db.rollback()
        db.close()


def _refresh_job(db: Session, job_id: int) -> None:
    job = db.get(TransferJob, job_id)
    if job is None:
        return
    targets = db.query(TransferTarget).filter(TransferTarget.job_id == job_id).all()
    if not targets:
        return
    job.total_files = len(targets)
    job.total_bytes = sum(t.file_size or 0 for t in targets)
    job.transferred_bytes = sum(
        (t.file_size if t.status == "success" and t.file_size else t.transferred) or 0
        for t in targets
    )
    statuses = {t.status for t in targets}
    if statuses & {"pending", "running"}:
        job.status = "running"
    elif job.status == "cancelled":
        pass
    elif statuses == {"success"}:
        job.status = "success"
        job.finished_at = job.finished_at or utcnow()
    elif "success" in statuses:
        job.status = "partial"
        job.finished_at = job.finished_at or utcnow()
    else:
        job.status = "failed"
        job.finished_at = job.finished_at or utcnow()
    failed = [t for t in targets if t.status == "failed"]
    if failed and not (statuses & {"pending", "running"}):
        job.message = f"{len(failed)} 个文件传输失败：" + "；".join(
            f"{t.device_name or t.device_host} {t.file_name}: {t.message}"
            for t in failed[:5]
        )
    db.commit()


def run_transfer_job(job_id: int) -> None:
    db = SessionLocal()
    try:
        job = db.get(TransferJob, job_id)
        if job is None or job.status == "cancelled":
            return
        if job.status != "running":
            job.status = "running"
            job.started_at = job.started_at or utcnow()
            db.commit()
        target_ids = [
            row[0]
            for row in db.query(TransferTarget.id)
            .filter(
                TransferTarget.job_id == job_id,
                TransferTarget.status == "pending",
            )
            .all()
        ]
        concurrency = max(1, min(int(job.concurrency or 5), 32))
        if not target_ids:
            _refresh_job(db, job_id)
            return
        with ThreadPoolExecutor(
            max_workers=min(concurrency, len(target_ids)),
            thread_name_prefix=f"transfer-{job_id}",
        ) as pool:
            futures = [pool.submit(_run_target, tid) for tid in target_ids]
            for future in as_completed(futures):
                try:
                    future.result()
                except Exception:
                    pass
        _refresh_job(db, job_id)
    except Exception:
        try:
            job = db.get(TransferJob, job_id)
            if job is not None:
                job.status = "failed"
                job.message = traceback.format_exc()[-2000:]
                job.finished_at = utcnow()
                db.commit()
        except Exception:
            db.rollback()
    finally:
        db.close()


def create_transfer_job(
    db: Session, payload, username: str, upload_paths: list[str] | None = None
) -> TransferJob:
    devices = (
        db.query(Device).filter(Device.id.in_(payload.device_ids or [])).order_by(Device.id).all()
    )
    if not devices:
        raise ValueError("请至少选择一台目标设备")

    direction = payload.direction
    protocol = payload.protocol
    remote_path = (payload.remote_path or "").strip()
    if not remote_path:
        raise ValueError("请填写远程路径")

    if direction == "upload":
        local_paths = [p for p in (upload_paths or []) if p and os.path.isfile(p)]
        if not local_paths:
            raise ValueError("请选择要上传的文件")
    else:
        local_paths = []

    job = TransferJob(
        name=(payload.name or "").strip()
        or f"{'上传' if direction == 'upload' else '下载'} {protocol.upper()}",
        protocol=protocol,
        direction=direction,
        remote_path=remote_path,
        local_dir="",
        port=getattr(payload, "port", None),
        concurrency=payload.concurrency,
        status="pending",
        created_by=username,
    )
    db.add(job)
    db.flush()

    root = transfer_root() / str(job.id)
    root.mkdir(parents=True, exist_ok=True)
    job.local_dir = str(root)
    if direction == "upload":
        # 浏览器上传的临时文件移动到作业目录，避免临时目录被清理后传输失败
        stored_paths: list[str] = []
        used_names: set[str] = set()
        for source in local_paths:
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
    else:
        for device in devices:
            local_dir = root / f"device-{device.id}"
            db.add(
                TransferTarget(
                    job_id=job.id,
                    device_id=device.id,
                    device_name=device.name,
                    device_host=device.host,
                    file_name=posixpath.basename(remote_path.rstrip("/")),
                    local_path=str(local_dir / posixpath.basename(remote_path.rstrip("/"))),
                    remote_path=remote_path,
                    file_size=0,
                    status="pending",
                )
            )
    db.commit()
    db.refresh(job)
    _refresh_job(db, job.id)
    db.refresh(job)
    return job


def cancel_job(db: Session, job: TransferJob) -> TransferJob:
    if job.status in ("success", "failed", "partial", "cancelled"):
        return job
    job.status = "cancelled"
    job.message = "作业已被手动取消"
    job.finished_at = utcnow()
    db.query(TransferTarget).filter(
        TransferTarget.job_id == job.id, TransferTarget.status == "pending"
    ).update(
        {"status": "skipped", "message": "作业已取消", "finished_at": utcnow()},
        synchronize_session=False,
    )
    db.commit()
    db.refresh(job)
    return job
