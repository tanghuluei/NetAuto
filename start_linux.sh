#!/usr/bin/env bash
# ============================================================
# NetAuto 开发启动脚本（Linux / macOS，前后端分离）
#
# 后端：FastAPI  http://localhost:8000  （只提供 API）
# 前端：Vite     http://localhost:5173  （页面 + 热更新）
#
# 说明：
# - 不再自动生成演示数据；首次启动会创建初始管理员 admin，初始口令随机生成并仅在首次创建时输出一次到启动日志 / 控制台，首次登录强制改密。
# - 修改端口：BACKEND_PORT=8001 FRONTEND_PORT=5174 ./start.sh
# ============================================================

set -euo pipefail

cd "$(dirname "$0")"

# ---------- 0. 读取根目录 .env 环境变量 ----------
# 启动时先读取根目录 .env 并导出到当前进程环境；外部已设置的变量优先，不覆盖。
if [ -f ".env" ]; then
    while IFS= read -r line || [ -n "$line" ]; do
        line="${line%$'\r'}"
        # 去掉行首空白与注释 / 空行
        line="${line#"${line%%[![:space:]]*}"}"
        if [ -z "$line" ]; then
            continue
        fi
        case "$line" in
            \#*) continue ;;
        esac
        line="${line#export }"
        case "$line" in
            *=*) ;;
            *) continue ;;
        esac
        key="${line%%=*}"
        value="${line#*=}"
        # 去掉键两侧空白，并移除值两端成对引号
        key="${key%"${key##*[![:space:]]}"}"
        key="${key#"${key%%[![:space:]]*}"}"
        case "$key" in
            ''|*[!A-Za-z0-9_]*) continue ;;
        esac
        case "$value" in
            \"*\") value="${value#\"}"; value="${value%\"}" ;;
            \'*\') value="${value#\'}"; value="${value%\'}" ;;
        esac
        if ! printenv "$key" >/dev/null 2>&1; then
            export "$key=$value"
        fi
    done < ".env"
fi

# 以下默认值仅在外部未设置且 .env 未配置时生效。
# 注意：SECRET_KEY / CREDENTIAL_KEY 轮换后，已加密保存的设备密码将无法解密；
# 管理员账号为 admin，初始口令随机生成并仅在首次创建时输出一次，首次登录强制改密，重置密码请执行：
#   python -m scripts.reset_admin_password --password <新密码>
if [ -z "${SECRET_KEY:-}" ]; then
    export SECRET_KEY="cm4R7tuB4gc61Yn-EUPz4aBRDshpwQamenZK7Sb-p7Sikuywog8Lj4YAy8omyxXA"
fi
if [ -z "${CREDENTIAL_KEY:-}" ]; then
    export CREDENTIAL_KEY="cJ59xlkRSyQN-TF4zzx7hhbUXuob_IkBydjkLld-Vsc="
fi

if [ -z "${BACKEND_PORT:-}" ]; then
    BACKEND_PORT="8000"
fi
if [ -z "${VITE_PORT:-}" ] && [ -n "${FRONTEND_PORT:-}" ]; then
    VITE_PORT="$FRONTEND_PORT"
fi
if [ -z "${VITE_PORT:-}" ]; then
    VITE_PORT="5173"
fi
if [ -z "${FRONTEND_PORT:-}" ]; then
    FRONTEND_PORT="$VITE_PORT"
fi
if [ -z "${VITE_API_PROXY:-}" ]; then
    VITE_API_PROXY="http://localhost:$BACKEND_PORT"
fi
export BACKEND_PORT FRONTEND_PORT VITE_PORT VITE_API_PROXY
VENV_PY="$PWD/.venv/bin/python"
STAMP="$PWD/.venv/.requirements.stamp"

echo "========================================"
echo "  NetAuto 网络自动化平台（开发模式）"
echo "========================================"

# ---------- 1. 检查 Python ----------
if command -v python3 >/dev/null 2>&1; then
    PY=python3
elif command -v python >/dev/null 2>&1; then
    PY=python
else
    echo "[错误] 未找到 Python，请先安装 Python 3.11 或更高版本。"
    exit 1
fi

if ! "$PY" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)'; then
    echo "[错误] Python 版本过低，需要 3.11 或更高版本。"
    exit 1
fi
echo "[检查] Python 版本正常"

[ -f "backend/requirements.txt" ] || { echo "[错误] 找不到 backend/requirements.txt"; exit 1; }
[ -d "frontend" ] || { echo "[错误] 找不到 frontend 目录"; exit 1; }

# ---------- 2. 创建虚拟环境 ----------
if [ ! -x "$VENV_PY" ]; then
    echo "[1/3] 创建虚拟环境 .venv"
    "$PY" -m venv .venv || { echo "[错误] 虚拟环境创建失败"; exit 1; }
fi

# ---------- 3. 安装后端依赖 ----------
if [ ! -f "$STAMP" ] || [ "backend/requirements.txt" -nt "$STAMP" ]; then
    echo "[2/3] 安装后端依赖，请稍候..."
    "$VENV_PY" -m pip install -r backend/requirements.txt || { echo "[错误] 后端依赖安装失败"; exit 1; }
    touch "$STAMP"
else
    echo "[2/3] 后端依赖已安装，跳过"
fi

# ---------- 4. 准备环境变量 ----------
if [ ! -f ".env" ]; then
    if [ -f ".env.example" ]; then
        cp ".env.example" ".env"
        echo "[提示] 已从 .env.example 创建根目录 .env"
        echo "       请按需修改 SECRET_KEY、CREDENTIAL_KEY，然后重新启动。"
    else
        echo "[警告] 未找到根目录 .env，请参考 .env.example 创建。"
    fi
fi

# ---------- 5. 安装前端依赖 ----------
if ! command -v npm >/dev/null 2>&1; then
    echo "[错误] 未找到 npm，请先安装 Node.js 20 或更高版本。"
    exit 1
fi
if [ ! -d "frontend/node_modules" ]; then
    echo "[3/3] 安装前端依赖，请稍候..."
    (cd frontend && npm install --no-audit --no-fund) || { echo "[错误] npm install 失败"; exit 1; }
else
    echo "[3/3] 前端依赖已安装，跳过"
fi

# ---------- 6. 通过看门狗启动整套本地业务 ----------
# 本地模式：看门狗先以单进程拉起 API 并一次性等待 /health 就绪，再拉起文件服务器、RADIUS、Celery（可选）与前端；
# 运行期不做健康探测，只按进程退出逐服务自动拉起（每服务 1 小时最多 2 次，满额等待窗口释放后继续重试；
# 进程退出确认后与拉起失败按 3s→10s→30s→1min→2min→5min 指数退避，稳定运行 10 分钟重置退避层级、满 24 小时清空窗口计数）；
# API 代码变更由看门狗防抖后重启（不计配额）；主循环卡死由应用内自愈超时退出（退出码 75）后拉起；
# 按 Ctrl+C 停止全部业务进程并退出，数据库与 Redis 不受管理。
mkdir -p logs

echo ""
echo "启动后端: http://localhost:$BACKEND_PORT"
echo "启动前端: http://localhost:$VITE_PORT"
echo "API 文档: http://localhost:$BACKEND_PORT/api/docs"
echo "独立服务器: RADIUS 与文件服务器（FTP/TFTP）由看门狗在 API 启动就绪后启动"
echo "初始管理员: admin（初始口令随机生成，仅首次创建时在启动日志输出一次，首次登录强制改密）"
echo "重置管理员密码: cd backend && ../.venv/bin/python -m scripts.reset_admin_password --password <新密码>"
echo "业务日志: 后端服务日志 logs/backend.log/<服务名>/<服务名>.log（api / file-server / radius-server / celery-worker / celery-beat / watchdog），前端日志 logs/frontend.log/frontend.log"
echo "按 Ctrl+C 正常停止全部业务；服务进程退出（含应用内自愈超时主动退出）时看门狗自动拉起该服务（每服务 1 小时最多 2 次，满额等待窗口释放自动重试）。"
echo "进程退出确认后与拉起失败按指数退避重试；API 代码变更由看门狗防抖后重启；详情请查看 logs/backend.log/watchdog/watchdog.log。"
echo ""

cd backend
exec "$VENV_PY" -m app.watchdog local
