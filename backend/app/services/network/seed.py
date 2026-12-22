"""业务工单内置数据：首次启动时补齐内置命令模板。

系统配置项由 settings_service.SETTING_DEFINITIONS 提供默认值，无需写入数据库。
不创建任何示例设备 / DHCP 服务器 / 工单，避免污染真实环境。
"""

from __future__ import annotations

import logging

from app.core.db import SessionLocal
from app.models import CommandTemplate

logger = logging.getLogger(__name__)

BUILTIN_TEMPLATES = [
    {
        "name": "锐捷AC-MAC白名单",
        "device_type": "deploy",
        "business_type": "mac_whitelist",
        "template_content": "enable\nconfig\ndot1x mac-auth whitelist add mac {{MAC}} ssid {{WIFI}} vlan 100\nremark {{申请人}}-{{事由}}\nend\nwrite",
        "description": "锐捷无线AC系列MAC白名单下发模板(DSL变量: {{MAC}} {{IP}} {{申请人}} {{事由}} {{WIFI}})",
        "model": "RG-S5760",
        "mac_format": "xxxx-xxxx-xxxx",
        "is_builtin": True,
    },
    {
        "name": "锐捷AC-MAC白名单撤销",
        "device_type": "undo",
        "business_type": "mac_whitelist",
        "template_content": "enable\nconfig\ndot1x mac-auth whitelist remove mac {{MAC}} ssid {{WIFI}}\nend\nwrite",
        "description": "锐捷无线AC系列MAC白名单撤销模板(删除工单时自动下发, DSL变量: {{MAC}} {{WIFI}})",
        "model": "RG-S5760",
        "mac_format": "xxxx-xxxx-xxxx",
        "is_builtin": True,
    },
    {
        "name": "锐捷AC-国际网权限",
        "device_type": "deploy",
        "business_type": "international",
        "template_content": "enable\nconfig\nip access-list extended INTL_{{申请人}}\npermit ip host {{MAC}} any\nremark \"国际网-{{WIFI}}-{{事由}}\"\nend\nwrite",
        "description": "锐捷无线AC系列国际网权限开通模板(DSL变量: {{MAC}} {{申请人}} {{事由}} {{WIFI}})",
        "model": "RG-S5760",
        "mac_format": "xxxx.xxxx.xxxx",
        "is_builtin": True,
    },
    {
        "name": "锐捷AC-国际网权限撤销",
        "device_type": "undo",
        "business_type": "international",
        "template_content": "enable\nconfig\nno ip access-list extended INTL_{{申请人}}\nend\nwrite",
        "description": "锐捷无线AC系列国际网权限撤销模板(删除工单时自动下发, DSL变量: {{申请人}})",
        "model": "RG-S5760",
        "mac_format": "xxxx.xxxx.xxxx",
        "is_builtin": True,
    },
    {
        "name": "DHCP保留-IP绑定",
        "device_type": "deploy",
        "business_type": "ip_binding",
        "template_content": "Add-DhcpServerv4Reservation -ComputerName {{SERVER}} -ScopeId {{SCOPE_ID}} -IPAddress {{IP}} -ClientId {{MAC}} -Name \"{{申请人}}\" -Description \"{{申请人}}-{{事由}}\"",
        "description": "Windows DHCP服务器IP-MAC绑定下发模板(PowerShell DSL, 变量: {{SERVER}} {{SCOPE_ID}} {{IP}} {{MAC}} {{申请人}} {{事由}})",
        "model": "Windows Server 2019",
        "mac_format": "xxxxxxxxxxxx",
        "is_builtin": True,
    },
    {
        "name": "DHCP保留撤销-IP绑定",
        "device_type": "undo",
        "business_type": "ip_binding",
        "template_content": "Remove-DhcpServerv4Reservation -ComputerName {{SERVER}} -ScopeId {{SCOPE_ID}} -IPAddress {{IP}}",
        "description": "Windows DHCP服务器IP-MAC绑定撤销模板(PowerShell DSL, 删除工单时自动下发)",
        "model": "Windows Server 2019",
        "mac_format": "xxxxxxxxxxxx",
        "is_builtin": True,
    },
]


def ensure_network_seed() -> None:
    session = SessionLocal()
    try:
        created = 0
        for template in BUILTIN_TEMPLATES:
            exists = (
                session.query(CommandTemplate)
                .filter(CommandTemplate.name == template["name"])
                .first()
            )
            if exists is None:
                session.add(CommandTemplate(**template))
                created += 1
        if created:
            session.commit()
            logger.info("已补齐 %s 个业务工单内置命令模板", created)
    except Exception:
        session.rollback()
        logger.exception("业务工单内置数据初始化失败")
    finally:
        session.close()
