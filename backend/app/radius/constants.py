"""RADIUS 协议常量、默认配置与厂商映射。

集中定义 RFC 2865 / 2866 / 3579 / 5997 常用属性编号、报文 Code、计费状态映射、
厂商 VSA 编号与 RADIUS 服务端默认配置，供协议层与业务层共享。
"""

from __future__ import annotations

from typing import Any

# RADIUS 报文最大长度（RFC 2865）
MAX_PACKET_SIZE = 4096

# RADIUS Code
RADIUS_ACCESS_REQUEST = 1
RADIUS_ACCESS_ACCEPT = 2
RADIUS_ACCESS_REJECT = 3
RADIUS_ACCOUNTING_REQUEST = 4
RADIUS_ACCOUNTING_RESPONSE = 5
RADIUS_ACCESS_CHALLENGE = 11
# RFC 5997 Status-Server：用于主动 UDP 心跳探测外部 RADIUS 是否在线
RADIUS_STATUS_SERVER = 12

# 常用属性类型
ATTR_USER_NAME = 1
ATTR_USER_PASSWORD = 2
ATTR_CHAP_PASSWORD = 3
ATTR_NAS_IP_ADDRESS = 4
ATTR_NAS_PORT = 5
ATTR_SERVICE_TYPE = 6
ATTR_FRAMED_PROTOCOL = 7
ATTR_FRAMED_IP_ADDRESS = 8
ATTR_FILTER_ID = 11
ATTR_REPLY_MESSAGE = 18
ATTR_CLASS = 25
ATTR_VENDOR_SPECIFIC = 26
ATTR_SESSION_TIMEOUT = 27
ATTR_IDLE_TIMEOUT = 28
ATTR_CALLED_STATION_ID = 30
ATTR_CALLING_STATION_ID = 31
ATTR_NAS_IDENTIFIER = 32
ATTR_ACCT_STATUS_TYPE = 40
ATTR_ACCT_DELAY_TIME = 41
ATTR_ACCT_INPUT_OCTETS = 42
ATTR_ACCT_OUTPUT_OCTETS = 43
ATTR_ACCT_SESSION_ID = 44
ATTR_ACCT_AUTHENTIC = 45
ATTR_ACCT_SESSION_TIME = 46
ATTR_ACCT_TERMINATE_CAUSE = 49
ATTR_ACCT_INPUT_GIGAWORDS = 52
ATTR_ACCT_OUTPUT_GIGAWORDS = 53
ATTR_CHAP_CHALLENGE = 60
ATTR_TUNNEL_TYPE = 64
ATTR_TUNNEL_MEDIUM_TYPE = 65
ATTR_EAP_MESSAGE = 79
ATTR_MESSAGE_AUTHENTICATOR = 80
ATTR_TUNNEL_PRIVATE_GROUP_ID = 81

RADIUS_ATTR_NAMES: dict[int, str] = {
    ATTR_USER_NAME: "User-Name",
    ATTR_USER_PASSWORD: "User-Password",
    ATTR_CHAP_PASSWORD: "CHAP-Password",
    ATTR_NAS_IP_ADDRESS: "NAS-IP-Address",
    ATTR_NAS_PORT: "NAS-Port",
    ATTR_SERVICE_TYPE: "Service-Type",
    ATTR_FRAMED_PROTOCOL: "Framed-Protocol",
    ATTR_FRAMED_IP_ADDRESS: "Framed-IP-Address",
    ATTR_FILTER_ID: "Filter-Id",
    ATTR_REPLY_MESSAGE: "Reply-Message",
    ATTR_CLASS: "Class",
    ATTR_VENDOR_SPECIFIC: "Vendor-Specific",
    ATTR_SESSION_TIMEOUT: "Session-Timeout",
    ATTR_IDLE_TIMEOUT: "Idle-Timeout",
    ATTR_CALLED_STATION_ID: "Called-Station-Id",
    ATTR_CALLING_STATION_ID: "Calling-Station-Id",
    ATTR_NAS_IDENTIFIER: "NAS-Identifier",
    ATTR_ACCT_STATUS_TYPE: "Acct-Status-Type",
    ATTR_ACCT_DELAY_TIME: "Acct-Delay-Time",
    ATTR_ACCT_INPUT_OCTETS: "Acct-Input-Octets",
    ATTR_ACCT_OUTPUT_OCTETS: "Acct-Output-Octets",
    ATTR_ACCT_SESSION_ID: "Acct-Session-Id",
    ATTR_ACCT_AUTHENTIC: "Acct-Authentic",
    ATTR_ACCT_SESSION_TIME: "Acct-Session-Time",
    ATTR_ACCT_TERMINATE_CAUSE: "Acct-Terminate-Cause",
    ATTR_CHAP_CHALLENGE: "CHAP-Challenge",
    ATTR_TUNNEL_TYPE: "Tunnel-Type",
    ATTR_TUNNEL_MEDIUM_TYPE: "Tunnel-Medium-Type",
    ATTR_TUNNEL_PRIVATE_GROUP_ID: "Tunnel-Private-Group-Id",
    ATTR_EAP_MESSAGE: "EAP-Message",
    ATTR_MESSAGE_AUTHENTICATOR: "Message-Authenticator",
}

# 交换机厂商 ID（FreeRADIUS 字典常用值）
VENDOR_IDS: dict[str, int] = {
    "cisco": 9,
    "huawei": 2011,
    "h3c": 25506,
    # 锐捷 VSA 未取得官方字典，默认按 4881 / AVPair 兜底，可用策略 custom_attrs 覆盖
    "ruijie": 4881,
}
VENDOR_LABELS: dict[str, str] = {
    "cisco": "Cisco",
    "huawei": "华为 Huawei",
    "h3c": "华三 H3C",
    "ruijie": "锐捷 Ruijie",
    "generic": "通用",
}
# Access-Accept 中厂商属性对应的展示名称，便于审计日志阅读
VENDOR_ATTR_NAMES: dict[tuple[int, int], str] = {
    (9, 1): "Cisco-AVPair",
    (2011, 29): "Huawei-Exec-Privilege",
    (2011, 188): "Huawei-AVPair",
    (25506, 29): "H3C-Exec-Privilege",
    (25506, 155): "H3C-User-Role",
    (4881, 1): "Ruijie-AVPair",
}

# 运行时配置短缓存秒数：RADIUS 请求高频读取内置配置与 NAS 列表，短 TTL 兼顾性能与多进程生效速度
RUNTIME_CONFIG_CACHE_SECONDS = 2.0
# RADIUS 服务进程心跳超过该秒数未刷新视为离线
RUNTIME_ONLINE_SECONDS = 45

# 授权策略匹配方式、平台角色与厂商可选值
POLICY_MATCH_TYPES = ("all", "user", "group", "role")
POLICY_ROLE_VALUES = ("admin", "approver", "viewer")
VENDOR_VALUES = ("cisco", "huawei", "h3c", "ruijie", "generic")
AUTH_ORDER_VALUES = ("local_first", "ldap_first")
PRIMARY_SOURCE_VALUES = ("builtin", "external")

# RADIUS 服务端全局配置默认值（数据库无记录时使用）
RADIUS_BUILTIN_DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "bind_host": "0.0.0.0",
    "auth_port": 1812,
    "acct_port": 1813,
    "default_secret_enc": "",
    "default_vendor": "generic",
    "allow_local": True,
    "allow_ldap": False,
    "auth_order": "local_first",
    "updated_by": "",
}

# RADIUS 主备路由默认值：默认主用内置 RADIUS，外部 RADIUS 自动作为备用
RADIUS_ROUTING_DEFAULTS: dict[str, Any] = {
    "primary_source": "builtin",
    "probe_interval_seconds": 30,
    "probe_timeout_seconds": 2,
    "proxy_timeout_seconds": 3,
    "proxy_total_timeout_seconds": 6,
    "proxy_source_ip": "",
    "updated_by": "",
}

# 外部 RADIUS 主动 UDP 探测可接受的响应码（Access-Accept/Reject、Accounting-Response、Access-Challenge）
PROBE_RESPONSE_CODES = (
    RADIUS_ACCESS_ACCEPT,
    RADIUS_ACCESS_REJECT,
    RADIUS_ACCOUNTING_RESPONSE,
    RADIUS_ACCESS_CHALLENGE,
)

# Acct-Status-Type 值映射与审计可读名称
ACCT_STATUS_TYPES = {
    1: "start",
    2: "stop",
    3: "interim",
    7: "accounting-on",
    8: "accounting-off",
}
ACCT_STATUS_LABELS = {
    "start": "计费开始",
    "interim": "计费更新",
    "stop": "计费停止",
    "accounting-on": "计费上线",
    "accounting-off": "计费下线",
}
# Acct-Terminate-Cause(49) 常用取值（RFC 2866），用于会话下线原因展示
ACCT_TERMINATE_CAUSES = {
    1: "User-Request",
    2: "Idle-Timeout",
    3: "Session-Timeout",
    4: "Admin-Reset",
    5: "Admin-Reboot",
    6: "Port-Error",
    7: "NAS-Error",
    8: "NAS-Request",
    9: "NAS-Reboot",
    10: "Port-Unneeded",
    11: "Port-Preempted",
    12: "Port-Suspended",
    13: "Service-Unavailable",
    14: "Callback",
    15: "User-Error",
    16: "Host-Request",
}

# 运行时指标默认值：旧版本地 SQLite 补列后可能为空，读取时按默认值补齐
RADIUS_RUNTIME_METRIC_DEFAULTS: dict[str, int] = {
    "auth_requests": 0,
    "auth_accepts": 0,
    "auth_rejects": 0,
    "auth_challenges": 0,
    "auth_errors": 0,
    "acct_requests": 0,
    "acct_accepts": 0,
    "acct_errors": 0,
    "dedup_hits": 0,
    "dropped_rate_limit": 0,
    "dropped_overload": 0,
}
