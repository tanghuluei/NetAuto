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
                    wifi_names=["OA-WiFi"],
                ),
                NetworkDevice(
                    name="交换机B",
                    management_ip="10.0.0.2",
                    protocol="ssh",
                    ssh_port=22,
                    device_type="OA",
                    brand_model="H3C",
                    location_tags=["A栋"],
                    wifi_names=["OA-WiFi"],
                ),
                NetworkDevice(
                    name="交换机C",
                    management_ip="10.0.0.3",
                    protocol="ssh",
                    ssh_port=22,
                    device_type="OA",
                    brand_model="H3C",
                    location_tags=["B栋"],
                    wifi_names=["OA-WiFi"],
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

    def _finish_task(self, task_id: int, statuses: list[str]) -> None:
        targets = (
            self.db.query(NetworkDeployTarget)
            .filter(NetworkDeployTarget.task_id == task_id)
            .order_by(NetworkDeployTarget.id)
            .all()
        )
        now = utcnow()
        for target, status in zip(targets, statuses):
            self.db.query(NetworkDeployTarget).filter(
                NetworkDeployTarget.id == target.id
            ).update(
                {
                    "status": status,
                    "message": "成功" if status == "success" else "模拟失败",
                    "finished_at": now,
                },
                synchronize_session=False,
            )
        self.db.commit()
        deploy_task_service.refresh_task_counts(self.db, task_id)
        self.db.expire_all()

    def test_undo_is_independent_and_required_before_delete(self) -> None:
        item = self._create_request()
        deploy = workflow.do_deploy(self.db, "mac_whitelist", item.id, self.user)
        self._finish_task(deploy["task_id"], ["success", "success"])
        item = self.db.get(MacWhitelist, item.id)
        self.assertEqual(item.status, "deployed")
        self.assertTrue(workflow.request_needs_undo(self.db, "mac_whitelist", item))
        self.assertFalse(workflow.request_can_delete(self.db, "mac_whitelist", item))

        # 未执行撤销前删除被后端拒绝，且不会自动创建撤销任务
        with self.assertRaises(HTTPException) as ctx:
            workflow.delete_request(self.db, "mac_whitelist", item.id, self.user)
        self.assertIn("尚未完成撤销", ctx.exception.detail)
        self.assertEqual(
            self.db.query(NetworkDeployTask)
            .filter(NetworkDeployTask.action == "undo")
            .count(),
            0,
        )

        undo = workflow.undo_request(self.db, "mac_whitelist", item.id, self.user)
        undo_task = self.db.get(NetworkDeployTask, undo["task_id"])
        self.assertEqual(undo_task.action, "undo")
        self.assertEqual(undo_task.total, 2)
        item = self.db.get(MacWhitelist, item.id)
        self.assertEqual(item.undo_status, "undoing")

        # 撤销中同样禁止删除
        with self.assertRaises(HTTPException):
            workflow.delete_request(self.db, "mac_whitelist", item.id, self.user)

        self._finish_task(undo_task.id, ["success", "success"])
        item = self.db.get(MacWhitelist, item.id)
        self.assertEqual(item.status, "deployed")
        self.assertEqual(item.undo_status, "undone")
        self.assertIsNotNone(item.undone_at)
        self.assertEqual(item.undo_task_id, undo_task.id)
        self.assertFalse(workflow.request_needs_undo(self.db, "mac_whitelist", item))
        self.assertTrue(workflow.request_can_delete(self.db, "mac_whitelist", item))

        # 撤销成功后不允许重新下发，但可删除工单且保留撤销任务历史
        with self.assertRaises(HTTPException) as ctx:
            workflow.do_deploy(self.db, "mac_whitelist", item.id, self.user)
        self.assertIn("不允许重新下发", ctx.exception.detail)
        result = workflow.delete_request(self.db, "mac_whitelist", item.id, self.user)
        self.assertEqual(result["message"], "删除成功")
        self.assertIsNone(self.db.get(MacWhitelist, item.id))
        self.assertIsNotNone(self.db.get(NetworkDeployTask, undo_task.id))

    def test_undo_for_partial_failed_request_and_retry_failed_targets_only(self) -> None:
        item = self._create_request()
        deploy = workflow.do_deploy(self.db, "mac_whitelist", item.id, self.user)
        # 部分成功：第一个目标成功、第二个失败，工单状态为 failed 但仍需先撤销
        self._finish_task(deploy["task_id"], ["success", "failed"])
        item = self.db.get(MacWhitelist, item.id)
        self.assertEqual(item.status, "failed")
        self.assertTrue(workflow.request_needs_undo(self.db, "mac_whitelist", item))
        with self.assertRaises(HTTPException):
            workflow.delete_request(self.db, "mac_whitelist", item.id, self.user)

        first_undo = workflow.undo_request(self.db, "mac_whitelist", item.id, self.user)
        first_task = self.db.get(NetworkDeployTask, first_undo["task_id"])
        # 仅撤销成功下发过的那个目标
        self.assertEqual(first_task.total, 1)
        self._finish_task(first_task.id, ["failed"])
        item = self.db.get(MacWhitelist, item.id)
        self.assertEqual(item.undo_status, "undo_failed")
        self.assertEqual(item.undo_task_id, first_task.id)
        self.assertFalse(workflow.request_can_delete(self.db, "mac_whitelist", item))
        with self.assertRaises(HTTPException) as ctx:
            workflow.delete_request(self.db, "mac_whitelist", item.id, self.user)
        self.assertIn("尚未完成撤销", ctx.exception.detail)

        # 重试撤销只克隆上次撤销失败目标，成功后工单可删除
        second_undo = workflow.undo_request(self.db, "mac_whitelist", item.id, self.user)
        second_task = self.db.get(NetworkDeployTask, second_undo["task_id"])
        self.assertEqual(second_task.action, "undo")
        self.assertEqual(second_task.attempt, 2)
        self.assertEqual(second_task.parent_task_id, first_task.id)
        self.assertEqual(second_task.total, 1)
        self.assertEqual(
            second_task.targets[0].target_id, first_task.targets[0].target_id
        )
        self._finish_task(second_task.id, ["success"])
        item = self.db.get(MacWhitelist, item.id)
        self.assertEqual(item.undo_status, "undone")
        # 撤销重试日志保留首次失败记录并追加本次成功记录
        self.assertEqual(len(item.deploy_log), 2)
        workflow.delete_request(self.db, "mac_whitelist", item.id, self.user)
        self.assertIsNone(self.db.get(MacWhitelist, item.id))

    def test_undone_request_releases_mac_for_new_application(self) -> None:
        item = self._create_request()
        deploy = workflow.do_deploy(self.db, "mac_whitelist", item.id, self.user)
        self._finish_task(deploy["task_id"], ["success", "success"])
        undo = workflow.undo_request(self.db, "mac_whitelist", item.id, self.user)
        self._finish_task(undo["task_id"], ["success", "success"])
        self.db.expire_all()

        class Payload:
            mac_address = "AA-BB-CC-DD-EE-01"
            user_name = "李四"
            biz_type = "OA"
            locations = ["A栋"]
            wifi_name = "OA-WiFi"
            reason = "重新开通"

        created = workflow.create_request(
            self.db, "mac_whitelist", Payload(), self.user
        )
        self.assertNotEqual(created.id, item.id)
        self.assertEqual(created.status, "approved")

    def test_batch_delete_blocks_unfinished_undo(self) -> None:
        active = self._create_request("AA-BB-CC-DD-EE-02")
        deploy = workflow.do_deploy(self.db, "mac_whitelist", active.id, self.user)
        self._finish_task(deploy["task_id"], ["success", "success"])
        pending = MacWhitelist(
            mac_address="AA-BB-CC-DD-EE-03",
            user_name="王五",
            biz_type="OA",
            locations=["A栋"],
            wifi_name="OA-WiFi",
            status="rejected",
            applicant_id=self.user.id,
            applicant_name="管理员",
        )
        self.db.add(pending)
        self.db.commit()
        self.db.refresh(pending)

        with self.assertRaises(HTTPException) as ctx:
            workflow.batch_delete_requests(
                self.db, "mac_whitelist", [pending.id, active.id], self.user
            )
        self.assertIn("请先逐条完成撤销", ctx.exception.detail)
        # 整批失败时不删除任何工单
        self.assertIsNotNone(self.db.get(MacWhitelist, pending.id))
        self.assertIsNotNone(self.db.get(MacWhitelist, active.id))

        undo = workflow.undo_request(self.db, "mac_whitelist", active.id, self.user)
        self._finish_task(undo["task_id"], ["success", "success"])
        result = workflow.batch_delete_requests(
            self.db, "mac_whitelist", [pending.id, active.id], self.user
        )
        self.assertEqual(result["deleted"], 2)
        self.assertIsNone(self.db.get(MacWhitelist, pending.id))
        self.assertIsNone(self.db.get(MacWhitelist, active.id))


if __name__ == "__main__":
    unittest.main()
