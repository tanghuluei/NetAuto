"""极简 SNMP v2c 客户端（纯标准库），用于设备自动发现读取 MIB-II / ENTITY-MIB 信息。"""

from __future__ import annotations

import random
import socket
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError

# DNS 解析线程池：getaddrinfo 无超时参数，放线程池按请求超时等待避免域名解析拖死扫描线程
_DNS_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="snmp-dns")

# MIB-II system 组标量 OID，仅用于获取设备名称、厂商等基础信息
OID_SYS_DESCR = "1.3.6.1.2.1.1.1.0"
OID_SYS_OBJECT_ID = "1.3.6.1.2.1.1.2.0"
# 通用设备名称 OID：SNMPv2-MIB::sysName.0
OID_SYS_NAME = "1.3.6.1.2.1.1.5.0"

# ENTITY-MIB entPhysicalTable（1.3.6.1.2.1.47.1.1.1.1）常用列
OID_ENT_PHYSICAL_DESCR_COLUMN = "1.3.6.1.2.1.47.1.1.1.1.2"
OID_ENT_PHYSICAL_CONTAINED_IN_COLUMN = "1.3.6.1.2.1.47.1.1.1.1.4"
OID_ENT_PHYSICAL_CLASS_COLUMN = "1.3.6.1.2.1.47.1.1.1.1.5"
OID_ENT_PHYSICAL_NAME_COLUMN = "1.3.6.1.2.1.47.1.1.1.1.7"
OID_ENT_PHYSICAL_MODEL_COLUMN = "1.3.6.1.2.1.47.1.1.1.1.13"

# 兼容旧单点 GET：实体表索引 1 的描述与型号
OID_ENT_PHYSICAL_DESCR = OID_ENT_PHYSICAL_DESCR_COLUMN + ".1"
OID_ENT_PHYSICAL_MODEL = OID_ENT_PHYSICAL_MODEL_COLUMN + ".1"

# 基础标量 OID：ENTITY-MIB 型号改为遍历实体表获取，不再只读取索引 1
SCALAR_SNMP_OIDS = (
    OID_SYS_DESCR,
    OID_SYS_OBJECT_ID,
    OID_SYS_NAME,
)
DEFAULT_SNMP_OIDS = SCALAR_SNMP_OIDS

# 自动发现遍历 ENTITY-MIB 时读取的列（实体索引从返回的 OID 后缀提取）
ENTITY_PHYSICAL_COLUMNS = (
    OID_ENT_PHYSICAL_CLASS_COLUMN,
    OID_ENT_PHYSICAL_MODEL_COLUMN,
    OID_ENT_PHYSICAL_DESCR_COLUMN,
    OID_ENT_PHYSICAL_NAME_COLUMN,
    OID_ENT_PHYSICAL_CONTAINED_IN_COLUMN,
)

# SNMP 版本号：v2c 为 1
_SNMP_VERSION_V2C = 1
_PDU_GET_REQUEST = 0xA0
_PDU_GET_NEXT_REQUEST = 0xA1
_PDU_GET_RESPONSE = 0xA2
_PDU_GET_BULK_REQUEST = 0xA5
_END_OF_MIB_VIEW_TAGS = (0x80, 0x81, 0x82)
_MAX_PACKET_SIZE = 65535
_DEFAULT_BULK_REPETITIONS = 10
_DEFAULT_WALK_MAX_RESULTS = 256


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
    if tag in _END_OF_MIB_VIEW_TAGS:  # noSuchObject / noSuchInstance / endOfMibView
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


def _build_request(
    oids,
    community: str,
    pdu_tag: int,
    *,
    error_status: int = 0,
    error_index: int = 0,
    request_id: int | None = None,
) -> tuple[bytes, int]:
    """构造 SNMP v2c 请求报文（GET / GETNEXT / GETBULK 共用）。"""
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
        + _tlv(0x02, _encode_integer(error_status))
        + _tlv(0x02, _encode_integer(error_index))
        + _tlv(0x30, bytes(varbinds))
    )
    message_body = (
        _tlv(0x02, _encode_integer(_SNMP_VERSION_V2C))
        + _tlv(0x04, community.encode("utf-8"))
        + _tlv(pdu_tag, pdu_body)
    )
    return _tlv(0x30, message_body), request_id


def build_get_request(oids, community: str, request_id: int | None = None) -> tuple[bytes, int]:
    """构造 SNMP v2c GET 请求报文，返回报文字节与 request-id。"""
    return _build_request(oids, community, _PDU_GET_REQUEST, request_id=request_id)


def build_get_next_request(oids, community: str, request_id: int | None = None) -> tuple[bytes, int]:
    """构造 SNMP v2c GETNEXT 请求报文。"""
    return _build_request(oids, community, _PDU_GET_NEXT_REQUEST, request_id=request_id)


def build_get_bulk_request(
    oids,
    community: str,
    max_repetitions: int = _DEFAULT_BULK_REPETITIONS,
    request_id: int | None = None,
) -> tuple[bytes, int]:
    """构造 SNMP v2c GETBULK 请求报文（non-repeaters=0，max-repetitions 取正整数）。"""
    repetitions = max(1, int(max_repetitions))
    return _build_request(
        oids,
        community,
        _PDU_GET_BULK_REQUEST,
        error_status=0,
        error_index=repetitions,
        request_id=request_id,
    )


def _parse_response_varbinds(data: bytes, request_id: int | None = None) -> list[tuple[str, int, str]]:
    """解析 SNMP 响应，按顺序返回 (OID, 值标签, 字符串值) 列表。"""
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
    result: list[tuple[str, int, str]] = []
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
        result.append((oid, value_tag, _decode_varbind_value(value_tag, value_data)))
    return result


def parse_get_response(data: bytes, request_id: int | None = None) -> dict[str, str]:
    """解析 SNMP GET 响应，返回 {OID: 字符串值} 映射。"""
    return {
        oid: value
        for oid, _tag, value in _parse_response_varbinds(data, request_id)
    }


def _snmp_request_once(
    host: str,
    community: str,
    oids,
    pdu_tag: int = _PDU_GET_REQUEST,
    port: int = 161,
    timeout: float = 2.0,
    retries: int = 1,
    error_status: int = 0,
    error_index: int = 0,
) -> list[tuple[str, int, str]]:
    """发送一次 SNMP 请求并解析响应 varbind 列表。"""
    request, request_id = _build_request(
        oids,
        community,
        pdu_tag,
        error_status=error_status,
        error_index=error_index,
    )
    timeout = max(0.5, float(timeout))
    try:
        future = _DNS_EXECUTOR.submit(
            socket.getaddrinfo, host, port, socket.AF_INET, socket.SOCK_DGRAM
        )
        try:
            addresses = future.result(timeout=timeout)
        except (TimeoutError, FuturesTimeoutError) as exc:
            future.cancel()
            raise SnmpError(f"{host}:{port} SNMP 目标地址解析超时") from exc
    except OSError as exc:
        raise SnmpError(f"无法解析 SNMP 目标 {host}：{exc}") from exc
    if not addresses:
        raise SnmpError(f"无法解析 SNMP 目标 {host}")
    address = addresses[0][4]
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
                return _parse_response_varbinds(data, request_id)
            except SnmpError as exc:
                last_error = exc
                continue
    if isinstance(last_error, socket.timeout):
        raise SnmpError(f"{host}:{port} SNMP 请求超时")
    raise SnmpError(f"{host}:{port} SNMP 请求失败：{last_error}")


def _snmp_get_once(
    host: str,
    community: str,
    oids,
    port: int = 161,
    timeout: float = 2.0,
    retries: int = 1,
) -> dict[str, str]:
    """向目标发送 SNMP v2c GET 请求并解析响应。"""
    varbinds = _snmp_request_once(
        host,
        community,
        oids,
        _PDU_GET_REQUEST,
        port=port,
        timeout=timeout,
        retries=retries,
    )
    return {oid: value for oid, _tag, value in varbinds}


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


def _oid_tuple(oid: str) -> tuple[int, ...]:
    """把点分 OID 转成整数元组，便于按数值比较字典序而不是字符串比较。"""
    try:
        return tuple(
            int(part) for part in (oid or "").strip().lstrip(".").split(".") if part != ""
        )
    except ValueError:
        return ()


def _walk_column_once(
    host: str,
    community: str,
    base_oid: str,
    *,
    use_bulk: bool,
    port: int,
    timeout: float,
    retries: int,
    max_repetitions: int,
    max_results: int,
    deadline: float | None,
) -> dict[str, str]:
    """遍历单列 OID 子树，返回 {完整 OID: 值}；GETBULK / GETNEXT 共用。"""
    base_parts = _oid_tuple(base_oid)
    if not base_parts:
        raise SnmpError(f"OID 不合法：{base_oid}")
    results: dict[str, str] = {}
    current = base_oid
    current_parts = base_parts
    for _ in range(max_results):
        if len(results) >= max_results:
            break
        request_timeout = timeout
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            request_timeout = max(0.5, min(timeout, remaining))
        try:
            if use_bulk:
                varbinds = _snmp_request_once(
                    host,
                    community,
                    [current],
                    _PDU_GET_BULK_REQUEST,
                    port=port,
                    timeout=request_timeout,
                    retries=retries,
                    error_status=0,
                    error_index=max_repetitions,
                )
            else:
                varbinds = _snmp_request_once(
                    host,
                    community,
                    [current],
                    _PDU_GET_NEXT_REQUEST,
                    port=port,
                    timeout=request_timeout,
                    retries=retries,
                )
        except SnmpError:
            # 已经拿到部分结果时保留已有行，避免后半段超时/报错导致整列丢失
            if results:
                break
            raise
        if not varbinds:
            break
        ended = False
        advanced = False
        for oid, tag, value in varbinds:
            # endOfMibView / noSuchObject / noSuchInstance 表示已经走到 MIB 末尾
            if tag in _END_OF_MIB_VIEW_TAGS:
                ended = True
                break
            oid_parts = _oid_tuple(oid)
            if len(oid_parts) <= len(base_parts) or oid_parts[: len(base_parts)] != base_parts:
                ended = True
                break
            if oid_parts <= current_parts:
                # 个别设备可能返回不递增 OID，及时终止避免死循环
                ended = True
                break
            current = oid
            current_parts = oid_parts
            if oid in results:
                continue
            results[oid] = value
            advanced = True
            if len(results) >= max_results:
                ended = True
                break
        if ended or not advanced:
            break
    return results


def snmp_walk(
    host: str,
    community: str,
    base_oid: str,
    port: int = 161,
    timeout: float = 2.0,
    retries: int = 1,
    max_repetitions: int = _DEFAULT_BULK_REPETITIONS,
    max_results: int = _DEFAULT_WALK_MAX_RESULTS,
    deadline: float | None = None,
) -> dict[str, str]:
    """遍历 base_oid 子树的表格列，优先使用 GETBULK，设备不支持时退化为 GETNEXT。

    deadline 为 time.monotonic() 截止时间，用于限制可选 ENTITY-MIB 遍历的耗时；
    超时或网络错误直接抛出，设备显式返回 SNMP 错误状态（如不支持 GETBULK）时回退 GETNEXT。
    """
    if not community:
        raise SnmpError("SNMP 团体名不能为空")
    try:
        return _walk_column_once(
            host,
            community,
            base_oid,
            use_bulk=True,
            port=port,
            timeout=timeout,
            retries=retries,
            max_repetitions=max(1, int(max_repetitions)),
            max_results=max(1, int(max_results)),
            deadline=deadline,
        )
    except SnmpError as exc:
        if "错误状态" not in str(exc):
            raise
    return _walk_column_once(
        host,
        community,
        base_oid,
        use_bulk=False,
        port=port,
        timeout=timeout,
        retries=retries,
        max_repetitions=1,
        max_results=max(1, int(max_results)),
        deadline=deadline,
    )
