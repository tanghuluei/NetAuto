"""端到端冒烟测试：不依赖真实设备，使用 Mock 驱动跑通核心链路。

在 backend 目录执行：
    python -m scripts.smoke_test
"""

import logging
import os
import pathlib
import secrets
import sys
import time

try:  # Windows 控制台默认 GBK，避免中文/符号输出报错
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

# 独立测试库固定放在 backend/data 下，避免污染正式库。
_project_root = pathlib.Path(__file__).resolve().parents[2]
_db_file = _project_root / "backend" / "data" / "smoke_test.db"
_db_file.parent.mkdir(parents=True, exist_ok=True)

os.environ.setdefault("DATABASE_URL", f"sqlite:///{_db_file.as_posix()}")
os.environ.setdefault("RUNTIME_MODE", "eager")
os.environ.setdefault("AUTO_CREATE_TABLES", "true")
os.environ.setdefault("APP_ENV", "test")
os.environ.setdefault("ENABLE_MOCK_DRIVER", "true")

for suffix in ("", "-wal", "-shm"):
    try:
        pathlib.Path(str(_db_file) + suffix).unlink()
    except FileNotFoundError:
        pass

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402


def check(response, label: str):
    if response.status_code >= 400:
        raise AssertionError(f"{label} 失败: {response.status_code} {response.text}")
    return response.json()


class _InitialPasswordCapture(logging.Handler):
    """捕获首次创建初始管理员时输出的一次性随机口令，供冒烟测试登录使用。"""

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self.password = ""

    def emit(self, record: logging.LogRecord) -> None:
        if not record.args or len(record.args) < 2:
            return
        message = str(record.msg)
        if "已创建初始管理员" in message and "随机初始密码" in message:
            self.password = str(record.args[1])


def wait_batch_deploy(client, headers, task_id: int, timeout: float = 20.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        task = check(
            client.get(f"/api/config/batch-deploy/{task_id}", headers=headers),
            "查询批量下发",
        )
        if task["status"] not in ("pending", "running", "queued"):
            return task
        time.sleep(0.3)
    raise AssertionError("批量下发执行超时")


def wait_collection(client, headers, task_id: int, timeout: float = 20.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        task = check(
            client.get(f"/api/config/collectors/tasks/{task_id}", headers=headers),
            "查询采集记录",
        )
        if task["status"] not in ("pending", "running", "queued"):
            return task
        time.sleep(0.3)
    raise AssertionError("信息采集执行超时")


def main() -> None:
    password_capture = _InitialPasswordCapture()
    logging.getLogger("app.services.bootstrap").addHandler(password_capture)
    with TestClient(app) as client:
        initial_password = password_capture.password
        assert initial_password and initial_password != "admin", "未捕获到随机初始管理员口令"
        login = check(
            client.post(
                "/api/auth/login",
                data={"username": "admin", "password": initial_password},
            ),
            "初始管理员登录",
        )
        headers = {"Authorization": "Bearer " + login["access_token"]}
        assert login["user"]["must_change_password"] is True, login
        # 待改密账号由后端强制限制：仅可访问本人信息与改密接口，业务接口返回 403
        check(client.get("/api/auth/me", headers=headers), "待改密账号读取本人信息")
        pending = client.get("/api/config/transfers", headers=headers)
        assert pending.status_code == 403, pending.text
        new_admin_password = f"Smoke-{secrets.token_urlsafe(12)}-9aA!"
        changed = check(
            client.post(
                "/api/auth/change-password",
                json={
                    "old_password": initial_password,
                    "new_password": new_admin_password,
                },
                headers=headers,
            ),
            "初始管理员首次改密",
        )
        old_headers = headers
        headers = {"Authorization": "Bearer " + changed["access_token"]}
        assert changed["user"]["must_change_password"] is False, changed
        assert client.get("/api/auth/me", headers=old_headers).status_code == 401
        print("[ok] 初始管理员随机口令登录并强制改密，旧令牌已失效，角色:", login["user"]["role"])

        device = check(
            client.post(
                "/api/automation/devices",
                json={
                    "name": "冒烟交换机-01",
                    "host": "10.255.0.1",
                    "vendor": "mock",
                    "region": "华东",
                    "device_type": "核心交换机",
                    "protocol": "ssh",
                    "username": "netadmin",
                    "password": "NetAuto@123",
                    "enable_password": "",
                    "model": "MOCK-48T",
                    "tags": ["smoke"],
                },
                headers=headers,
            ),
            "创建设备",
        )
        device_id = device["id"]
        assert device["username"] == "netadmin"
        assert device["has_password"] is True
        print("[ok] 创建设备:", device["name"])

        exec_result = check(
            client.post(
                f"/api/automation/devices/{device_id}/exec",
                json={"commands": ["show version"]},
                headers=headers,
            ),
            "执行命令",
        )
        assert exec_result["outputs"], exec_result
        print("[ok] 命令执行，输出行数:", len(exec_result["outputs"][0]["output"]))

        danger = check(
            client.post(
                "/api/automation/devices/danger-check",
                json={"commands": ["reload"]},
                headers=headers,
            ),
            "高危命令检查",
        )
        assert danger["findings"], danger
        print("[ok] 高危命令检查返回", len(danger["findings"]), "处风险")

        template = check(
            client.post(
                "/api/config/templates",
                json={
                    "name": "冒烟 VLAN 模板",
                    "body": "vlan {{ vlan_id }}\n description {{ description }}\n",
                    "variables_schema": {
                        "type": "object",
                        "required": ["vlan_id"],
                        "properties": {
                            "vlan_id": {"type": "integer", "minimum": 1, "maximum": 4094},
                            "description": {"type": "string"},
                        },
                    },
                    "changelog": "smoke",
                },
                headers=headers,
            ),
            "创建模板",
        )
        version_id = template["latest_version_id"]
        print("[ok] 创建模板:", template["name"], "版本:", template["latest_version"]["version"])

        missing = client.post(
            "/api/config/batch-deploy",
            json={
                "name": "空配置不应下发",
                "device_ids": [device_id],
            },
            headers=headers,
        )
        assert missing.status_code == 400, missing.text
        assert "请填写要下发的配置内容" in missing.json()["detail"], missing.text
        print("[ok] 空配置批量下发被拒绝")

        rendered = check(
            client.post(
                f"/api/config/templates/{template['id']}/render",
                json={
                    "version_id": version_id,
                    "variables": {"vlan_id": 123, "description": "smoke-vlan"},
                },
                headers=headers,
            ),
            "渲染模板",
        )
        assert "vlan 123" in rendered["rendered"], rendered
        print("[ok] 模板渲染成功")

        invalid = client.post(
            f"/api/config/templates/{template['id']}/render",
            json={"version_id": version_id, "variables": {"vlan_id": 9999}},
            headers=headers,
        )
        assert invalid.status_code == 422, invalid.text
        print("[ok] 变量校验生效：非法 VLAN 被拦截")

        # 创建即执行：不再有「保存任务 + 手动开始」的中间态
        task = check(
            client.post(
                "/api/config/batch-deploy",
                json={
                    "name": "冒烟批量下发",
                    "raw_config": "vlan 123\n description smoke-vlan\n",
                    "device_ids": [device_id],
                    "max_concurrency": 2,
                    "stop_on_error": True,
                },
                headers=headers,
            ),
            "创建批量下发",
        )
        task = wait_batch_deploy(client, headers, task["id"])
        assert task["status"] == "success", task
        assert task["targets"][0]["status"] == "success", task
        assert task["targets"][0]["backup_id"], task
        print("[ok] 批量下发完成，已生成下发前备份:", task["targets"][0]["backup_id"])

        config = check(
            client.get(f"/api/automation/devices/{device_id}/config", headers=headers), "读取配置"
        )
        assert "vlan 123" in config["content"], config
        print("[ok] 设备配置已更新")

        raw_task = check(
            client.post(
                "/api/config/batch-deploy",
                json={
                    "name": "冒烟原始配置下发",
                    "raw_config": "vlan 200\n description raw-smoke\n",
                    "device_ids": [device_id],
                },
                headers=headers,
            ),
            "创建原始配置下发",
        )
        raw_task = wait_batch_deploy(client, headers, raw_task["id"])
        assert raw_task["status"] == "success", raw_task
        print("[ok] 原始配置下发成功")

        # 已完成记录可编辑并立即重新执行
        edited = check(
            client.put(
                f"/api/config/batch-deploy/{raw_task['id']}",
                json={
                    "name": "冒烟原始配置下发-已编辑",
                    "raw_config": "vlan 201\n description raw-smoke-2\n",
                    "device_ids": [device_id],
                    "max_concurrency": 3,
                },
                headers=headers,
            ),
            "编辑批量下发",
        )
        assert edited["name"] == "冒烟原始配置下发-已编辑", edited
        assert edited["max_concurrency"] == 3, edited
        edited = wait_batch_deploy(client, headers, edited["id"])
        assert edited["status"] == "success", edited
        print("[ok] 已完成下发记录可编辑并重新执行")

        retry_success = client.post(
            f"/api/config/batch-deploy/{edited['id']}/retry", headers=headers
        )
        assert retry_success.status_code == 400, retry_success.text
        print("[ok] 全部成功的下发记录拒绝重试")

        backup = check(
            client.post(f"/api/automation/devices/{device_id}/backup", headers=headers), "手动备份"
        )
        print("[ok] 手动备份:", backup["id"], "变更标记:", backup["is_changed"])

        backups = check(
            client.get(f"/api/automation/backups?device_id={device_id}", headers=headers),
            "备份列表",
        )
        assert backups["total"] >= 2, backups
        ids = [b["id"] for b in backups["items"]]
        diff = check(
            client.get(
                f"/api/automation/backups/diff?left_id={ids[-1]}&right_id={ids[0]}", headers=headers
            ),
            "备份对比",
        )
        assert diff["diff"], diff
        print("[ok] 备份列表与 diff 正常，备份数:", backups["total"])

        # ========== 信息采集：一个模板按厂商维护多套命令 ==========
        collector = check(
            client.post(
                "/api/config/collectors",
                json={
                    "name": "冒烟采集模板",
                    "variants": [
                        {
                            "vendor": "mock",
                            "command": "show interfaces brief",
                            "textfsm_template": "",
                        }
                    ],
                },
                headers=headers,
            ),
            "创建采集模板",
        )
        assert collector["vendors"] == ["mock"], collector

        invalid = client.post(
            "/api/config/collectors",
            json={
                "name": "非法 TextFSM 采集模板",
                "variants": [
                    {
                        "vendor": "mock",
                        "command": "show version",
                        "textfsm_template": "bogus",
                    }
                ],
            },
            headers=headers,
        )
        assert invalid.status_code == 400, invalid.text
        assert "TextFSM 模板无效" in invalid.json()["detail"], invalid.text
        print("[ok] 非法 TextFSM 模板被拒绝")

        coll_task = check(
            client.post(
                "/api/config/collectors/tasks",
                json={
                    "name": "冒烟信息采集",
                    "collector_ids": [collector["id"]],
                    "device_ids": [device_id],
                    "max_concurrency": 2,
                },
                headers=headers,
            ),
            "创建信息采集",
        )
        assert coll_task["collector_ids"] == [collector["id"]]
        assert coll_task["device_ids"] == [device_id]
        coll_done = wait_collection(client, headers, coll_task["id"])
        assert coll_done["status"] == "success", coll_done
        assert coll_done["runs"], coll_done
        run = coll_done["runs"][0]
        assert run["status"] == "success", run
        outputs = (run.get("result") or {}).get("outputs") or []
        assert outputs and outputs[0]["command"] == "show interfaces brief", run
        print("[ok] 信息采集完成，结果可查询")

        retry_coll = client.post(
            f"/api/config/collectors/tasks/{coll_done['id']}/retry", headers=headers
        )
        assert retry_coll.status_code == 400, retry_coll.text
        print("[ok] 已成功采集记录拒绝重试")

        for fmt in ("xlsx", "csv"):
            exported = client.get(
                f"/api/config/collectors/tasks/{coll_done['id']}/export?format={fmt}",
                headers=headers,
            )
            assert exported.status_code == 200, exported.text
            assert exported.content, exported.text
        print("[ok] 采集结果可导出 Excel / CSV")

        # ========== 文件传输：浏览器上传前必须选择文件 ==========
        transfers = check(client.get("/api/config/transfers", headers=headers), "传输列表")
        assert "items" in transfers, transfers
        filtered_transfers = check(
            client.get(
                "/api/config/transfers",
                params={"q": "none", "status": "success"},
                headers=headers,
            ),
            "传输列表查询过滤",
        )
        assert filtered_transfers["total"] == 0, filtered_transfers
        empty_upload = client.post(
            "/api/config/transfers",
            data={
                "protocol": "sftp",
                "direction": "upload",
                "device_ids": str([device_id]),
                "remote_path": "/tmp",
            },
            headers=headers,
        )
        assert empty_upload.status_code == 400, empty_upload.text
        print("[ok] 文件传输接口可用，未选择文件时被拒绝")

        # ========== 三种角色：管理员 / 审批用户 / 普通用户 ==========
        viewer = check(
            client.post(
                "/api/users/local",
                json={
                    "username": "smoke-viewer",
                    "password": "Smoke@123",
                    "full_name": "冒烟普通用户",
                    "role": "viewer",
                    "must_change_password": False,
                },
                headers=headers,
            ),
            "创建普通用户账号",
        )
        approver = check(
            client.post(
                "/api/users/local",
                json={
                    "username": "smoke-approver",
                    "password": "Smoke@123",
                    "full_name": "冒烟审批用户",
                    "role": "approver",
                    "must_change_password": False,
                },
                headers=headers,
            ),
            "创建审批用户账号",
        )
        viewer_login = check(
            client.post(
                "/api/auth/login",
                data={"username": "smoke-viewer", "password": "Smoke@123"},
            ),
            "普通用户登录",
        )
        approver_login = check(
            client.post(
                "/api/auth/login",
                data={"username": "smoke-approver", "password": "Smoke@123"},
            ),
            "审批用户登录",
        )
        viewer_headers = {"Authorization": "Bearer " + viewer_login["access_token"]}
        approver_headers = {"Authorization": "Bearer " + approver_login["access_token"]}
        searched_users = check(
            client.get("/api/users/local", params={"q": "smoke-"}, headers=headers),
            "用户列表查询过滤",
        )
        assert searched_users["total"] == 2, searched_users

        # 普通用户：只能访问工单申请相关接口，其他模块（含只读）均返回 403
        check(
            client.get("/api/network/mac-whitelist", headers=viewer_headers),
            "普通用户查询本人工单",
        )
        assert (
            client.get("/api/automation/devices", headers=viewer_headers).status_code == 403
        )
        assert (
            client.get("/api/dashboard/summary", headers=viewer_headers).status_code == 403
        )
        assert client.get("/api/system/logs", headers=viewer_headers).status_code == 403
        assert (
            client.get("/api/config/transfers", headers=viewer_headers).status_code == 403
        )

        # 审批用户：只能访问工单审批相关接口，不能进入工单申请
        check(
            client.get(
                "/api/network/mac-whitelist/pending-approval", headers=approver_headers
            ),
            "审批用户查询待审批工单",
        )
        assert (
            client.get("/api/network/mac-whitelist", headers=approver_headers).status_code
            == 403
        )
        assert (
            client.get(
                "/api/config/batch-deploy", headers=approver_headers
            ).status_code
            == 403
        )
        assert (
            client.get("/api/dashboard/summary", headers=approver_headers).status_code
            == 403
        )
        assert (
            client.get("/api/config/transfers", headers=approver_headers).status_code == 403
        )

        # 管理员仍可查看执行记录，记录中保留创建人
        admin_tasks = check(
            client.get("/api/config/batch-deploy?page_size=50", headers=headers), "下发记录"
        )
        assert all(t.get("created_by") for t in admin_tasks["items"]), admin_tasks
        assert admin_tasks["items"][0]["created_by"] == "admin", admin_tasks
        print(
            "[ok] 三种角色权限隔离正常（普通用户 id=%s，审批用户 id=%s）"
            % (viewer["id"], approver["id"])
        )

        # ========== 系统日志 ==========
        audit = check(client.get("/api/system/logs", headers=headers), "系统日志")
        assert audit["total"] >= 10, audit
        actions = {item["action"] for item in audit["items"]}
        assert "batch_deploy.create" in actions, actions
        assert "batch_deploy.edit" in actions, actions
        assert "collection.create" in actions, actions
        assert "collector.create" in actions, actions
        print("[ok] 系统日志条数:", audit["total"], "包含必要 action")

        # ========== 设置：分组与日志/超时配置 ==========
        settings = check(client.get("/api/system/settings", headers=headers), "读取设置")
        items_by_key = {item["key"]: item for item in settings["items"]}
        for removed_key in (
            "security.login_idle_hours",
            "log.rotation",
            "log.when",
            "log.max_bytes",
            "log.backup_count",
        ):
            assert removed_key not in items_by_key, removed_key
        assert items_by_key["timeout.login_idle_hours"]["group"] == "timeout"
        assert items_by_key["timeout.login_idle_hours"]["group_label"] == "超时设置"
        log_backup_items = [
            i for i in settings["items"] if i["group"] == "log_backup"
        ]
        retention = items_by_key["log.retention_days"]
        assert retention["group_label"] == "日志和备份"
        assert retention["label"] == "保留日志天数"
        assert (retention["min"], retention["max"]) == (90, 720)
        assert {i["key"] for i in log_backup_items} == {
            "log.retention_days",
            "backup.retention_days",
            "backup.retention_count",
        }, log_backup_items
        print("[ok] 日志和备份设置项:", [i["key"] for i in log_backup_items])

        print("\n全部冒烟测试通过")


if __name__ == "__main__":
    main()
