"""旧款网络设备 SSH 算法兼容。

paramiko 4/5 默认移除了 SHA-1 系列密钥交换和 ``ssh-rsa`` 主机密钥校验，很多在网的
华为 / 华三 / 锐捷 / 中兴老固件只支持这些算法，握手阶段会直接报::

    Incompatible ssh peer (no acceptable kex algorithm)

这里把旧算法重新注册进 paramiko，并追加到偏好列表末尾（新算法仍然优先），
由系统设置「兼容旧设备 SSH 算法」控制是否启用。
"""

from __future__ import annotations

import logging
from hashlib import sha1

logger = logging.getLogger(__name__)

# 老设备常见的 SHA-1 密钥交换算法
LEGACY_KEX_ALGORITHMS = (
    "diffie-hellman-group14-sha1",
    "diffie-hellman-group-exchange-sha1",
    "diffie-hellman-group1-sha1",
)
# 老设备常见的主机密钥算法（仅支持 ssh-rsa / SHA-1 验签）
LEGACY_HOST_KEY_ALGORITHMS = ("ssh-rsa",)
# 老设备常见的 MAC 与对称加密算法
LEGACY_MAC_ALGORITHMS = ("hmac-sha1", "hmac-sha1-96")
LEGACY_CIPHERS = ("aes128-cbc", "3des-cbc")

# RFC 2409 Second Oakley Group（1024 位素数），diffie-hellman-group1-sha1 使用
_GROUP1_P = 0xFFFFFFFFFFFFFFFFC90FDAA22168C234C4C6628B80DC1CD129024E088A67CC74020BBEA63B139B22514A08798E3404DDEF9519B3CD3A431B302B0A6DF25F14374FE1356D6D51C245E485B576625E7EC6F44C42E9A637ED6B0BFF5CB6F406B7EDEE386BFB5A899FA5AE9F24117C4B1FE649286651ECE65381FFFFFFFFFFFFFFFF
_GROUP1_G = 2

_applied = False
_kex_classes: dict[str, type] | None = None


def _build_kex_classes() -> dict[str, type]:
    """基于 paramiko 现有的 SHA-256 实现派生 SHA-1 版本（4.0 起旧实现已删除）。"""
    from paramiko.kex_gex import KexGexSHA256
    from paramiko.kex_group14 import KexGroup14SHA256

    class KexGroup14SHA1(KexGroup14SHA256):
        name = "diffie-hellman-group14-sha1"
        hash_algo = sha1

    class KexGroup1SHA1(KexGroup14SHA1):
        # group1 只是把 DH 组换成 1024 位素数，其余流程与 group14 一致
        name = "diffie-hellman-group1-sha1"
        P = _GROUP1_P
        G = _GROUP1_G

    class KexGexSHA1(KexGexSHA256):
        # 老设备的 group-exchange 通常只支持 1024 位，协商位数同步下调
        name = "diffie-hellman-group-exchange-sha1"
        hash_algo = sha1
        min_bits = 1024
        preferred_bits = 1024

    return {cls.name: cls for cls in (KexGroup14SHA1, KexGroup1SHA1, KexGexSHA1)}


def _append_unique(
    sequence: tuple[str, ...], extra: tuple[str, ...]
) -> tuple[str, ...]:
    """把 extra 追加到 sequence 末尾并去重，保持原有顺序。"""
    result = list(sequence)
    for item in extra:
        if item not in result:
            result.append(item)
    return tuple(result)


def _kex_registry() -> dict[str, type]:
    global _kex_classes
    if _kex_classes is None:
        _kex_classes = _build_kex_classes()
    return _kex_classes


def enable_legacy_ssh_algorithms() -> list[str]:
    """把旧算法补回 paramiko，返回本次新增的算法名；已应用过则返回空列表。"""
    global _applied
    if _applied:
        return []

    try:
        from cryptography.hazmat.primitives import hashes
        from paramiko import RSAKey
        from paramiko.transport import Transport
    except Exception:  # pragma: no cover - 依赖缺失时不影响现代设备连接
        logger.warning("paramiko 不可用，跳过旧 SSH 算法兼容", exc_info=True)
        return []

    added: list[str] = []

    # 1) 密钥交换：注册 SHA-1 实现后追加到偏好列表末尾
    try:
        kex_classes = _kex_registry()
    except Exception:  # pragma: no cover - paramiko 结构变化时降级
        kex_classes = {}
        logger.warning("旧版 paramiko 密钥交换类初始化失败", exc_info=True)
    for name, kex_class in kex_classes.items():
        if name not in Transport._kex_info:
            Transport._kex_info[name] = kex_class
            added.append(name)
    # 只追加已成功注册的算法，避免协商到 paramiko 不认识的实现
    Transport._preferred_kex = _append_unique(
        Transport._preferred_kex,
        tuple(name for name in LEGACY_KEX_ALGORITHMS if name in Transport._kex_info),
    )

    # 2) 主机密钥：paramiko 5 移除了 ssh-rsa 的 SHA-1 验签，这里补回
    for name in LEGACY_HOST_KEY_ALGORITHMS:
        if name not in Transport._key_info:
            Transport._key_info[name] = RSAKey
            Transport._key_info[f"{name}-cert-v01@openssh.com"] = RSAKey
            added.append(name)
    RSAKey.HASHES.setdefault("ssh-rsa", hashes.SHA1)
    RSAKey.HASHES.setdefault("ssh-rsa-cert-v01@openssh.com", hashes.SHA1)
    Transport._preferred_keys = _append_unique(
        Transport._preferred_keys, LEGACY_HOST_KEY_ALGORITHMS
    )

    # 3) 老设备常见的 MAC 和对称加密算法（新版本 paramiko 一般仍保留，仅补齐缺失项）
    Transport._preferred_macs = _append_unique(
        Transport._preferred_macs, LEGACY_MAC_ALGORITHMS
    )
    Transport._preferred_ciphers = _append_unique(
        Transport._preferred_ciphers, LEGACY_CIPHERS
    )

    _applied = True
    if added:
        logger.info("已启用旧设备 SSH 算法兼容: %s", ", ".join(added))
    else:
        logger.info("当前 paramiko 已包含旧设备 SSH 算法，无需额外补充")
    return added


def ensure_legacy_ssh_algorithms() -> list[str]:
    """按系统设置「兼容旧设备 SSH 算法」决定是否补回旧算法。

    Netmiko 驱动之外，业务工单下发、文件传输等位置直接用 paramiko，
    同样需要在建立连接前调用本函数，避免只修好一条连接通道。
    系统设置读取失败时按默认开启处理，优先保证老设备可登录。
    """
    try:
        from app.services.settings_service import get_runtime_settings

        enabled = bool(get_runtime_settings().ssh_legacy_algorithms)
    except Exception:  # pragma: no cover - 配置读取异常不应阻断设备连接
        enabled = True
    if not enabled:
        return []
    return enable_legacy_ssh_algorithms()