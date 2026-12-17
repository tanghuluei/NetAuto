"""极简 SNMP v2c GET 客户端（纯标准库），用于设备自动发现读取 MIB-II / ENTITY-MIB 信息。"""

from __future__ import annotations

import random
import socket

# MIB-II system 组与 ENTITY-MIB 常用列，仅用于获取设备名称、厂商和型号
OID_SYS_DESCR = "1.3.6.1.2.1.1.1.0"
OID_SYS_OBJECT_ID = "1.3.6.1.2.1.1.2.0"
# 通用设备名称 OID：SNMPv2-MIB::sysName.0
OID_SYS_NAME = "1.3.6.1.2.1.1.5.0"
OID_ENT_PHYSICAL_DESCR = "1.3.6.1.2.1.47.1.1.1.1.2.1"
OID_ENT_PHYSICAL_MODEL = "1.3.6.1.2.1.47.1.1.1.1.13.1"

DEFAULT_SNMP_OIDS = (
    OID_SYS_DESCR,
    OID_SYS_OBJECT_ID,
    OID_SYS_NAME,
    OID_ENT_PHYSICAL_DESCR,
    OID_ENT_PHYSICAL_MODEL,
)

# SNMP 版本号：v2c 为 1
_SNMP_VERSION_V2C = 1
_PDU_GET_REQUEST = 0xA0
_PDU_GET_RESPONSE = 0xA2
_MAX_PACKET_SIZE = 65535


class SnmpError(RuntimeError):
    """SNMP 请求或响应解析失败。"""


def _encode_length(length: int) -> bytes:
    if length < 0x80:
        return bytes([length])
    raw = length.to_bytes((length.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(raw)]) + raw


def _encode_integer(value: int) -> bytes:
    if value < 0:
        raise ValueError("SNMP INTEGER 不支持负数")
    raw = value.to_bytes(max(1, (value.bit_length() + 7) // 8), "big")
    # 最高位为 1 时补 0x00，避免被解析为负数
    if raw[0] & 0x80:
        raw = b"\x00" + raw
    return raw


def _encode_subidentifier(value: int) -> bytes:
    if value < 0:
        raise ValueError("OID 子标识不能为负数")
    chunks = [value & 0x7F]
    value >>= 7
    while value:
        chunks.append((value & 0x7F) | 0x80)
        value >>= 7
    return bytes(reversed(chunks))


def encode_oid(oid: str) -> bytes:
    """把点分十进制 OID 编码为 BER 内容字节。"""
    parts = [int(item) for item in oid.strip().lstrip(".").split(".") if item != ""]
    if len(parts) < 2:
        raise ValueError(f"OID 不合法：{oid}")
    if parts[0] > 2 or parts[1] >= 40 and parts[0] < 2:
        raise ValueError(f"OID 不合法：{oid}")
    content = bytearray(_encode_subidentifier(parts[0] * 40 + parts[1]))
    for part in parts[2:]:
        content.extend(_encode_subidentifier(part))
    return bytes(content)


def decode_oid(data: bytes) -> str:
    """把 BER 内容字节解析为点分十进制 OID。"""
    if not data:
        raise SnmpError("SNMP OID 为空")
    values: list[int] = []
    current = 0
    for byte in data:
        current = (current << 7) | (byte & 0x7F)
        if not byte & 0x80:
            values.append(current)
            current = 0
    if not values:
        raise SnmpError("SNMP OID 解析失败")
    first_value = values[0]
    if first_value < 40:
        first, second = 0, first_value
    elif first_value < 80:
        first, second = 1, first_value - 40
    else:
        first, second = 2, first_value - 80
    return ".".join(str(item) for item in [first, second, *values[1:]])


def _tlv(tag: int, payload: bytes) -> bytes:
    return bytes([tag]) + _encode_length(len(payload)) + payload


def _decode_tlv(data: bytes, offset: int = 0) -> tuple[int, bytes, int]:
    if offset >= len(data):
        raise SnmpError("SNMP 响应数据不完整")
    tag = data[offset]
    offset += 1
    if offset >= len(data):
        raise SnmpError("SNMP 响应长度缺失")
    length = data[offset]
    offset += 1
    if length & 0x80:
        count = length & 0x7F
        if count == 0 or count > 4 or offset + count > len(data):
            raise SnmpError("SNMP 响应长度编码不合法")
        length = int.from_bytes(data[offset : offset + count], "big")
        offset += count
    end = offset + length
    if end > len(data):
        raise SnmpError("SNMP 响应数据被截断")
    return tag, data[offset:end], end


def _decode_int(data: bytes) -> int:
    if not data:
        raise SnmpError("SNMP INTEGER 为空")
    return int.from_bytes(data, "big", signed=True)


def _decode_varbind_value(tag: int, data: bytes) -> str:
    if tag == 0x04:  # OCTET STRING
        return data.decode("utf-8", errors="replace").replace("\x00", "").strip()
    if tag == 0x06:  # OBJECT IDENTIFIER
        try:
            return decode_oid(data)
        except (SnmpError, ValueError):
            return ""
    if tag in (0x80, 0x81, 0x82):  # noSuchObject / noSuchInstance / endOfMibView
        return ""
    if tag == 0x02:
        if not data:
            return ""
        try:
            return str(_decode_int(data))
        except SnmpError:
            return ""
    if tag in (0x40, 0x41, 0x42, 0x43, 0x46, 0x47):  # 其他数值类型统一忽略
        return ""
    return ""


def build_get_request(oids, community: str, request_id: int | None = None) -> tuple[bytes, int]:
    """构造 SNMP v2c GET 请求报文，返回报文字节与 request-id。"""
    if not community:
        raise SnmpError("SNMP 团体名不能为空")
    if request_id is None:
        request_id = random.randint(1, 0x7FFFFFFF)
    varbinds = bytearray()
    for oid in oids:
        try:
            oid_bytes = encode_oid(oid)
        except ValueError as exc:
            raise SnmpError(str(exc)) from exc
        varbinds.extend(_tlv(0x30, _tlv(0x06, oid_bytes) + _tlv(0x05, b"")))
    pdu_body = (
        _tlv(0x02, _encode_integer(request_id))
        + _tlv(0x02, _encode_integer(0))
        + _tlv(0x02, _encode_integer(0))
        + _tlv(0x30, bytes(varbinds))
    )
    message_body = (
        _tlv(0x02, _encode_integer(_SNMP_VERSION_V2C))
        + _tlv(0x04, community.encode("utf-8"))
        + _tlv(_PDU_GET_REQUEST, pdu_body)
    )
    return _tlv(0x30, message_body), request_id


def parse_get_response(data: bytes, request_id: int | None = None) -> dict[str, str]:
    """解析 SNMP GET 响应，返回 {OID: 字符串值} 映射。"""
    tag, body, _ = _decode_tlv(data)
    if tag != 0x30:
        raise SnmpError("SNMP 响应不是 SEQUENCE")
    offset = 0
    version_tag, version_data, offset = _decode_tlv(body, offset)
    if version_tag != 0x02 or _decode_int(version_data) not in (0, 1):
        raise SnmpError("SNMP 响应版本不支持")
    community_tag, _, offset = _decode_tlv(body, offset)
    if community_tag != 0x04:
        raise SnmpError("SNMP 响应团体名格式不正确")
    pdu_tag, pdu_data, _ = _decode_tlv(body, offset)
    if pdu_tag != _PDU_GET_RESPONSE:
        raise SnmpError("SNMP 响应不是 GetResponse")
    pdu_offset = 0
    req_tag, req_data, pdu_offset = _decode_tlv(pdu_data, pdu_offset)
    if req_tag != 0x02:
        raise SnmpError("SNMP 响应缺少 request-id")
    response_request_id = _decode_int(req_data)
    if request_id is not None and response_request_id != request_id:
        raise SnmpError("SNMP 响应 request-id 不匹配")
    status_tag, status_data, pdu_offset = _decode_tlv(pdu_data, pdu_offset)
    index_tag, index_data, pdu_offset = _decode_tlv(pdu_data, pdu_offset)
    if status_tag != 0x02 or index_tag != 0x02:
        raise SnmpError("SNMP 响应错误状态格式不正确")
    error_status = _decode_int(status_data)
    error_index = _decode_int(index_data)
    if error_status:
        raise SnmpError(f"SNMP 返回错误状态 {error_status}（索引 {error_index}）")
    list_tag, varbind_data, _ = _decode_tlv(pdu_data, pdu_offset)
    if list_tag != 0x30:
        raise SnmpError("SNMP 响应缺少 Variable-Bindings")
    result: dict[str, str] = {}
    offset = 0
    while offset < len(varbind_data):
        vb_tag, vb_body, offset = _decode_tlv(varbind_data, offset)
        if vb_tag != 0x30:
            raise SnmpError("SNMP Variable-Binding 格式不正确")
        name_tag, name_data, inner = _decode_tlv(vb_body, 0)
        if name_tag != 0x06:
            continue
        value_tag, value_data, _ = _decode_tlv(vb_body, inner)
        try:
            oid = decode_oid(name_data)
        except (SnmpError, ValueError):
            continue
        result[oid] = _decode_varbind_value(value_tag, value_data)
    return result


def _snmp_get_once(
    host: str,
    community: str,
    oids,
    port: int = 161,
    timeout: float = 2.0,
    retries: int = 1,
) -> dict[str, str]:
    """向目标发送 SNMP v2c GET 请求并解析响应。"""
    request, request_id = build_get_request(oids, community)
    try:
        addresses = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_DGRAM)
    except OSError as exc:
        raise SnmpError(f"无法解析 SNMP 目标 {host}：{exc}") from exc
    if not addresses:
        raise SnmpError(f"无法解析 SNMP 目标 {host}")
    address = addresses[0][4]
    timeout = max(0.5, float(timeout))
    last_error: Exception | None = None
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(timeout)
        for _ in range(max(1, retries + 1)):
            try:
                sock.sendto(request, address)
            except OSError as exc:
                last_error = exc
                continue
            try:
                data, _ = sock.recvfrom(_MAX_PACKET_SIZE)
            except socket.timeout:
                last_error = socket.timeout("SNMP 请求超时")
                continue
            except OSError as exc:
                last_error = exc
                continue
            try:
                return parse_get_response(data, request_id)
            except SnmpError as exc:
                last_error = exc
                continue
    if isinstance(last_error, socket.timeout):
        raise SnmpError(f"{host}:{port} SNMP 请求超时")
    raise SnmpError(f"{host}:{port} SNMP 请求失败：{last_error}")


def snmp_get(
    host: str,
    community: str,
    oids=DEFAULT_SNMP_OIDS,
    port: int = 161,
    timeout: float = 2.0,
    retries: int = 1,
) -> dict[str, str]:
    """向目标发送 SNMP v2c GET 请求并解析响应。"""
    return _snmp_get_once(host, community, oids, port=port, timeout=timeout, retries=retries)


def snmp_get_available(
    host: str,
    community: str,
    oids=DEFAULT_SNMP_OIDS,
    port: int = 161,
    timeout: float = 2.0,
    retries: int = 1,
) -> dict[str, str]:
    """批量读取多个 OID；设备不支持某个 OID 时降级为逐个查询并忽略失败项。

    标准 SNMP GET 是原子操作，部分设备在某个 OID 不存在或实体索引不匹配时会返回
    error-status=genErr 导致整批请求失败，逐个查询可避免可选 MIB 拖累基础信息读取。
    """
    oid_list = list(oids)
    try:
        return _snmp_get_once(
            host, community, oid_list, port=port, timeout=timeout, retries=retries
        )
    except SnmpError as exc:
        # 仅在设备返回 SNMP 错误状态（如 genErr）时降级；超时 / 网络错误直接抛出
        if "错误状态" not in str(exc):
            raise
        last_error: SnmpError = exc
    values: dict[str, str] = {}
    for oid in oid_list:
        try:
            values.update(
                _snmp_get_once(
                    host, community, [oid], port=port, timeout=timeout, retries=0
                )
            )
        except SnmpError as exc:
            last_error = exc
    if not values:
        raise last_error
    return values
