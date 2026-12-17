"""重置管理员密码（不影响其他业务数据）。

用法（在 backend 目录下）：
    python -m scripts.reset_admin_password --password Huawei@123

管理员账号固定为 admin，必须通过 --password 显式指定新密码；
新密码需满足长度要求，且至少包含大写字母、小写字母、数字、特殊符号中的 2 种类型。
重置后会清除“首次登录强制改密”，并递增 token_version 让旧登录立即失效。
"""

import sys

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

from app.core.db import SessionLocal
from app.core.security import hash_password, validate_password_policy
from app.models import User
from app.services.bootstrap import INITIAL_ADMIN_USERNAME
from app.services.settings_service import get_runtime_settings


def main() -> None:
    username = INITIAL_ADMIN_USERNAME
    password = ""

    if "--password" in sys.argv:
        index = sys.argv.index("--password")
        if index + 1 < len(sys.argv):
            password = sys.argv[index + 1]

    if not password:
        print("请使用 --password 指定新密码，例如：--password Huawei@123")
        raise SystemExit(1)

    db = SessionLocal()
    try:
        user = db.query(User).filter(User.username == username).first()
        if user is None:
            print(f"未找到用户 {username}，请先启动一次服务以创建管理员账号。")
            raise SystemExit(1)

        min_length = int(
            getattr(get_runtime_settings(db), "password_min_length", 6) or 6
        )
        policy_error = validate_password_policy(password, min_length)
        if policy_error:
            print(policy_error)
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
