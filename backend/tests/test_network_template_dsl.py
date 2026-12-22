"""业务工单命令模板 DSL：语法校验、注入阻断、PowerShell 参数化与旧模板迁移测试。"""

from __future__ import annotations

import base64
import json
import re
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from fastapi import HTTPException  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from app.api.network_devices import (  # noqa: E402
    create_command_template,
    update_command_template,
)
from app.core.db import Base, _migrate_command_template_dsl  # noqa: E402
from app.models import CommandTemplate, DhcpServer, NetworkDevice, User  # noqa: E402
from app.schemas_network import (  # noqa: E402
    CommandTemplatePayload,
    CommandTemplateUpdate,
    InternationalPayload,
    IpBindingPayload,
    MacWhitelistPayload,
)
from app.services.network import executor, seed, template_dsl, workflow  # noqa: E402

# 内置模板代表内容（与 seed.py 保持一致）
CLI_TEMPLATE = (
    "enable\nconfig\n"
    "dot1x mac-auth whitelist add mac {{MAC}} ssid {{WIFI}} vlan 100\n"
    "remark {{申请人}}-{{事由}}\n"
    "end\nwrite"
)
PS_TEMPLATE = (
    "Add-DhcpServerv4Reservation -ComputerName {{SERVER}} -ScopeId {{SCOPE_ID}} "
    '-IPAddress {{IP}} -ClientId {{MAC}} -Name "{{申请人}}" '
    '-Description "{{申请人}}-{{事由}}"'
)


class TemplateDslValidationTest(unittest.TestCase):
    def test_builtin_templates_all_pass_dsl_validation(self) -> None:
        for item in seed.BUILTIN_TEMPLATES:
            with self.subTest(name=item["name"]):
                used = template_dsl.validate_command_template(
                    item["template_content"], item["business_type"]
                )
                self.assertTrue(used)

    def test_validate_accepts_double_brace_and_reports_variables(self) -> None:
        used = template_dsl.validate_command_template(
            "remark {{ 申请人 }}-{{事由}}-{{MAC}}", "mac_whitelist"
        )
        self.assertEqual(used, ("申请人", "事由", "MAC"))

    def test_validate_rejects_legacy_single_brace(self) -> None:
        with self.assertRaises(template_dsl.TemplateDslError) as ctx:
            template_dsl.validate_command_template(
                "remark {申请人}-{事由}", "mac_whitelist"
            )
        self.assertIn("双花括号", str(ctx.exception))

    def test_validate_rejects_unknown_unclosed_and_unsupported_variables(self) -> None:
        with self.assertRaises(template_dsl.TemplateDslError):
            template_dsl.validate_command_template("remark {{OTHER}}", "mac_whitelist")
        with self.assertRaises(template_dsl.TemplateDslError):
            template_dsl.validate_command_template("remark {{MAC}", "mac_whitelist")
        with self.assertRaises(template_dsl.TemplateDslError):
            template_dsl.validate_command_template("remark {{SERVER}}", "mac_whitelist")
        with self.assertRaises(template_dsl.TemplateDslError):
            template_dsl.validate_command_template("  \n  ", "mac_whitelist")

    def test_validate_rejects_powershell_placeholder_in_single_quotes(self) -> None:
        with self.assertRaises(template_dsl.TemplateDslError) as ctx:
            template_dsl.validate_command_template(
                "Add-DhcpServerv4Reservation -Name '{{申请人}}'", "ip_binding"
            )
        self.assertIn("单引号", str(ctx.exception))

    def test_validate_accepts_powershell_placeholder_in_double_quotes(self) -> None:
        used = template_dsl.validate_command_template(PS_TEMPLATE, "ip_binding")
        self.assertEqual(
            used, ("SERVER", "SCOPE_ID", "IP", "MAC", "申请人", "事由")
        )

    def test_validate_rejects_cli_free_text_placeholder_at_line_start(self) -> None:
        with self.assertRaises(template_dsl.TemplateDslError) as ctx:
            template_dsl.validate_command_template(
                "enable\n{{事由}}\nend", "mac_whitelist"
            )
        self.assertIn("行首", str(ctx.exception))
        # 结构化变量（MAC）位于行首风险较低，仍允许
        template_dsl.validate_command_template("{{MAC}}", "mac_whitelist")


class CliRenderingSecurityTest(unittest.TestCase):
    def _vars(self, reason: str = "测试-开通", applicant: str = "张三") -> dict:
        return {
            "MAC": "AABB-CCDD-EEFF",
            "IP": "10.0.0.1",
            "申请人": applicant,
            "事由": reason,
            "WIFI": "OA-WiFi",
        }

    def test_render_cli_template_outputs_expected_lines(self) -> None:
        rendered = template_dsl.render_cli_template(
            CLI_TEMPLATE, "mac_whitelist", self._vars()
        )
        self.assertIn("mac AABB-CCDD-EEFF ssid OA-WiFi", rendered)
        self.assertIn("remark 张三-测试-开通", rendered)

    def test_render_cli_template_blocks_command_injection_payloads(self) -> None:
        payloads = [
            "正常\nreboot",
            "正常\rreboot",
            "正常; reboot",
            "正常|reboot",
            '正常"reboot',
            "正常`reboot",
            "正常$(reboot)",
            "正常{{MAC}}",
            "正常\x00reboot",
        ]
        for payload in payloads:
            with self.subTest(payload=payload):
                with self.assertRaises(template_dsl.TemplateDslError):
                    template_dsl.render_cli_template(
                        CLI_TEMPLATE, "mac_whitelist", self._vars(reason=payload)
                    )
                with self.assertRaises(template_dsl.TemplateDslError):
                    template_dsl.render_cli_template(
                        CLI_TEMPLATE, "mac_whitelist", self._vars(applicant=payload)
                    )

    def test_render_rejects_braces_preventing_second_pass_replacement(self) -> None:
        # 花括号属于 CLI 元字符，在安全校验阶段直接拒绝，避免二次占位符替换
        with self.assertRaises(template_dsl.TemplateDslError):
            template_dsl.render_cli_template(
                "remark {{申请人}}",
                "mac_whitelist",
                self._vars(applicant="{{事由}}"),
            )

    def test_render_cli_template_validates_structured_variables(self) -> None:
        with self.assertRaises(template_dsl.TemplateDslError):
            template_dsl.render_cli_template(
                "permit host {{MAC}}", "international", {"MAC": "not-a-mac"}
            )


class PowerShellRenderingSecurityTest(unittest.TestCase):
    def setUp(self) -> None:
        self.template = SimpleNamespace(
            name="DHCP保留-IP绑定",
            template_content=PS_TEMPLATE,
            mac_format="xxxxxxxxxxxx",
        )
        self.malicious_reason = "测试; Write-Host PWNED $(calc) 'quoted' \"double\""

    def _item(self, reason: str | None = None) -> SimpleNamespace:
        return SimpleNamespace(
            mac_address="AA:BB:CC:DD:EE:FF",
            scope_id="10.0.0.0",
            ip_address="10.0.0.10",
            applicant_name="张三",
            reason=self.malicious_reason if reason is None else reason,
        )

    def _server(self, *, with_cred: bool = True) -> SimpleNamespace:
        return SimpleNamespace(
            name="DHCP-A",
            ip_address="10.0.0.1",
            login_user="administrator" if with_cred else "",
            login_password_enc="enc" if with_cred else "",
        )

    def test_dhcp_credentials_mode_passes_values_as_base64_argument(self) -> None:
        with mock.patch.object(executor, "_dhcp_password", return_value="p@ss'word"):
            rendered = executor.render_dhcp_commands(
                self._item(), self._server(), self.template
            )
        self.assertEqual(len(rendered), 1)
        exec_command = rendered[0]["exec_command"]
        preview = rendered[0]["command"]
        # 密码单引号转义与脱敏预览
        self.assertIn("ConvertTo-SecureString 'p@ss''word'", exec_command)
        self.assertIn("PSCredential('administrator'", exec_command)
        self.assertIn("Invoke-Command -Session $s -ScriptBlock {", exec_command)
        self.assertIn("param([string]$__netauto_payload)", exec_command)
        self.assertIn("${__netauto_APPLICANT}", exec_command)
        self.assertIn("${__netauto_REASON}", exec_command)
        # 用户输入绝不进入执行脚本文本，仅存在于 Base64 参数中
        self.assertNotIn(self.malicious_reason, exec_command)
        self.assertNotIn("PWNED", exec_command)
        self.assertIn("******", preview)
        self.assertNotIn("p@ss", preview)
        # 解码参数确认数据完整透传
        match = re.search(r"-ArgumentList '([A-Za-z0-9+/=]+)'", exec_command)
        self.assertIsNotNone(match)
        payload = json.loads(
            base64.b64decode(match.group(1)).decode("utf-8")  # type: ignore[union-attr]
        )
        self.assertEqual(payload["APPLICANT"], "张三")
        self.assertEqual(payload["REASON"], self.malicious_reason)
        self.assertEqual(payload["MAC"], "AABBCCDDEEFF")
        self.assertEqual(payload["SERVER"], "10.0.0.1")

    def test_dhcp_no_credential_mode_still_parameterizes_values(self) -> None:
        rendered = executor.render_dhcp_commands(
            self._item(), self._server(with_cred=False), self.template
        )
        exec_command = rendered[0]["exec_command"]
        self.assertNotIn(self.malicious_reason, exec_command)
        self.assertNotIn("PWNED", exec_command)
        self.assertIn("${__netauto_REASON}", exec_command)
        self.assertIn("FromBase64String('", exec_command)
        match = re.search(r"FromBase64String\('([A-Za-z0-9+/=]+)'\)", exec_command)
        self.assertIsNotNone(match)
        payload = json.loads(
            base64.b64decode(match.group(1)).decode("utf-8")  # type: ignore[union-attr]
        )
        self.assertEqual(payload["REASON"], self.malicious_reason)

    def test_preview_does_not_recursively_replace_placeholders(self) -> None:
        preview = template_dsl.render_powershell_preview(
            "Write-Output {{事由}}", {"事由": "{{申请人}}"}
        )
        self.assertEqual(preview, "Write-Output {{申请人}}")

    def test_dhcp_render_rejects_newline_and_invalid_server_ip(self) -> None:
        with self.assertRaises(template_dsl.TemplateDslError):
            executor.render_dhcp_commands(
                self._item(reason="正常\nWrite-Host PWNED"),
                self._server(with_cred=False),
                self.template,
            )
        bad_server = self._server(with_cred=False)
        bad_server.ip_address = "10.0.0.1; calc"
        with self.assertRaises(template_dsl.TemplateDslError):
            executor.render_dhcp_commands(self._item(), bad_server, self.template)


class TemplateApiValidationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine("sqlite://")
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine, autoflush=False, expire_on_commit=False)
        self.db = self.Session()
        self.user = User(
            username="admin",
            full_name="管理员",
            hashed_password="x",
            role="admin",
            is_active=True,
        )
        self.db.add(self.user)
        self.db.commit()
        self.audit_patch = mock.patch("app.api.network_devices.audit")
        self.audit_patch.start()

    def tearDown(self) -> None:
        self.audit_patch.stop()
        self.db.close()
        self.engine.dispose()

    def _payload(self, content: str, business_type: str = "mac_whitelist") -> CommandTemplatePayload:
        return CommandTemplatePayload(
            name="测试模板",
            device_type="deploy",
            business_type=business_type,
            template_content=content,
            model="RG-S5760",
            mac_format="xxxx.xxxx.xxxx",
        )

    def test_create_template_validates_dsl(self) -> None:
        created = create_command_template(
            self._payload("remark {{申请人}}-{{事由}}"), self.db, self.user
        )
        self.assertIn("id", created)
        with self.assertRaises(HTTPException) as ctx:
            create_command_template(
                self._payload("remark {申请人}-{事由}"), self.db, self.user
            )
        self.assertEqual(ctx.exception.status_code, 400)
        with self.assertRaises(HTTPException):
            create_command_template(
                self._payload("Add-DhcpServerv4Reservation -Name '{{申请人}}'", "ip_binding"),
                self.db,
                self.user,
            )

    def test_update_template_validates_dsl_and_rejects_legacy(self) -> None:
        created = create_command_template(
            self._payload("remark {{申请人}}"), self.db, self.user
        )
        template_id = created["id"]
        # 仅更新名称等字段时，同步重新校验现有模板内容，保证切换到不兼容申请类型会被拦截
        update_command_template(
            template_id, CommandTemplateUpdate(name="新名称"), self.db, self.user
        )
        template = self.db.get(CommandTemplate, template_id)
        self.assertEqual(template.name, "新名称")
        with self.assertRaises(HTTPException) as ctx:
            update_command_template(
                template_id,
                CommandTemplateUpdate(template_content="remark {MAC}"),
                self.db,
                self.user,
            )
        self.assertEqual(ctx.exception.status_code, 400)
        self.db.refresh(template)
        self.assertEqual(template.template_content, "remark {{申请人}}")


class RequestInputValidationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine("sqlite://")
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine, autoflush=False, expire_on_commit=False)
        self.db = self.Session()
        self.user = User(
            username="admin",
            full_name="管理员",
            hashed_password="x",
            role="admin",
            is_active=True,
        )
        self.db.add(self.user)
        self.db.add_all(
            [
                NetworkDevice(
                    name="交换机A",
                    management_ip="10.0.0.1",
                    device_type="OA",
                    brand_model="H3C",
                    location_tags=["A栋"],
                    wifi_names=["OA-WiFi"],
                ),
                DhcpServer(
                    name="DHCP-A",
                    model="Windows Server 2019",
                    ip_address="10.0.0.1",
                    biz_type="OA",
                    campus="A栋",
                    subnets=["10.0.0.0/24"],
                ),
            ]
        )
        self.db.commit()
        self.audit_patch = mock.patch.object(workflow, "audit")
        self.audit_patch.start()

    def tearDown(self) -> None:
        self.audit_patch.stop()
        self.db.close()
        self.engine.dispose()

    def test_mac_and_international_reject_cli_injection_in_reason(self) -> None:
        mac_payload = MacWhitelistPayload(
            mac_address="AA:BB:CC:DD:EE:01",
            user_name="张三",
            biz_type="OA",
            locations=["A栋"],
            wifi_name="OA-WiFi",
            reason="正常\nreboot",
        )
        with self.assertRaises(HTTPException) as ctx:
            workflow.create_request(self.db, "mac_whitelist", mac_payload, self.user)
        self.assertEqual(ctx.exception.status_code, 400)

        intl_payload = InternationalPayload(
            mac_address="AA:BB:CC:DD:EE:02",
            biz_type="OA",
            locations=["A栋"],
            wifi_name="OA-WiFi",
            reason="正常; reboot",
        )
        with self.assertRaises(HTTPException) as ctx:
            workflow.create_request(self.db, "international", intl_payload, self.user)
        self.assertEqual(ctx.exception.status_code, 400)

    def test_mac_accepts_safe_reason(self) -> None:
        payload = MacWhitelistPayload(
            mac_address="AA:BB:CC:DD:EE:03",
            user_name="张三",
            biz_type="OA",
            locations=["A栋"],
            wifi_name="OA-WiFi",
            reason="测试 2026/12-开通(正常)",
        )
        item = workflow.create_request(self.db, "mac_whitelist", payload, self.user)
        self.assertEqual(item.reason, "测试 2026/12-开通(正常)")

    def test_ip_binding_parameterized_path_allows_special_chars_but_rejects_newline(
        self,
    ) -> None:
        payload = IpBindingPayload(
            ip_address="10.0.0.10",
            mac_address="AA:BB:CC:DD:EE:04",
            user_name="张三",
            biz_type="OA",
            campus="A栋",
            reason="测试; '$(calc)'",
        )
        item = workflow.create_request(self.db, "ip_binding", payload, self.user)
        self.assertEqual(item.reason, "测试; '$(calc)'")
        bad = IpBindingPayload(
            ip_address="10.0.0.11",
            mac_address="AA:BB:CC:DD:EE:05",
            user_name="张三",
            biz_type="OA",
            campus="A栋",
            reason="测试\nWrite-Host PWNED",
        )
        with self.assertRaises(HTTPException) as ctx:
            workflow.create_request(self.db, "ip_binding", bad, self.user)
        self.assertEqual(ctx.exception.status_code, 400)


class CommandTemplateMigrationTest(unittest.TestCase):
    def test_migrate_legacy_placeholders_preserves_powershell_blocks(self) -> None:
        engine = create_engine("sqlite://")
        with engine.begin() as connection:
            connection.exec_driver_sql(
                "CREATE TABLE command_templates ("
                "id INTEGER PRIMARY KEY, "
                "template_content TEXT NOT NULL, "
                "description TEXT)"
            )
            connection.exec_driver_sql(
                "INSERT INTO command_templates (id, template_content, description) VALUES "
                "(1, 'enable\nremark {申请人}-{事由}', '变量: {MAC} {WIFI}'), "
                "(2, 'if ($x) { Write-Output ''ok'' }; Add-DhcpServerv4Reservation -Name {申请人}', NULL)"
            )
            _migrate_command_template_dsl(connection)
            rows = connection.exec_driver_sql(
                "SELECT id, template_content, description FROM command_templates ORDER BY id"
            ).fetchall()
            self.assertEqual(
                rows[0][1], "enable\nremark {{申请人}}-{{事由}}"
            )
            self.assertEqual(rows[0][2], "变量: {{MAC}} {{WIFI}}")
            self.assertEqual(
                rows[1][1],
                "if ($x) { Write-Output 'ok' }; Add-DhcpServerv4Reservation -Name {{申请人}}",
            )
            # 幂等：重复执行不产生四花括号
            _migrate_command_template_dsl(connection)
            rows_again = connection.exec_driver_sql(
                "SELECT template_content FROM command_templates ORDER BY id"
            ).fetchall()
            self.assertEqual([row[0] for row in rows_again], [row[1] for row in rows])
        engine.dispose()


if __name__ == "__main__":
    unittest.main()
