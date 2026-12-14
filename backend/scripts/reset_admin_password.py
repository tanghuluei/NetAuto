"""重置管理员密码（不影响其他业务数据）。

用法（在 backend 目录下）：
    python -m scripts.reset_admin_password
    python -m scripts.reset_admin_password --password Huawei@123

不传 --password 时读取 .env / 环境变量中的 ADMIN_USERNAME 与 ADMIN_PASSWORD。
重置后会清除“首次登录强制改密”，并递增 token_version 让旧登录立即失效。
"""

import sys

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

from app.core.config import get_settings
from app.core.db import SessionLocal
from app.core.security import hash_password
from app.models import User


def main() -> None:
    settings = get_settings()
    username = settings.admin_username
    password = settings.admin_password

    if "--password" in sys.argv:
        index = sys.argv.index("--password")
        if index + 1 < len(sys.argv):
            password = sys.argv[index + 1]

    if not password:
        print("ADMIN_PASSWORD 为空，请先在 .env 中设置，或使用 --password 指定新密码。")
        raise SystemExit(1)

    db = SessionLocal()
    try:
        user = db.query(User).filter(User.username == username).first()
        if user is None:
            print(f"未找到用户 {username}，请先启动一次服务以创建管理员账号。")
            raise SystemExit(1)

        user.hashed_password = hash_password(password)
        user.must_change_password = False
        user.is_active = True
        user.role = "admin"
        # 递增版本号，使该账号已签发的旧 Token 立即失效
        user.token_version = (user.token_version or 0) + 1
        db.commit()
        print(f"已重置管理员 {username} 的密码，旧登录令牌已失效。")
    finally:
        db.close()


if __name__ == "__main__":
    main()
