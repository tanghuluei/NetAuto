"""清空数据库并重新初始化（删除全部业务数据）。

用法（在 backend 目录下）：
    python -m scripts.reset_database --yes

生产环境请先确认已备份需要保留的数据。该脚本会删除所有表后重建，
只保留重新创建的初始管理员账号 admin；初始口令随机生成且仅在创建时输出一次，
首次登录强制修改密码。
"""

import shutil
import sys

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

from app.core.config import get_settings
from app.core.db import Base, SessionLocal, engine, init_db
from app.services.bootstrap import ensure_admin


def main() -> None:
    if "--yes" not in sys.argv:
        print("该操作会删除全部数据。确认请追加 --yes 参数。")
        raise SystemExit(1)

    import app.models  # noqa: F401  注册全部模型

    print("正在删除全部表...")
    Base.metadata.drop_all(bind=engine)
    print("正在重建表结构...")
    init_db()
    ensure_admin()

    if "--clear-logs" in sys.argv:
        log_dir = get_settings().log_path
        shutil.rmtree(log_dir, ignore_errors=True)
        print(f"已清理日志目录: {log_dir}")

    db = SessionLocal()
    try:
        print("数据库已重置。")
        print(
            "已创建初始管理员账号 admin：随机初始口令仅在上方（启动日志）输出一次，首次登录必须修改密码。"
        )
        print(
            "若未看到初始口令或需要重置：在 backend 目录执行 ",
            "python -m scripts.reset_admin_password --password <新密码>",
        )
    finally:
        db.close()


if __name__ == "__main__":
    main()
