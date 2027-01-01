"""配置检查结果设备 IP 快照测试：创建记录时保存设备 host，序列化详情返回设备IP。"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from app.api.serializers import config_check_run_dict  # noqa: E402
from app.core.db import Base  # noqa: E402
from app.models import (  # noqa: E402
    ConfigCheckResult,
    ConfigCheckRule,
    Device,
)
from app.services.config_check_service import create_config_check_run  # noqa: E402


class ConfigCheckDeviceIpTest(unittest.TestCase):
    """验证检查详情结果包含设备 IP 快照，且设备后续改地址不影响历史记录。"""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        db_path = Path(self.temp_dir.name) / "config_check_device_ip.db"
        self.engine = create_engine(
            f"sqlite:///{db_path.as_posix()}",
            connect_args={"check_same_thread": False},
        )
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine, autoflush=False, expire_on_commit=False)

    def tearDown(self) -> None:
        self.engine.dispose()
        self.temp_dir.cleanup()

    def test_run_results_store_and_serialize_device_ip_snapshot(self) -> None:
        with self.Session() as db:
            device = Device(
                name="核心交换机",
                host="10.0.0.10",
                port=22,
                vendor="h3c",
                protocol="ssh",
            )
            rule = ConfigCheckRule(name="安全基线检查", check_type="unified", created_by="admin")
            db.add_all([device, rule])
            db.commit()
            db.refresh(device)
            db.refresh(rule)

            run = create_config_check_run(
                db,
                rule,
                [device.id],
                "live",
                "admin",
                max_concurrency=4,
            )
            record = (
                db.query(ConfigCheckResult)
                .filter(ConfigCheckResult.run_id == run.id)
                .one()
            )
            self.assertEqual(record.device_ip, "10.0.0.10")

            data = config_check_run_dict(run, with_results=True)
            self.assertEqual(data["results"][0]["device_ip"], "10.0.0.10")

            # 设备后续修改管理 IP，历史检查结果仍保留创建时的快照
            device.host = "10.0.0.99"
            db.commit()
            db.refresh(record)
            self.assertEqual(record.device_ip, "10.0.0.10")


if __name__ == "__main__":
    unittest.main()
