"""RADIUS 业务服务兼容门面。

原 2700 余行的单文件实现已按职责拆分到 app.radius 包：
- constants：协议常量、默认配置与指标默认值；
- config：内置配置、主备路由、外部服务器、NAS 客户端与授权策略；
- protocol：报文编解码、鉴权校验、代理改写与授权 VSA 打包；
- auth：本地 / AD 认证与授权策略评估；
- audit：审计日志、后台认证测试与平台登录审计；
- sessions：计费会话维护；
- runtime：服务心跳与运行时指标；
- builtin / accounting：内置认证与计费处理；
- probe：外部 RADIUS 主动探测与 UDP 通信；
- proxy：外部 RADIUS 转发、整体超时预算与熔断退避；
- gateway：主备路由与双向自动回退；
- dedup：UDP 重传去重缓存；
- auth_test：真实 UDP 认证测试。

本模块保留原有公开与私有符号的重导出，历史调用方（API、任务、服务进程、脚本）无需修改导入路径。
"""

from __future__ import annotations

from app.radius.accounting import (  # noqa: F401
    _decode_gigawords,
    _extract_accounting_detail,
    handle_builtin_radius_accounting_request,
)
from app.radius.audit import (  # noqa: F401
    _sanitize_detail,
    add_audit_log,
    record_platform_login_audit,
    run_radius_auth_test,
    serialize_audit_log,
)
from app.radius.auth import (  # noqa: F401
    _find_radius_user,
    _group_match_keys,
    _username_candidates,
    authenticate_radius_user,
    evaluate_authorization,
    parse_groups_input,
    simulate_radius_auth,
)
from app.radius.builtin import (  # noqa: F401
    _reject_response,
    handle_builtin_radius_access_request,
)
from app.radius.config import (  # noqa: F401
    _load_enabled_nas_clients,
    _nas_network,
    _normalize_external_host,
    _try_decrypt,
    get_policy_list,
    get_radius_builtin_config_dict,
    get_radius_external_servers,
    get_radius_failover_config_dict,
    get_radius_nas_clients,
    invalidate_radius_runtime_cache,
    is_radius_builtin_available,
    normalize_nas_ip_cidr,
    normalize_proxy_source_ip,
    resolve_radius_nas,
    save_radius_builtin_config,
    save_radius_external_server,
    save_radius_failover_config,
    save_radius_nas_client,
    save_radius_policy,
    serialize_radius_builtin_config,
    serialize_radius_external_server,
    serialize_radius_failover_config,
    serialize_radius_nas_client,
    serialize_radius_policy,
)
from app.radius.constants import *  # noqa: F401,F403
from app.radius.constants import PROBE_RESPONSE_CODES
from app.radius.gateway import (  # noqa: F401
    process_radius_access_request,
    process_radius_accounting_request,
)
from app.radius.probe import (  # noqa: F401
    MAX_PARALLEL_EXTERNAL_PROBES,
    _apply_external_probe_result,
    _udp_exchange,
    probe_and_update_radius_external_server,
    probe_configured_radius_external_servers,
    probe_radius_external_server,
    run_radius_external_probe_task,
)
from app.radius.proxy import (  # noqa: F401
    ProxyCircuitBreaker,
    _all_candidates_in_cooldown,
    _external_attempt_summary,
    _external_candidates_for_request,
    _forward_access_to_external,
    _forward_accounting_to_external,
    get_proxy_breaker,
    reset_proxy_breaker,
)
from app.radius.runtime import (  # noqa: F401
    get_radius_runtime_status,
    mark_radius_runtime_stopped,
    update_radius_runtime_state,
)
from app.radius.sessions import (  # noqa: F401
    _upsert_radius_session,
    serialize_radius_session,
)

# 兼容旧模块私有常量命名
_PROBE_RESPONSE_CODES = PROBE_RESPONSE_CODES
