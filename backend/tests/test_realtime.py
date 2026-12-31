"""实时推送（SSE）事件总线、提交钩子与事件格式单元测试。"""

from __future__ import annotations

import asyncio
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from app.api import realtime as realtime_api  # noqa: E402
from app.core import realtime  # noqa: E402
from app.core.db import Base  # noqa: E402
from app.models import Device, User  # noqa: E402


class TestRealtimeBus(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine("sqlite:///:memory:", future=True)
        Base.metadata.create_all(self.engine)
        self.SessionLocal = sessionmaker(
            bind=self.engine, autoflush=False, expire_on_commit=False
        )
        self.db = self.SessionLocal()
        # 测试不依赖 Redis：避免启动发布线程，只验证进程内事件与提交钩子
        self._redis_patch = mock.patch.object(realtime, "_enqueue_redis")
        self._redis_patch.start()

    def tearDown(self) -> None:
        self._redis_patch.stop()
        self.db.close()
        self.engine.dispose()

    def _drain(self, loop: asyncio.AbstractEventLoop, queue: asyncio.Queue) -> list[dict]:
        loop.run_until_complete(asyncio.sleep(0.05))
        events = []
        while not queue.empty():
            events.append(loop.run_until_complete(queue.get()))
        return events

    def test_topics_for_tables_maps_and_ignores_refresh_tokens(self) -> None:
        topics = realtime.topics_for_tables({"devices", "refresh_tokens", "system_settings"})
        self.assertIn("devices", topics)
        self.assertIn("dashboard", topics)
        self.assertIn("system_info", topics)
        self.assertIn("file_server", topics)
        self.assertNotIn("refresh_tokens", topics)

    def test_publish_realtime_filters_topics_per_subscriber(self) -> None:
        loop = asyncio.new_event_loop()
        try:
            all_token, all_queue = realtime.register_subscriber(loop, None)
            device_token, device_queue = realtime.register_subscriber(
                loop, frozenset({"devices"})
            )
            try:
                realtime.publish_realtime("devices", {"id": 1})
                realtime.publish_realtime("reports", {"id": 2})
                all_events = self._drain(loop, all_queue)
                device_events = self._drain(loop, device_queue)
                self.assertEqual([e["topic"] for e in all_events], ["devices", "reports"])
                self.assertEqual([e["topic"] for e in device_events], ["devices"])
                self.assertTrue(all_events[0]["id"])
                self.assertEqual(all_events[0]["origin"], realtime._INSTANCE_ID)
            finally:
                realtime.unregister_subscriber(all_token)
                realtime.unregister_subscriber(device_token)
        finally:
            loop.close()

    def test_db_commit_publishes_topics_and_rollback_does_not(self) -> None:
        loop = asyncio.new_event_loop()
        token, queue = realtime.register_subscriber(loop, None)
        try:
            device = Device(
                name="rt-device",
                host="10.0.0.9",
                vendor="huawei",
                device_type="switch",
                region="a",
                protocol="ssh",
                port=22,
            )
            self.db.add(device)
            self.db.commit()
            events = self._drain(loop, queue)
            topics = {e["topic"] for e in events}
            self.assertTrue({"devices", "dashboard", "system_info"}.issubset(topics))

            # 回滚事务不应发布任何失效事件
            self.db.add(
                Device(
                    name="rollback-device",
                    host="10.0.0.10",
                    vendor="huawei",
                    device_type="switch",
                    region="a",
                    protocol="ssh",
                    port=22,
                )
            )
            self.db.rollback()
            self.assertEqual(self._drain(loop, queue), [])

            # 批量更新（不经过实例 flush）同样应触发提交钩子
            self.db.query(Device).filter(Device.id == device.id).update(
                {Device.name: "rt-device-2"}, synchronize_session=False
            )
            self.db.commit()
            bulk_topics = {e["topic"] for e in self._drain(loop, queue)}
            self.assertTrue({"devices", "dashboard"}.issubset(bulk_topics))
        finally:
            realtime.unregister_subscriber(token)
            loop.close()

    def test_sse_frame_format_and_topic_filter(self) -> None:
        envelope = realtime.make_event("devices", {"count": 2})
        frame = realtime_api._sse_frame(envelope).decode("utf-8")
        lines = frame.strip().split("\n")
        self.assertTrue(lines[0].startswith("id: "))
        self.assertTrue(lines[1].startswith("data: "))
        payload = json.loads(lines[1][len("data: ") :])
        self.assertEqual(payload["topic"], "devices")
        self.assertEqual(payload["data"], {"count": 2})
        self.assertTrue(frame.endswith("\n\n"))

        self.assertIsNone(realtime_api._parse_topic_filter(None))
        self.assertEqual(
            realtime_api._parse_topic_filter("devices, dashboard"),
            frozenset({"devices", "dashboard"}),
        )

    def test_stream_credentials_check_token_version_and_active_state(self) -> None:
        user = User(
            username="stream-user",
            full_name="Stream User",
            hashed_password="hash",
            role="viewer",
            is_active=True,
            token_version=3,
        )
        self.db.add(user)
        self.db.commit()
        self.db.refresh(user)
        from app.core.security import create_access_token

        token = create_access_token(user.username, user.role, user.token_version)
        with mock.patch.object(realtime_api, "SessionLocal", self.SessionLocal):
            user_id, version, expires_at = realtime_api._authenticate_stream(token)
            self.assertEqual(user_id, user.id)
            self.assertEqual(version, 3)
            self.assertGreater(expires_at, 0)
            self.assertTrue(realtime_api._stream_subject_valid(user_id, version))
            # token_version 变化（改密）后流应判定失效，主动断开让前端重新登录
            self.assertFalse(realtime_api._stream_subject_valid(user_id, version + 1))
            user.is_active = False
            self.db.commit()
            self.assertFalse(realtime_api._stream_subject_valid(user_id, version))

    def test_stream_rejects_must_change_password_user(self) -> None:
        from fastapi import HTTPException

        from app.core.security import create_access_token

        user = User(
            username="pending-user",
            full_name="Pending User",
            hashed_password="hash",
            role="admin",
            is_active=True,
            must_change_password=True,
            token_version=0,
        )
        self.db.add(user)
        self.db.commit()
        self.db.refresh(user)
        token = create_access_token(user.username, user.role, user.token_version)
        with mock.patch.object(realtime_api, "SessionLocal", self.SessionLocal):
            # 待改密账号禁止建立实时推送连接，也不允许存量连接继续存活
            with self.assertRaises(HTTPException) as ctx:
                realtime_api._authenticate_stream(token)
            self.assertEqual(ctx.exception.status_code, 403)
            self.assertFalse(
                realtime_api._stream_subject_valid(user.id, user.token_version)
            )
            # 完成改密清除标记后即可建立连接
            user.must_change_password = False
            self.db.commit()
            user_id, version, _ = realtime_api._authenticate_stream(token)
            self.assertEqual((user_id, version), (user.id, user.token_version))


if __name__ == "__main__":
    unittest.main()
