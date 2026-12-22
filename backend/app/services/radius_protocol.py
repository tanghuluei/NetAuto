"""RADIUS 协议兼容门面。

历史代码从 app.services.radius_protocol 导入编解码、鉴权、代理改写与授权属性打包函数；
实际实现已迁移到 app.radius.constants / app.radius.protocol 分层包，本模块仅做重导出，
保持旧导入路径完全兼容。
"""

from __future__ import annotations

from app.radius.constants import *  # noqa: F401,F403
from app.radius.protocol import *  # noqa: F401,F403
from app.radius.protocol import _describe_attr_value  # noqa: F401
