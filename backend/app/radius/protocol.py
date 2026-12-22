"""RADIUS 协议编解码、校验与报文改写（RFC 2865 / 2866 / 3579 / 5997）。

职责：
- 解析 / 构造 Access-Request、Access-Accept / Reject / Challenge、Accounting 报文；
- User-Password 加密解密、CHAP 校验辅助、Message-Authenticator 与 Response Authenticator 校验；
- 外部 RADIUS 代理转发时的标识 / 认证字 / 密码 / CHAP-Challenge / Message-Authenticator 改写；
- 授权策略属性（标准属性与厂商 VSA）打包与展示描述。
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import secrets
import socket
import struct
from typing import Any

from app.radius.constants import (
    ATTR_ACCT_AUTHENTIC,
    ATTR_ACCT_DELAY_TIME,
    ATTR_ACCT_INPUT_GIGAWORDS,
    ATTR_ACCT_INPUT_OCTETS,
    ATTR_ACCT_OUTPUT_GIGAWORDS,
    ATTR_ACCT_OUTPUT_OCTETS,
    ATTR_ACCT_SESSION_TIME,
    ATTR_ACCT_STATUS_TYPE,
    ATTR_ACCT_TERMINATE_CAUSE,
    ATTR_CALLED_STATION_ID,
    ATTR_CALLING_STATION_ID,
    ATTR_CHAP_CHALLENGE,
    ATTR_CHAP_PASSWORD,
    ATTR_CLASS,
    ATTR_EAP_MESSAGE,
    ATTR_FILTER_ID,
    ATTR_FRAMED_IP_ADDRESS,
    ATTR_FRAMED_PROTOCOL,
    ATTR_IDLE_TIMEOUT,
    ATTR_MESSAGE_AUTHENTICATOR,
    ATTR_NAS_IDENTIFIER,
    ATTR_NAS_IP_ADDRESS,
    ATTR_NAS_PORT,
    ATTR_REPLY_MESSAGE,
    ATTR_SERVICE_TYPE,
    ATTR_SESSION_TIMEOUT,
    ATTR_TUNNEL_MEDIUM_TYPE,
    ATTR_TUNNEL_PRIVATE_GROUP_ID,
    ATTR_TUNNEL_TYPE,
    ATTR_USER_NAME,
    ATTR_USER_PASSWORD,
    ATTR_VENDOR_SPECIFIC,
    MAX_PACKET_SIZE,
    RADIUS_ACCESS_ACCEPT,
    RADIUS_ACCESS_CHALLENGE,
    RADIUS_ACCESS_REJECT,
    RADIUS_ACCESS_REQUEST,
    RADIUS_ACCOUNTING_REQUEST,
    RADIUS_ACCOUNTING_RESPONSE,
    RADIUS_ATTR_NAMES,
    RADIUS_STATUS_SERVER,
    VENDOR_ATTR_NAMES,
    VENDOR_IDS,
    VENDOR_LABELS,
)


class RadiusProtocolError(ValueError):
    """RADIUS 报文格式或长度错误。"""


def _pack_raw_attribute(attr_type: int, value: bytes) -> bytes:
    """按原始值精确打包属性，不做截断；用于解析后重签保持报文尺寸不变。"""
    raw = bytes(value)
    if len(raw) > 253:
        raise RadiusProtocolError("RADIUS 属性值超过 253 字节")
    return struct.pack("!BB", attr_type & 0xFF, len(raw) + 2) + raw


def pack_attribute(attr_type: int, value: bytes) -> bytes:
    """打包单个标准属性；超长值截断到 253 字节避免长度字段溢出。"""
    value = bytes(value)[:253]
    return struct.pack("!BB", attr_type & 0xFF, len(value) + 2) + value


def pack_vendor_attribute(vendor: int, attr_type: int, value: bytes) -> bytes:
    """打包 Vendor-Specific(26)：Vendor-Id(4) + Vendor-Type(1) + Vendor-Length(1) + Value。"""
    value = bytes(value)[:247]
    return pack_attribute(
        ATTR_VENDOR_SPECIFIC,
        struct.pack("!I", int(vendor)) + struct.pack("!BB", attr_type & 0xFF, len(value) + 2) + value,
    )


def pack_string(attr_type: int, value: str) -> bytes:
    return pack_attribute(attr_type, str(value).encode("utf-8"))


def pack_uint(attr_type: int, value: int) -> bytes:
    return pack_attribute(attr_type, struct.pack("!I", int(value) & 0xFFFFFFFF))


def pack_ipaddr(attr_type: int, value: str) -> bytes:
    return pack_attribute(attr_type, ipaddress.IPv4Address(value).packed)


def parse_packet(data: bytes) -> dict[str, Any]:
    """解析 RADIUS 报文，返回 code / identifier / authenticator / attributes / raw。"""
    if len(data) < 20:
        raise RadiusProtocolError("RADIUS 报文长度不足 20 字节")
    code, identifier, length = struct.unpack("!BBH", data[:4])
    if length < 20 or length > MAX_PACKET_SIZE or length > len(data):
        raise RadiusProtocolError("RADIUS 报文长度字段不正确")
    raw = bytes(data[:length])
    attributes: list[dict[str, Any]] = []
    index = 20
    while index < length:
        if index + 2 > length:
            raise RadiusProtocolError("RADIUS 属性头部不完整")
        attr_type, attr_len = raw[index], raw[index + 1]
        if attr_len < 2 or index + attr_len > length:
            raise RadiusProtocolError("RADIUS 属性长度不正确")
        attributes.append(
            {"type": attr_type, "value": raw[index + 2 : index + attr_len]}
        )
        index += attr_len
    return {
        "code": code,
        "identifier": identifier,
        "length": length,
        "authenticator": raw[4:20],
        "attributes": attributes,
        "raw": raw,
    }


def first_attribute(packet: dict[str, Any], attr_type: int) -> bytes | None:
    for item in packet.get("attributes", []):
        if item["type"] == attr_type:
            return item["value"]
    return None


def all_attributes(packet: dict[str, Any], attr_type: int) -> list[bytes]:
    return [item["value"] for item in packet.get("attributes", []) if item["type"] == attr_type]


def decode_string(value: bytes | None) -> str:
    if not value:
        return ""
    return bytes(value).decode("utf-8", errors="replace").rstrip("\x00")


def decode_uint(value: bytes | None) -> int | None:
    if value is None:
        return None
    raw = bytes(value)
    if not raw:
        return None
    if len(raw) > 4:
        raw = raw[:4]
    return int.from_bytes(raw, "big")


def decode_ipaddr(value: bytes | None) -> str:
    if value is None or len(value) != 4:
        return ""
    return socket.inet_ntoa(bytes(value))


def decode_chap_password(value: bytes | None) -> tuple[int, str] | None:
    """解析 CHAP-Password(3)：1 字节 CHAP Ident + 16 字节 Response；仅用于诊断展示与校验。"""
    if value is None or len(value) != 17:
        return None
    return value[0], bytes(value[1:]).hex()


def verify_chap_password(
    chap_password: bytes | None, challenge: bytes, password: str
) -> bool:
    """按 RFC 2865 校验 CHAP-Password：MD5(CHAP-Ident + Password + Challenge)。

    说明：内置 RADIUS 的本地账号保存的是不可逆密码哈希，无法反推明文用于 CHAP 校验；
    该函数用于协议测试与后续扩展（如接入可逆凭据或外部联动）。challenge 缺省时应传入
    Request Authenticator。
    """
    if not chap_password or len(chap_password) != 17:
        return False
    ident = bytes(chap_password[:1])
    response = bytes(chap_password[1:])
    digest = hashlib.md5(ident + str(password).encode("utf-8") + bytes(challenge)).digest()
    return hmac.compare_digest(digest, response)


def decode_vendor_attributes(raw: bytes) -> list[dict[str, Any]]:
    """解析标准报文中的 Vendor-Specific 属性，用于审计详情展示。"""
    result: list[dict[str, Any]] = []
    if len(raw) < 6:
        return result
    vendor = int.from_bytes(raw[:4], "big")
    index = 4
    while index + 2 <= len(raw):
        attr_type, attr_len = raw[index], raw[index + 1]
        if attr_len < 2 or index + attr_len > len(raw):
            break
        value = raw[index + 2 : index + attr_len]
        result.append(
            {
                "vendor": vendor,
                "attr": attr_type,
                "name": VENDOR_ATTR_NAMES.get((vendor, attr_type), f"Vendor-{vendor}-Attr-{attr_type}"),
                "value": _describe_attr_value(vendor, attr_type, value),
            }
        )
        index += attr_len
    return result


def _describe_attr_value(vendor: int | None, attr_type: int, value: bytes) -> Any:
    if attr_type in (
        ATTR_NAS_IP_ADDRESS,
        ATTR_FRAMED_IP_ADDRESS,
    ) and len(value) == 4:
        return socket.inet_ntoa(value)
    if attr_type in (
        ATTR_USER_PASSWORD,
        ATTR_CHAP_PASSWORD,
        ATTR_EAP_MESSAGE,
        ATTR_MESSAGE_AUTHENTICATOR,
    ):
        return "<binary>"
    if vendor is not None and attr_type == 29:
        return int.from_bytes(value, "big") if len(value) <= 4 else value.hex()
    if attr_type in (
        ATTR_NAS_PORT,
        ATTR_SERVICE_TYPE,
        ATTR_FRAMED_PROTOCOL,
        ATTR_SESSION_TIMEOUT,
        ATTR_IDLE_TIMEOUT,
        ATTR_ACCT_STATUS_TYPE,
        ATTR_ACCT_DELAY_TIME,
        ATTR_ACCT_INPUT_OCTETS,
        ATTR_ACCT_OUTPUT_OCTETS,
        ATTR_ACCT_AUTHENTIC,
        ATTR_ACCT_SESSION_TIME,
        ATTR_ACCT_TERMINATE_CAUSE,
        ATTR_TUNNEL_TYPE,
        ATTR_TUNNEL_MEDIUM_TYPE,
    ):
        return int.from_bytes(value, "big")
    return decode_string(value)


def describe_attributes(packet: dict[str, Any]) -> list[dict[str, Any]]:
    """把报文属性转换为可供审计详情展示的列表（隐藏密码类二进制内容）。"""
    items: list[dict[str, Any]] = []
    for attr in packet.get("attributes", []):
        attr_type, value = attr["type"], attr["value"]
        if attr_type == ATTR_VENDOR_SPECIFIC:
            for vendor_item in decode_vendor_attributes(value):
                items.append({"type": ATTR_VENDOR_SPECIFIC, **vendor_item})
            continue
        name = RADIUS_ATTR_NAMES.get(attr_type, f"Attr-{attr_type}")
        items.append(
            {
                "type": attr_type,
                "name": name,
                "value": _describe_attr_value(None, attr_type, value),
            }
        )
    return items


def encrypt_user_password(password: str, secret: bytes, authenticator: bytes) -> bytes:
    """RFC 2865 User-Password 加密：16 字节分组异或链。"""
    raw = password.encode("utf-8")[:128]
    padded = raw + b"\x00" * ((16 - len(raw) % 16) % 16)
    # 空密码也按 16 字节全零块加密，保证密文长度为 16 的正整数倍
    if not padded:
        padded = b"\x00" * 16
    result = bytearray()
    previous = authenticator
    for offset in range(0, len(padded), 16):
        block = hashlib.md5(secret + previous).digest()
        chunk = bytes(a ^ b for a, b in zip(padded[offset : offset + 16], block))
        result.extend(chunk)
        previous = chunk
    return bytes(result)


def decrypt_user_password(cipher: bytes | None, secret: bytes, authenticator: bytes) -> str:
    """解密 User-Password；密文长度必须为 16 的倍数，去除末尾填充空字节。"""
    if not cipher or len(cipher) % 16 != 0:
        raise RadiusProtocolError("User-Password 密文长度不正确")
    result = bytearray()
    previous = authenticator
    for offset in range(0, len(cipher), 16):
        block = cipher[offset : offset + 16]
        stream = hashlib.md5(secret + previous).digest()
        result.extend(bytes(a ^ b for a, b in zip(block, stream)))
        previous = block
    return bytes(result).rstrip(b"\x00").decode("utf-8", errors="replace")


def verify_message_authenticator(packet: dict[str, Any], secret: bytes) -> bool:
    """校验请求中的 Message-Authenticator(80)：HMAC-MD5 覆盖整包，属性值按全零计算。

    请求中出现多个 Message-Authenticator 或长度不为 16 字节时按无效处理。
    """
    values = all_attributes(packet, ATTR_MESSAGE_AUTHENTICATOR)
    if not values:
        return True
    if len(values) != 1 or len(values[0]) != 16:
        return False
    body_parts: list[bytes] = []
    for item in packet["attributes"]:
        if item["type"] == ATTR_MESSAGE_AUTHENTICATOR:
            body_parts.append(_pack_raw_attribute(ATTR_MESSAGE_AUTHENTICATOR, b"\x00" * 16))
        else:
            body_parts.append(_pack_raw_attribute(int(item["type"]), bytes(item["value"])))
    body = b"".join(body_parts)
    header = struct.pack("!BBH", packet["code"], packet["identifier"], packet["length"])
    digest = hmac.new(
        secret, header + packet["authenticator"] + body, hashlib.md5
    ).digest()
    return hmac.compare_digest(digest, values[0])


def verify_accounting_authenticator(packet: dict[str, Any], secret: bytes) -> bool:
    """校验 Accounting-Request 的 Request Authenticator。"""
    header = struct.pack("!BBH", packet["code"], packet["identifier"], packet["length"])
    body = packet["raw"][20:]
    expected = hashlib.md5(
        header + (b"\x00" * 16) + body + secret
    ).digest()
    return hmac.compare_digest(packet["authenticator"], expected)


def verify_response_authenticator(
    packet: dict[str, Any], request_authenticator: bytes, secret: bytes
) -> bool:
    """校验 Access-Accept / Reject / Challenge / Accounting-Response 的 Response Authenticator。"""
    header = struct.pack("!BBH", packet["code"], packet["identifier"], packet["length"])
    body = packet["raw"][20:]
    expected = hashlib.md5(
        header + request_authenticator + body + secret
    ).digest()
    return hmac.compare_digest(packet["authenticator"], expected)


def build_status_server_request(
    packet_id: int, secret: bytes, *, nas_identifier: str = "netauto-probe"
) -> tuple[bytes, bytes]:
    """构造 RFC 5997 Status-Server 探测请求，返回 (报文, Request Authenticator)。

    请求必须携带 Message-Authenticator；用于主动 UDP 探测外部 RADIUS 是否在线。
    """
    authenticator = secrets.token_bytes(16)
    attrs = pack_string(ATTR_NAS_IDENTIFIER, nas_identifier)
    body_with_zero = attrs + pack_attribute(
        ATTR_MESSAGE_AUTHENTICATOR, b"\x00" * 16
    )
    header = struct.pack(
        "!BBH",
        RADIUS_STATUS_SERVER,
        int(packet_id) & 0xFF,
        20 + len(body_with_zero),
    )
    digest = hmac.new(
        secret, header + authenticator + body_with_zero, hashlib.md5
    ).digest()
    body = attrs + pack_attribute(ATTR_MESSAGE_AUTHENTICATOR, digest)
    return header + authenticator + body, authenticator


def build_access_request_packet(
    *,
    secret: bytes,
    username: str,
    password: str,
    identifier: int | None = None,
    authenticator: bytes | None = None,
    nas_identifier: str = "netauto-probe",
    nas_ip: str = "",
    calling_station_id: str = "",
    called_station_id: str = "",
    include_message_authenticator: bool = True,
    extra_attributes: list[bytes] | None = None,
) -> dict[str, Any]:
    """构造真实 Access-Request 报文，用于本机 UDP 自测与外部 RADIUS 合成探测。

    返回 {"raw", "identifier", "authenticator"}；User-Password 按 RFC 2865 使用
    Request Authenticator 加密，携带 Message-Authenticator 时按 RFC 3579 计算。
    """
    packet_id = secrets.randbelow(256) if identifier is None else int(identifier) & 0xFF
    request_authenticator = authenticator or secrets.token_bytes(16)
    if len(request_authenticator) != 16:
        raise RadiusProtocolError("Request Authenticator 长度必须为 16 字节")
    attrs: list[bytes] = []
    if username:
        attrs.append(pack_string(ATTR_USER_NAME, username))
    if password:
        attrs.append(
            pack_attribute(
                ATTR_USER_PASSWORD,
                encrypt_user_password(password, secret, request_authenticator),
            )
        )
    if nas_ip:
        try:
            attrs.append(pack_ipaddr(ATTR_NAS_IP_ADDRESS, nas_ip))
        except ValueError:
            pass
    if nas_identifier:
        attrs.append(pack_string(ATTR_NAS_IDENTIFIER, nas_identifier))
    if calling_station_id:
        attrs.append(pack_string(ATTR_CALLING_STATION_ID, calling_station_id))
    if called_station_id:
        attrs.append(pack_string(ATTR_CALLED_STATION_ID, called_station_id))
    if extra_attributes:
        attrs.extend(extra_attributes)
    body = b"".join(attrs)
    if include_message_authenticator:
        zero_body = body + pack_attribute(ATTR_MESSAGE_AUTHENTICATOR, b"\x00" * 16)
        length = 20 + len(zero_body)
        if length > MAX_PACKET_SIZE:
            raise RadiusProtocolError("Access-Request 报文超过最大长度")
        header = struct.pack("!BBH", RADIUS_ACCESS_REQUEST, packet_id, length)
        digest = hmac.new(
            secret, header + request_authenticator + zero_body, hashlib.md5
        ).digest()
        body = body + pack_attribute(ATTR_MESSAGE_AUTHENTICATOR, digest)
    length = 20 + len(body)
    if length > MAX_PACKET_SIZE:
        raise RadiusProtocolError("Access-Request 报文超过最大长度")
    header = struct.pack("!BBH", RADIUS_ACCESS_REQUEST, packet_id, length)
    raw = header + request_authenticator + body
    return {"raw": raw, "identifier": packet_id, "authenticator": request_authenticator}


def build_proxy_access_request(
    packet: dict[str, Any],
    inbound_secret: bytes,
    outbound_secret: bytes,
    *,
    identifier: int | None = None,
    authenticator: bytes | None = None,
) -> dict[str, Any]:
    """把发往平台的 Access-Request 改写为发往外部 RADIUS 的请求。

    - 使用新的 Request Authenticator（及可选新 Identifier）；
    - User-Password 先用平台与 NAS 的共享密钥解密，再用平台与外部服务器的密钥重新加密；
    - CHAP-Password 保持原值，若原请求未携带 CHAP-Challenge，则补充 CHAP-Challenge =
      原 Request Authenticator，保证更换 Request Authenticator 后外部仍能正确校验 CHAP；
    - 若原请求带 Message-Authenticator 或 EAP-Message，按外部密钥重新计算 Message-Authenticator；
    - 其余属性原样透传，确保授权策略仍由外部 RADIUS 判断。
    """
    new_identifier = (
        int(packet["identifier"]) if identifier is None else int(identifier) & 0xFF
    )
    new_authenticator = authenticator or secrets.token_bytes(16)
    original_authenticator = bytes(packet["authenticator"])
    attrs: list[bytes] = []
    ma_present = False
    eap_present = False
    chap_present = False
    chap_challenge_present = False
    for item in packet.get("attributes", []):
        attr_type = int(item["type"])
        value = bytes(item["value"])
        if attr_type == ATTR_MESSAGE_AUTHENTICATOR:
            ma_present = True
            continue
        if attr_type == ATTR_EAP_MESSAGE:
            eap_present = True
        if attr_type == ATTR_CHAP_PASSWORD:
            chap_present = True
        if attr_type == ATTR_CHAP_CHALLENGE:
            chap_challenge_present = True
        if attr_type == ATTR_USER_PASSWORD:
            password = decrypt_user_password(
                value, inbound_secret, original_authenticator
            )
            value = encrypt_user_password(password, outbound_secret, new_authenticator)
        attrs.append(_pack_raw_attribute(attr_type, value))
    if chap_present and not chap_challenge_present:
        # 原 NAS 未单独下发 CHAP-Challenge 时，CHAP 以原 Request Authenticator 作为挑战；
        # 转发更换 Request Authenticator 时显式补充该挑战，避免外部校验失败。
        attrs.append(_pack_raw_attribute(ATTR_CHAP_CHALLENGE, original_authenticator))
    body = b"".join(attrs)
    include_ma = ma_present or eap_present
    if include_ma:
        body_with_zero = body + pack_attribute(
            ATTR_MESSAGE_AUTHENTICATOR, b"\x00" * 16
        )
        length = 20 + len(body_with_zero)
        if length > MAX_PACKET_SIZE:
            raise RadiusProtocolError("代理转发 Access-Request 超过最大长度")
        header = struct.pack(
            "!BBH", RADIUS_ACCESS_REQUEST, new_identifier, length
        )
        digest = hmac.new(
            outbound_secret,
            header + new_authenticator + body_with_zero,
            hashlib.md5,
        ).digest()
        body = body + pack_attribute(ATTR_MESSAGE_AUTHENTICATOR, digest)
    length = 20 + len(body)
    if length > MAX_PACKET_SIZE:
        raise RadiusProtocolError("代理转发 Access-Request 超过最大长度")
    header = struct.pack(
        "!BBH", RADIUS_ACCESS_REQUEST, new_identifier, length
    )
    return {
        "raw": header + new_authenticator + body,
        "identifier": new_identifier,
        "authenticator": new_authenticator,
        "include_message_authenticator": include_ma,
    }


def build_proxy_accounting_request(
    packet: dict[str, Any],
    outbound_secret: bytes,
    *,
    identifier: int | None = None,
) -> dict[str, Any]:
    """把 Accounting-Request 改写为发往外部 RADIUS 的请求并重算 Request Authenticator。"""
    new_identifier = (
        int(packet["identifier"]) if identifier is None else int(identifier) & 0xFF
    )
    body = b"".join(
        _pack_raw_attribute(int(item["type"]), bytes(item["value"]))
        for item in packet.get("attributes", [])
    )
    length = 20 + len(body)
    if length > MAX_PACKET_SIZE:
        raise RadiusProtocolError("代理转发 Accounting-Request 超过最大长度")
    header = struct.pack(
        "!BBH", RADIUS_ACCOUNTING_REQUEST, new_identifier, length
    )
    authenticator = hashlib.md5(
        header + (b"\x00" * 16) + body + outbound_secret
    ).digest()
    return {
        "raw": header + authenticator + body,
        "identifier": new_identifier,
        "authenticator": authenticator,
    }


def response_attributes_for_forward(
    packet: dict[str, Any],
) -> tuple[list[bytes], bool]:
    """提取外部响应中需转发给 NAS 的属性（剔除 Message-Authenticator 由平台重算）。"""
    attrs: list[bytes] = []
    had_ma = False
    for item in packet.get("attributes", []):
        attr_type = int(item["type"])
        if attr_type == ATTR_MESSAGE_AUTHENTICATOR:
            had_ma = True
            continue
        attrs.append(_pack_raw_attribute(attr_type, bytes(item["value"])))
    return attrs, had_ma


def build_response_packet(
    code: int,
    packet_id: int,
    request_authenticator: bytes,
    secret: bytes,
    attributes: list[bytes] | None = None,
    *,
    include_message_authenticator: bool = False,
) -> bytes:
    """构造 Access-Accept / Reject / Challenge 与 Accounting-Response 响应。

    若请求带 Message-Authenticator，则在响应中同样加入并按 RFC 3579：
    先以 Request Authenticator 计算 Message-Authenticator，再计算 Response Authenticator。
    """
    body = b"".join(attributes or [])
    if include_message_authenticator:
        body_with_zero = body + pack_attribute(
            ATTR_MESSAGE_AUTHENTICATOR, b"\x00" * 16
        )
        length = 20 + len(body_with_zero)
        if length > MAX_PACKET_SIZE:
            raise RadiusProtocolError("RADIUS 响应报文超过最大长度")
        header = struct.pack("!BBH", code, int(packet_id) & 0xFF, length)
        digest = hmac.new(
            secret, header + request_authenticator + body_with_zero, hashlib.md5
        ).digest()
        body = body + pack_attribute(ATTR_MESSAGE_AUTHENTICATOR, digest)
    length = 20 + len(body)
    if length > MAX_PACKET_SIZE:
        raise RadiusProtocolError("RADIUS 响应报文超过最大长度")
    header = struct.pack("!BBH", code, int(packet_id) & 0xFF, length)
    response_authenticator = hashlib.md5(
        header + request_authenticator + body + secret
    ).digest()
    return header + response_authenticator + body


def build_accounting_response(
    packet_id: int, request_authenticator: bytes, secret: bytes
) -> bytes:
    """构造 Accounting-Response(5)，无属性。"""
    return build_response_packet(
        RADIUS_ACCOUNTING_RESPONSE,
        packet_id,
        request_authenticator,
        secret,
        [],
        include_message_authenticator=False,
    )


def normalize_custom_attrs(raw: Any) -> list[dict[str, Any]]:
    """校验策略自定义厂商属性配置。

    每项格式：{"vendor": 厂商 ID（0 表示标准属性）, "attr": 属性号 1-255,
              "type": "string" | "integer" | "ipaddr", "value": 属性值}。
    """
    if raw is None or raw == "":
        return []
    if not isinstance(raw, list):
        raise ValueError("自定义厂商属性必须为数组")
    if len(raw) > 32:
        raise ValueError("自定义厂商属性最多 32 项")
    result: list[dict[str, Any]] = []
    for index, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"自定义厂商属性第 {index} 项格式不正确")
        vendor_raw = item.get("vendor", 0)
        try:
            vendor = int(vendor_raw if vendor_raw not in (None, "") else 0)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"自定义厂商属性第 {index} 项厂商 ID 不正确") from exc
        if vendor < 0 or vendor > 0xFFFFFFFF:
            raise ValueError(f"自定义厂商属性第 {index} 项厂商 ID 超出范围")
        try:
            attr = int(item.get("attr"))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"自定义厂商属性第 {index} 项属性号不正确") from exc
        if attr < 1 or attr > 255:
            raise ValueError(f"自定义厂商属性第 {index} 项属性号必须在 1-255 之间")
        attr_type = str(item.get("type") or "string").strip().lower()
        if attr_type not in ("string", "integer", "ipaddr"):
            raise ValueError(
                f"自定义厂商属性第 {index} 项类型仅支持 string / integer / ipaddr"
            )
        raw_value = item.get("value")
        if attr_type == "string":
            value: Any = "" if raw_value is None else str(raw_value)
            max_len = 247 if vendor else 253
            if len(value.encode("utf-8")) > max_len:
                raise ValueError(
                    f"自定义厂商属性第 {index} 项字符串长度不能超过 {max_len} 字节"
                )
        elif attr_type == "integer":
            try:
                value = int(raw_value)
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    f"自定义厂商属性第 {index} 项整数值不正确"
                ) from exc
            if value < 0 or value > 0xFFFFFFFF:
                raise ValueError(
                    f"自定义厂商属性第 {index} 项整数值必须在 0-4294967295 之间"
                )
        else:
            try:
                value = ipaddress.IPv4Address(str(raw_value)).compressed
            except ValueError as exc:
                raise ValueError(
                    f"自定义厂商属性第 {index} 项 IPv4 地址不正确"
                ) from exc
        result.append(
            {"vendor": vendor, "attr": attr, "type": attr_type, "value": value}
        )
    return result


def _encode_custom_attr(item: dict[str, Any]) -> bytes:
    attr_type = int(item["attr"])
    kind = item["type"]
    value = item["value"]
    if kind == "integer":
        raw = struct.pack("!I", int(value) & 0xFFFFFFFF)
    elif kind == "ipaddr":
        raw = ipaddress.IPv4Address(str(value)).packed
    else:
        raw = str(value).encode("utf-8")
    if int(item["vendor"]) > 0:
        return pack_vendor_attribute(int(item["vendor"]), attr_type, raw)
    return pack_attribute(attr_type, raw)


def build_authorization_attributes(
    policy: dict[str, Any] | None, vendor: str
) -> tuple[list[bytes], list[dict[str, Any]]]:
    """按策略与厂商生成 Access-Accept 授权属性。

    返回 (已打包属性列表, 审计展示列表)。VLAN 统一使用 RFC 3580 标准 Tunnel 属性，
    厂商权限等级按厂商 VSA 下发；策略 custom_attrs 最后追加，可用于覆盖未知厂商。
    """
    if not policy:
        return [], []
    packed: list[bytes] = []
    described: list[dict[str, Any]] = []

    def add_standard(attr_type: int, attr_value: bytes, display: Any) -> None:
        packed.append(pack_attribute(attr_type, attr_value))
        described.append(
            {
                "type": attr_type,
                "name": RADIUS_ATTR_NAMES.get(attr_type, f"Attr-{attr_type}"),
                "value": display,
            }
        )

    def add_vendor(vendor_id: int, attr_type: int, attr_value: bytes, display: Any) -> None:
        packed.append(pack_vendor_attribute(vendor_id, attr_type, attr_value))
        described.append(
            {
                "type": ATTR_VENDOR_SPECIFIC,
                "vendor": vendor_id,
                "vendor_name": next(
                    (label for key, label in VENDOR_LABELS.items() if VENDOR_IDS.get(key) == vendor_id),
                    str(vendor_id),
                ),
                "attr": attr_type,
                "name": VENDOR_ATTR_NAMES.get(
                    (vendor_id, attr_type),
                    f"Vendor-{vendor_id}-Attr-{attr_type}",
                ),
                "value": display,
            }
        )

    privilege = max(0, min(int(policy.get("privilege") or 0), 15))
    vlan_id = int(policy.get("vlan_id") or 0)
    filter_id = str(policy.get("filter_id") or "").strip()
    session_timeout = int(policy.get("session_timeout") or 0)
    idle_timeout = int(policy.get("idle_timeout") or 0)

    # Access-Accept 默认下发 Service-Type=Login-User(1)，提升交换机 SSH / Telnet / Console
    # 管理登录兼容性；策略 custom_attrs 显式配置标准属性 6 时以自定义值为准
    has_custom_service_type = any(
        isinstance(item, dict)
        and int(item.get("vendor") or 0) == 0
        and int(item.get("attr") or 0) == ATTR_SERVICE_TYPE
        for item in (policy.get("custom_attrs") or [])
    )
    if not has_custom_service_type:
        add_standard(ATTR_SERVICE_TYPE, struct.pack("!I", 1), "Login-User(1)")
    if filter_id:
        add_standard(ATTR_FILTER_ID, filter_id.encode("utf-8")[:253], filter_id)
    if session_timeout > 0:
        add_standard(
            ATTR_SESSION_TIMEOUT, struct.pack("!I", session_timeout), session_timeout
        )
    if idle_timeout > 0:
        add_standard(
            ATTR_IDLE_TIMEOUT, struct.pack("!I", idle_timeout), idle_timeout
        )
    if vlan_id > 0:
        # RFC 3580 动态 VLAN 标准属性：Tunnel-Type=VLAN(13)、Medium=IEEE-802(6)
        add_standard(ATTR_TUNNEL_TYPE, struct.pack("!I", 13), 13)
        add_standard(ATTR_TUNNEL_MEDIUM_TYPE, struct.pack("!I", 6), 6)
        add_standard(
            ATTR_TUNNEL_PRIVATE_GROUP_ID,
            str(vlan_id).encode("utf-8"),
            str(vlan_id),
        )

    vendor_key = (vendor or "generic").strip().lower()
    if vendor_key == "cisco":
        avpair = f"shell:priv-lvl={privilege}"
        add_vendor(9, 1, avpair.encode("utf-8"), avpair)
    elif vendor_key == "huawei":
        add_vendor(2011, 29, struct.pack("!I", privilege), privilege)
        avpair = f"shell:priv-lvl={privilege}"
        add_vendor(2011, 188, avpair.encode("utf-8"), avpair)
    elif vendor_key == "h3c":
        # H3C Exec-Privilege 取值 0 Visit / 1 Monitor / 2 System / 3 Manage
        level = max(0, min(privilege, 3))
        add_vendor(25506, 29, struct.pack("!I", level), level)
        role_name = {
            0: "level-0",
            1: "level-1",
            2: "level-2",
            3: "network-admin",
        }[level]
        add_vendor(25506, 155, role_name.encode("utf-8"), role_name)
    elif vendor_key == "ruijie":
        # 锐捷 VSA 字典未在公开资料中确认，默认按 AVPair 兜底，可用 custom_attrs 覆盖
        avpair = f"shell:priv-lvl={privilege}"
        add_vendor(4881, 1, avpair.encode("utf-8"), avpair)

    for item in policy.get("custom_attrs") or []:
        if not isinstance(item, dict):
            continue
        try:
            packed.append(_encode_custom_attr(item))
        except Exception:
            continue
        vendor_id = int(item.get("vendor") or 0)
        attr_type = int(item.get("attr"))
        value = item.get("value")
        if vendor_id > 0:
            described.append(
                {
                    "type": ATTR_VENDOR_SPECIFIC,
                    "vendor": vendor_id,
                    "attr": attr_type,
                    "name": VENDOR_ATTR_NAMES.get(
                        (vendor_id, attr_type),
                        f"Vendor-{vendor_id}-Attr-{attr_type}",
                    ),
                    "value": value,
                    "custom": True,
                }
            )
        else:
            described.append(
                {
                    "type": attr_type,
                    "name": RADIUS_ATTR_NAMES.get(attr_type, f"Attr-{attr_type}"),
                    "value": value,
                    "custom": True,
                }
            )
    return packed, described
