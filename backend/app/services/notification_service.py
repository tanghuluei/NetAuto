"""外部通知服务：渠道配置管理、消息发送与发送记录。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import smtplib
import time
from email.message import EmailMessage
from typing import Any

import httpx
from sqlalchemy.orm import Session

from app.core.crypto import decrypt_value, encrypt_value
from app.core.db import SessionLocal
from app.models import NotificationChannel, NotificationLog
from app.models.base import utcnow

logger = logging.getLogger(__name__)

CHANNEL_TYPES = ("email", "webhook", "wecom", "dingtalk", "feishu")

# 各渠道需要加密保存的敏感字段
SECRET_FIELDS: dict[str, tuple[str, ...]] = {
    "email": ("password",),
    "webhook": ("secret",),
    "wecom": ("webhook_url",),
    "dingtalk": ("webhook_url", "secret"),
    "feishu": ("webhook_url", "secret"),
}

# 各渠道允许保存的配置字段，其他未知字段忽略
CONFIG_FIELDS: dict[str, tuple[str, ...]] = {
    "email": (
        "smtp_host",
        "smtp_port",
        "encryption",
        "username",
        "password",
        "sender",
        "recipients",
        "subject_prefix",
    ),
    "webhook": ("url", "secret", "headers", "method"),
    "wecom": ("webhook_url",),
    "dingtalk": ("webhook_url", "secret", "at_mobiles"),
    "feishu": ("webhook_url", "secret"),
}


def default_config(channel_type: str) -> dict[str, Any]:
    if channel_type == "email":
        return {
            "smtp_host": "",
            "smtp_port": 25,
            "encryption": "none",
            "username": "",
            "password": "",
            "sender": "",
            "recipients": "",
            "subject_prefix": "[NetAuto]",
        }
    if channel_type == "webhook":
        return {"url": "", "secret": "", "headers": "", "method": "POST"}
    if channel_type == "wecom":
        return {"webhook_url": ""}
    if channel_type == "dingtalk":
        return {"webhook_url": "", "secret": "", "at_mobiles": ""}
    return {"webhook_url": "", "secret": ""}


def _decrypt_secret(value: Any) -> Any:
    if not value:
        return ""
    try:
        return decrypt_value(str(value))
    except Exception:
        logger.exception("解密通知渠道密钥失败")
        return ""


def decrypt_channel_config(channel: NotificationChannel) -> dict[str, Any]:
    channel_type = channel.channel_type
    raw = channel.config if isinstance(channel.config, dict) else {}
    result = {**default_config(channel_type), **raw}
    for field in SECRET_FIELDS.get(channel_type, ()):
        result[field] = _decrypt_secret(raw.get(field))
    return result


def public_channel_config(channel: NotificationChannel) -> dict[str, Any]:
    """返回给前端的渠道配置：敏感字段不返回明文，只给出是否已配置标记。"""
    config = decrypt_channel_config(channel)
    flags: dict[str, bool] = {}
    public = {**default_config(channel.channel_type), **config}
    for field in SECRET_FIELDS.get(channel.channel_type, ()):
        flags[field] = bool(config.get(field))
        public[field] = ""
    return {"config": public, "secret_flags": flags}


def serialize_channel(channel: NotificationChannel) -> dict[str, Any]:
    public = public_channel_config(channel)
    return {
        "id": channel.id,
        "name": channel.name,
        "channel_type": channel.channel_type,
        "enabled": bool(channel.enabled),
        "config": public["config"],
        "secret_flags": public["secret_flags"],
        "description": channel.description or "",
        "created_at": channel.created_at,
        "updated_at": channel.updated_at,
    }


def _normalize_headers(value: Any) -> str:
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False)
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError("自定义请求头必须是合法 JSON 对象") from exc
    if not isinstance(parsed, dict):
        raise ValueError("自定义请求头必须是 JSON 对象")
    return json.dumps(parsed, ensure_ascii=False)


def _validate_outbound_url(url: str) -> None:
    """校验出站 Webhook 地址：仅允许 http/https，拒绝回环/链路本地/组播/保留地址，降低 SSRF 风险。

    内网私有地址（10/172.16/192.168）保留放行以兼容企业内网 Webhook。
    """
    text = str(url or "").strip()
    parsed = urlparse(text)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("Webhook 地址必须以 http:// 或 https:// 开头且包含主机名")
    host = parsed.hostname
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80))
    except OSError as exc:
        raise ValueError(f"Webhook 地址主机无法解析：{host}") from exc
    for family, _, _, _, sockaddr in infos:
        ip = ipaddress.ip_address(sockaddr[0])
        if (
            ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_unspecified
            or ip.is_reserved
        ):
            raise ValueError(f"Webhook 地址不允许指向受限地址：{ip}")


def normalize_channel_config(
    channel_type: str,
    incoming: dict[str, Any] | None,
    existing: NotificationChannel | None = None,
) -> dict[str, Any]:
    incoming = incoming or {}
    existing_plain = decrypt_channel_config(existing) if existing is not None else {}
    config = {**default_config(channel_type)}
    if existing is not None and existing.channel_type == channel_type:
        config.update(existing_plain)
    for field in CONFIG_FIELDS[channel_type]:
        if field not in incoming:
            continue
        value = incoming.get(field)
        if field in SECRET_FIELDS[channel_type]:
            # 敏感字段留空表示保持原值，避免编辑其他参数时误清空
            if value in (None, ""):
                continue
            config[field] = str(value)
            continue
        config[field] = value
    if channel_type == "email":
        config["smtp_host"] = str(config.get("smtp_host") or "").strip()
        try:
            config["smtp_port"] = int(config.get("smtp_port") or 25)
        except (TypeError, ValueError) as exc:
            raise ValueError("SMTP 端口必须是整数") from exc
        if not 1 <= config["smtp_port"] <= 65535:
            raise ValueError("SMTP 端口必须在 1-65535 之间")
        encryption = str(config.get("encryption") or "none").lower()
        if encryption not in ("none", "ssl", "starttls"):
            raise ValueError("加密方式仅支持 none / ssl / starttls")
        config["encryption"] = encryption
        for field in ("username", "sender", "recipients", "subject_prefix"):
            config[field] = str(config.get(field) or "").strip()
        if not config["smtp_host"]:
            raise ValueError("请填写 SMTP 服务器地址")
        if not config["sender"]:
            raise ValueError("请填写发件人邮箱")
        recipients = _parse_recipients(config["recipients"])
        if not recipients:
            raise ValueError("请填写收件人邮箱")
        config["recipients"] = ",".join(recipients)
    elif channel_type == "webhook":
        config["url"] = str(config.get("url") or "").strip()
        if not config["url"].startswith(("http://", "https://")):
            raise ValueError("Webhook 地址必须以 http:// 或 https:// 开头")
        config["method"] = str(config.get("method") or "POST").upper()
        if config["method"] not in ("POST", "PUT"):
            raise ValueError("Webhook 请求方法仅支持 POST 或 PUT")
        config["headers"] = _normalize_headers(config.get("headers"))
        config["secret"] = str(config.get("secret") or "")
    else:
        config["webhook_url"] = str(config.get("webhook_url") or "").strip()
        if not config["webhook_url"].startswith(("http://", "https://")):
            raise ValueError("机器人 Webhook 地址必须以 http:// 或 https:// 开头")
        if channel_type in ("dingtalk", "feishu"):
            config["secret"] = str(config.get("secret") or "")
        if channel_type == "dingtalk":
            config["at_mobiles"] = str(config.get("at_mobiles") or "").strip()
    # 落库前仅保留允许字段，并对敏感字段加密
    stored = {field: config.get(field, "") for field in CONFIG_FIELDS[channel_type]}
    for field in SECRET_FIELDS[channel_type]:
        value = stored.get(field)
        stored[field] = encrypt_value(str(value)) if value else ""
    return stored


def save_channel(
    db: Session,
    payload: dict[str, Any],
    *,
    channel: NotificationChannel | None = None,
) -> NotificationChannel:
    name = str(payload.get("name") or "").strip()
    if not name:
        raise ValueError("请填写渠道名称")
    duplicate = db.query(NotificationChannel).filter(NotificationChannel.name == name).first()
    if duplicate is not None and (channel is None or duplicate.id != channel.id):
        raise ValueError("渠道名称已存在")
    channel_type = str(payload.get("channel_type") or "webhook")
    if channel_type not in CHANNEL_TYPES:
        raise ValueError("不支持的通知渠道类型")
    if channel is None:
        channel = NotificationChannel()
        db.add(channel)
    elif channel.channel_type != channel_type:
        # 切换渠道类型时丢弃旧类型配置，避免残留敏感密文被复用
        channel.config = {}
    stored_config = normalize_channel_config(channel_type, payload.get("config"), channel)
    channel.name = name
    channel.channel_type = channel_type
    channel.enabled = bool(payload.get("enabled", True))
    channel.config = stored_config
    channel.description = str(payload.get("description") or "").strip()
    db.commit()
    db.refresh(channel)
    return channel


def serialize_log(log: NotificationLog) -> dict[str, Any]:
    return {
        "id": log.id,
        "channel_id": log.channel_id,
        "channel_name": log.channel_name or "",
        "channel_type": log.channel_type or "",
        "title": log.title or "",
        "content": log.content or "",
        "status": log.status,
        "error": log.error or "",
        "response": log.response or "",
        "created_by": log.created_by or "",
        "created_at": log.created_at,
        "finished_at": log.finished_at,
        "heartbeat_at": log.heartbeat_at,
    }


def _parse_recipients(value: Any) -> list[str]:
    if isinstance(value, (list, tuple)):
        raw_parts = [str(item) for item in value]
    else:
        text = str(value or "").replace("，", ",").replace(";", ",").replace("\n", ",")
        raw_parts = text.split(",")
    return [part.strip() for part in raw_parts if part.strip()]


def _body_preview(response: httpx.Response) -> str:
    text = response.text or ""
    return text[:2000]


def _check_bot_response(response: httpx.Response) -> tuple[bool, str]:
    if response.status_code < 200 or response.status_code >= 300:
        return False, f"HTTP {response.status_code}: {_body_preview(response)}"
    try:
        data = response.json()
    except Exception:
        return True, _body_preview(response)
    if isinstance(data, dict):
        # 企微 / 钉钉返回 errcode，飞书返回 code 或 StatusCode
        for key in ("errcode", "code", "StatusCode"):
            if key in data and int(data.get(key) or 0) != 0:
                message = data.get("errmsg") or data.get("msg") or data.get("StatusMessage") or _body_preview(response)
                return False, f"{key}={data.get(key)}: {message}"
    return True, _body_preview(response)


def send_channel_message(channel: NotificationChannel, title: str, content: str) -> tuple[bool, str, str]:
    """实际发送通知消息，返回 (是否成功, 响应内容, 错误原因)。"""
    config = decrypt_channel_config(channel)
    channel_type = channel.channel_type
    try:
        if channel_type == "email":
            return _send_email(config, title, content)
        if channel_type == "webhook":
            return _send_webhook(config, title, content)
        if channel_type == "wecom":
            return _send_wecom(config, title, content)
        if channel_type == "dingtalk":
            return _send_dingtalk(config, title, content)
        if channel_type == "feishu":
            return _send_feishu(config, title, content)
        return False, "", f"未知通知渠道类型：{channel_type}"
    except Exception as exc:
        logger.exception("发送外部通知失败: %s (%s)", channel.name, channel_type)
        return False, "", str(exc)


def _send_email(config: dict[str, Any], title: str, content: str) -> tuple[bool, str, str]:
    host = str(config.get("smtp_host") or "")
    port = int(config.get("smtp_port") or 25)
    encryption = str(config.get("encryption") or "none").lower()
    username = str(config.get("username") or "")
    password = str(config.get("password") or "")
    sender = str(config.get("sender") or username)
    recipients = _parse_recipients(config.get("recipients"))
    prefix = str(config.get("subject_prefix") or "").strip()
    subject = f"{prefix} {title}".strip() if prefix else title
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = sender
    message["To"] = ", ".join(recipients)
    message.set_content(content)
    if encryption == "ssl":
        with smtplib.SMTP_SSL(host, port, timeout=20) as smtp:
            if username:
                smtp.login(username, password)
            smtp.send_message(message, from_addr=sender, to_addrs=recipients)
    else:
        with smtplib.SMTP(host, port, timeout=20) as smtp:
            if encryption == "starttls":
                smtp.starttls()
            if username:
                smtp.login(username, password)
            smtp.send_message(message, from_addr=sender, to_addrs=recipients)
    return True, "邮件已发送", ""


def _send_webhook(config: dict[str, Any], title: str, content: str) -> tuple[bool, str, str]:
    url = str(config.get("url") or "")
    method = str(config.get("method") or "POST").upper()
    headers: dict[str, str] = {"Content-Type": "application/json"}
    raw_headers = str(config.get("headers") or "").strip()
    if raw_headers:
        parsed = json.loads(raw_headers)
        if isinstance(parsed, dict):
            headers.update({str(k): str(v) for k, v in parsed.items()})
    body = json.dumps(
        {"title": title, "content": content, "source": "NetAuto"},
        ensure_ascii=False,
    ).encode("utf-8")
    secret = str(config.get("secret") or "")
    if secret:
        signature = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
        headers.setdefault("X-NetAuto-Signature", f"sha256={signature}")
    with httpx.Client(timeout=20) as client:
        response = client.request(method, url, content=body, headers=headers)
    ok = 200 <= response.status_code < 300
    preview = _body_preview(response)
    if not ok:
        return False, preview, f"Webhook 返回 HTTP {response.status_code}"
    return True, preview, ""


def _send_wecom(config: dict[str, Any], title: str, content: str) -> tuple[bool, str, str]:
    url = str(config.get("webhook_url") or "")
    payload = {
        "msgtype": "markdown",
        "markdown": {"content": f"### {title}\n{content}"},
    }
    with httpx.Client(timeout=20) as client:
        response = client.post(url, json=payload)
    ok, message = _check_bot_response(response)
    return ok, message if ok else "", "" if ok else message


def _send_dingtalk(config: dict[str, Any], title: str, content: str) -> tuple[bool, str, str]:
    url = str(config.get("webhook_url") or "")
    secret = str(config.get("secret") or "")
    if secret:
        timestamp = str(round(time.time() * 1000))
        string_to_sign = f"{timestamp}\n{secret}".encode("utf-8")
        sign = base64.b64encode(
            hmac.new(secret.encode("utf-8"), string_to_sign, hashlib.sha256).digest()
        ).decode("utf-8")
        separator = "&" if "?" in url else "?"
        url = f"{url}{separator}timestamp={timestamp}&sign={sign}"
    payload: dict[str, Any] = {
        "msgtype": "markdown",
        "markdown": {"title": title, "text": f"### {title}\n{content}"},
    }
    mobiles = _parse_recipients(config.get("at_mobiles"))
    if mobiles:
        payload["at"] = {"atMobiles": mobiles, "isAtAll": False}
    with httpx.Client(timeout=20) as client:
        response = client.post(url, json=payload)
    ok, message = _check_bot_response(response)
    return ok, message if ok else "", "" if ok else message


def _send_feishu(config: dict[str, Any], title: str, content: str) -> tuple[bool, str, str]:
    url = str(config.get("webhook_url") or "")
    payload: dict[str, Any] = {
        "msg_type": "text",
        "content": {"text": f"{title}\n{content}"},
    }
    secret = str(config.get("secret") or "")
    if secret:
        timestamp = str(int(time.time()))
        string_to_sign = f"{timestamp}\n{secret}".encode("utf-8")
        sign = base64.b64encode(
            hmac.new(string_to_sign, b"", hashlib.sha256).digest()
        ).decode("utf-8")
        payload["timestamp"] = timestamp
        payload["sign"] = sign
    with httpx.Client(timeout=20) as client:
        response = client.post(url, json=payload)
    ok, message = _check_bot_response(response)
    return ok, message if ok else "", "" if ok else message


def create_send_log(
    db: Session,
    channel: NotificationChannel,
    title: str,
    content: str,
    created_by: str = "",
) -> NotificationLog:
    log = NotificationLog(
        channel_id=channel.id,
        channel_name=channel.name,
        channel_type=channel.channel_type,
        title=title,
        content=content,
        status="pending",
        created_by=created_by,
    )
    db.add(log)
    db.commit()
    db.refresh(log)
    return log


def execute_send_log(log_id: int) -> None:
    """后台执行通知发送并回写发送记录。

    原子抢占 pending/queued -> running，重复派发时仅发送一次；
    异常处理先回滚失效事务，再使用独立更新把失败状态落库，避免记录长期停留 pending。
    """
    from app.services.task_heartbeat import TaskHeartbeat

    db = SessionLocal()
    heartbeat: TaskHeartbeat | None = None
    try:
        log = db.get(NotificationLog, log_id)
        if log is None:
            return
        claimed = (
            db.query(NotificationLog)
            .filter(
                NotificationLog.id == log_id,
                NotificationLog.status.in_(("pending", "queued")),
            )
            .update(
                {NotificationLog.status: "running", NotificationLog.error: ""},
                synchronize_session=False,
            )
            == 1
        )
        db.commit()
        if not claimed:
            return
        db.refresh(log)
        heartbeat = TaskHeartbeat(NotificationLog, log_id)
        heartbeat.start()
        channel = db.get(NotificationChannel, log.channel_id) if log.channel_id else None
        if channel is None:
            db.query(NotificationLog).filter(
                NotificationLog.id == log_id, NotificationLog.status == "running"
            ).update(
                {
                    NotificationLog.status: "failed",
                    NotificationLog.error: "通知渠道不存在或已被删除",
                    NotificationLog.finished_at: utcnow(),
                },
                synchronize_session=False,
            )
            db.commit()
            return
        if not channel.enabled:
            db.query(NotificationLog).filter(
                NotificationLog.id == log_id, NotificationLog.status == "running"
            ).update(
                {
                    NotificationLog.status: "failed",
                    NotificationLog.error: "通知渠道已停用",
                    NotificationLog.finished_at: utcnow(),
                },
                synchronize_session=False,
            )
            db.commit()
            return
        # 发送前二次校验目标地址，防止渠道配置保存后被修改为受限地址
        try:
            config = decrypt_channel_config(channel)
            if channel.channel_type == "webhook":
                _validate_outbound_url(str(config.get("url") or ""))
            elif channel.channel_type in ("wecom", "dingtalk", "feishu"):
                _validate_outbound_url(str(config.get("webhook_url") or ""))
        except ValueError as exc:
            ok, response, error = False, "", str(exc)
        else:
            ok, response, error = send_channel_message(channel, log.title, log.content)
        db.query(NotificationLog).filter(
            NotificationLog.id == log_id, NotificationLog.status == "running"
        ).update(
            {
                NotificationLog.status: "success" if ok else "failed",
                NotificationLog.response: str(response or "")[:4000],
                NotificationLog.error: str(error or "")[:4000],
                NotificationLog.finished_at: utcnow(),
            },
            synchronize_session=False,
        )
        db.commit()
    except Exception as exc:
        logger.exception("执行外部通知发送任务失败: %s", log_id)
        try:
            db.rollback()
            db.query(NotificationLog).filter(
                NotificationLog.id == log_id,
                func.coalesce(NotificationLog.status, "") == "running",
            ).update(
                {
                    NotificationLog.status: "failed",
                    NotificationLog.error: str(exc)[:4000],
                    NotificationLog.finished_at: utcnow(),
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
