"""业务工单后台下发任务：原子抢占、失败重试、僵尸回收与历史清理测试。"""

from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from fastapi import HTTPException  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from app.core.db import Base  # noqa: E402
from app.models import (  # noqa: E402
    MacWhitelist,
    NetworkDeployTarget,
    NetworkDeployTask,
    NetworkDevice,
    User,
)
from app.models.base import utcnow  # noqa: E402
from app.services.locks import endpoint_key  # noqa: E402
from app.services.network import deploy_task_service, workflow  # noqa: E402
from app.services.stale_task_recovery import (  # noqa: E402
    PENDING_TIMEOUT_MESSAGE,
    recover_stale_network_deploy_tasks,
)
from app.services.task_history_cleanup import cleanup_task_history  # noqa: E402


class NetworkDeployTaskTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        db_path = Path(self.temp_dir.name) / "test.db"
        self.engine = create_engine(
            f"sqlite:///{db_path.as_posix()}",
            connect_args={"check_same_thread": False},
        )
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
                    protocol="ssh",
                    ssh_port=22,
                    device_type="OA",
                    brand_model="H3C",
                    location_tags=["A栋"],
                ),
                NetworkDevice(
                    name="交换机B",
                    management_ip="10.0.0.2",
                    protocol="ssh",
                    ssh_port=22,
                    device_type="OA",
                    brand_model="H3C",
                    location_tags=["A栋"],
                ),
                NetworkDevice(
                    name="交换机C",
                    management_ip="10.0.0.3",
                    protocol="ssh",
                    ssh_port=22,
                    device_type="OA",
                    brand_model="H3C",
                    location_tags=["B栋"],
                ),
            ]
        )
        self.db.commit()
        # 屏蔽实际后台派发与系统日志写入，聚焦任务状态机
        self.dispatch_patch = mock.patch(
            "app.services.task_runner.dispatch_network_deploy",
            return_value="eager",
        )
        self.dispatch_patch.start()
        self.audit_patch = mock.patch.object(workflow, "audit")
        self.audit_patch.start()
        self.syslog_patch = mock.patch.object(deploy_task_service, "write_system_log")
        self.syslog_patch.start()

    def tearDown(self) -> None:
        self.syslog_patch.stop()
        self.audit_patch.stop()
        self.dispatch_patch.stop()
        self.db.close()
        self.engine.dispose()
        self.temp_dir.cleanup()

    def _create_request(self, mac: str = "AA-BB-CC-DD-EE-01") -> MacWhitelist:
        item = MacWhitelist(
            mac_address=mac,
            user_name="张三",
            biz_type="OA",
            locations=["A栋"],
            wifi_name="OA-WiFi",
            reason="测试",
            status="approved",
            applicant_id=self.user.id,
            applicant_name="管理员",
        )
        self.db.add(item)
        self.db.commit()
        self.db.refresh(item)
        return item

    def test_deploy_claims_request_and_creates_targets(self) -> None:
        item = self._create_request()
        result = workflow.do_deploy(self.db, "mac_whitelist", item.id, self.user)
        self.assertEqual(result["status"], "deploying")
        self.assertIsNotNone(result["task_id"])
        self.db.expire_all()
        refreshed = self.db.get(MacWhitelist, item.id)
        self.assertEqual(refreshed.status, "deploying")
        task = self.db.get(NetworkDeployTask, result["task_id"])
        self.assertEqual(task.status, "pending")
        self.assertEqual(task.attempt, 1)
        self.assertEqual(task.total, 2)
        self.assertEqual(
            sorted(t.endpoint_key for t in task.targets),
            sorted([endpoint_key("10.0.0.1", 22), endpoint_key("10.0.0.2", 22)]),
        )
        # 下发中重复下发被状态条件拒绝
        with self.assertRaises(HTTPException):
            workflow.do_deploy(self.db, "mac_whitelist", item.id, self.user)

    def test_partial_failure_and_retry_only_failed_targets(self) -> None:
        item = self._create_request()
        first = workflow.do_deploy(self.db, "mac_whitelist", item.id, self.user)
        task = self.db.get(NetworkDeployTask, first["task_id"])
        targets = sorted(task.targets, key=lambda t: t.id)
        now = utcnow()
        self.db.query(NetworkDeployTarget).filter(
            NetworkDeployTarget.id == targets[0].id
        ).update(
            {
                "status": "success",
                "message": "下发成功",
                "finished_at": now,
            },
            synchronize_session=False,
        )
        self.db.query(NetworkDeployTarget).filter(
            NetworkDeployTarget.id == targets[1].id
        ).update(
            {
                "status": "failed",
                "message": "SSH连接失败",
                "finished_at": now,
            },
            synchronize_session=False,
        )
        self.db.commit()
        deploy_task_service.refresh_task_counts(self.db, task.id)
        self.db.expire_all()
        task = self.db.get(NetworkDeployTask, task.id)
        self.assertEqual(task.status, "partial")
        self.assertEqual(task.succeeded, 1)
        self.assertEqual(task.failed, 1)
        item = self.db.get(MacWhitelist, item.id)
        self.assertEqual(item.status, "failed")
        self.assertIn("部分成功", item.deploy_message)
        self.assertIn("SSH连接失败", item.deploy_message)
        self.assertEqual(len(item.deploy_log), 2)

        retry = workflow.retry_deploy(self.db, "mac_whitelist", item.id, self.user)
        retry_task = self.db.get(NetworkDeployTask, retry["task_id"])
        self.assertEqual(retry_task.attempt, 2)
        self.assertEqual(retry_task.parent_task_id, task.id)
        self.assertEqual(retry_task.total, 1)
        self.assertEqual(retry_task.targets[0].target_id, targets[1].target_id)
        self.assertNotEqual(retry_task.idempotency_key, task.idempotency_key)

        # 重试成功 → 工单已生效
        self.db.query(NetworkDeployTarget).filter(
            NetworkDeployTarget.task_id == retry_task.id
        ).update(
            {"status": "success", "message": "下发成功", "finished_at": utcnow()},
            synchronize_session=False,
        )
        self.db.commit()
        deploy_task_service.refresh_task_counts(self.db, retry_task.id)
        self.db.expire_all()
        self.assertEqual(self.db.get(MacWhitelist, item.id).status, "deployed")
        self.assertEqual(
            self.db.get(NetworkDeployTask, retry_task.id).status, "success"
        )

    def test_stale_recovery_marks_request_failed_with_reason(self) -> None:
        item = self._create_request()
        result = workflow.do_deploy(self.db, "mac_whitelist", item.id, self.user)
        task_id = result["task_id"]
        old = utcnow() - timedelta(hours=8)
        self.db.query(NetworkDeployTask).filter(NetworkDeployTask.id == task_id).update(
            {"created_at": old, "heartbeat_at": None, "started_at": None},
            synchronize_session=False,
        )
        self.db.query(NetworkDeployTarget).filter(
            NetworkDeployTarget.task_id == task_id
        ).update(
            {"created_at": old, "heartbeat_at": None, "started_at": None},
            synchronize_session=False,
        )
        self.db.commit()
        now = utcnow()
        recovered = recover_stale_network_deploy_tasks(
            self.db,
            now - timedelta(hours=6),
            now - timedelta(hours=12),
            now,
        )
        self.db.commit()
        self.assertGreater(recovered, 0)
        self.db.expire_all()
        task = self.db.get(NetworkDeployTask, task_id)
        self.assertEqual(task.status, "failed")
        self.assertTrue(all(t.status == "failed" for t in task.targets))
        self.assertTrue(all(PENDING_TIMEOUT_MESSAGE in (t.message or "") for t in task.targets))
        item = self.db.get(MacWhitelist, item.id)
        self.assertEqual(item.status, "failed")
        self.assertIn("下发失败", item.deploy_message)
        self.assertIn("排队超过", item.deploy_message)

    def test_history_cleanup_removes_terminal_tasks_only(self) -> None:
        item = self._create_request()
        first = workflow.do_deploy(self.db, "mac_whitelist", item.id, self.user)
        done_id = first["task_id"]
        old = utcnow() - timedelta(days=10)
        self.db.query(NetworkDeployTarget).filter(
            NetworkDeployTarget.task_id == done_id
        ).update(
            {"status": "success", "finished_at": old, "updated_at": old},
            synchronize_session=False,
        )
        self.db.query(NetworkDeployTask).filter(NetworkDeployTask.id == done_id).update(
            {"status": "success", "finished_at": old, "updated_at": old},
            synchronize_session=False,
        )
        # 另一条活动任务（deploying）不应被清理
        active_item = self._create_request("AA-BB-CC-DD-EE-02")
        active = workflow.do_deploy(self.db, "mac_whitelist", active_item.id, self.user)
        self.db.commit()
        stats = cleanup_task_history(self.db, retention_days=1, now=utcnow())
        self.assertGreaterEqual(stats["network_deploy_tasks"], 1)
        self.assertGreaterEqual(stats["network_deploy_targets"], 2)
        self.db.expire_all()
        self.assertIsNone(self.db.get(NetworkDeployTask, done_id))
        self.assertIsNotNone(self.db.get(NetworkDeployTask, active["task_id"]))


if __name__ == "__main__":
    unittest.main()
