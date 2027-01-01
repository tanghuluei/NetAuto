"""业务工单分页上限测试：列表与待审批接口均支持前端全站统一的 500 条/页。"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from app.api.network_requests import router as network_requests_router  # noqa: E402
from app.core.db import Base, get_db  # noqa: E402
from app.core.deps import require_applicant, require_approver  # noqa: E402
from app.models import MacWhitelist  # noqa: E402


class NetworkRequestPaginationTest(unittest.TestCase):
    """验证工单列表与待审批接口不会把统一分页选项 500 截断或返回校验错误。"""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        db_path = Path(self.temp_dir.name) / "network_requests.db"
        self.engine = create_engine(
            f"sqlite:///{db_path.as_posix()}",
            connect_args={"check_same_thread": False},
        )
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine, autoflush=False, expire_on_commit=False)

        # 待审批列表与列表接口共享同一批 260 条工单，超过旧上限 200 以便验证放宽到 500
        with self.Session() as db:
            db.add_all(
                [
                    MacWhitelist(
                        mac_address=f"AA-BB-CC-DD-{(index >> 8) & 0xFF:02X}-{index & 0xFF:02X}",
                        user_name=f"用户{index}",
                        biz_type="OA",
                        locations=["A栋"],
                        wifi_name="OA-WiFi",
                        reason="分页上限测试",
                        status="pending",
                        applicant_name="测试申请人",
                    )
                    for index in range(260)
                ]
            )
            db.commit()

        # 两个接口均依赖管理员身份：审批权限对 admin 恒通过，避免测试依赖额外配置表
        admin = SimpleNamespace(id=1, username="admin", role="admin", is_active=True)
        app = FastAPI()
        app.include_router(network_requests_router, prefix="/api")

        def override_get_db():
            db = self.Session()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db] = override_get_db
        app.dependency_overrides[require_applicant] = lambda: admin
        app.dependency_overrides[require_approver] = lambda: admin
        self.client = TestClient(app)

    def tearDown(self) -> None:
        self.client.close()
        self.engine.dispose()
        self.temp_dir.cleanup()

    def test_list_accepts_page_size_500_without_truncation(self) -> None:
        response = self.client.get(
            "/api/network/mac-whitelist",
            params={"page": 1, "page_size": 500},
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["total"], 260)
        self.assertEqual(body["page_size"], 500)
        self.assertEqual(len(body["items"]), 260)

    def test_pending_approval_accepts_page_size_500(self) -> None:
        response = self.client.get(
            "/api/network/mac-whitelist/pending-approval",
            params={"page": 1, "page_size": 500},
        )
        # 旧实现 Query(..., le=200) 会直接返回 422，且未校验上限时也只允许 200 条
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["total"], 260)
        self.assertEqual(body["page_size"], 500)
        self.assertEqual(len(body["items"]), 260)


if __name__ == "__main__":
    unittest.main()
