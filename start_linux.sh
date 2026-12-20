#!/usr/bin/env bash
# ============================================================
# NetAuto 开发启动脚本（Linux / macOS，前后端分离）
#
# 后端：FastAPI  http://localhost:8000  （只提供 API）
# 前端：Vite     http://localhost:5173  （页面 + 热更新）
#
# 说明：
# - 不再自动生成演示数据；首次启动会创建初始管理员 admin（初始密码取 INITIAL_ADMIN_PASSWORD，开发默认 admin123）。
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
# 管理员账号固定为 admin，初始密码由 INITIAL_ADMIN_PASSWORD 决定（开发默认 admin123，生产必须显式配置），重置密码请执行：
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

# ---------- 6. 启动后端、独立服务器与前端 ----------
BACKEND_PID=""
RADIUS_PID=""
FILE_SERVER_PID=""
WORKER_PID=""
BEAT_PID=""

cleanup() {
    for pid in "$FILE_SERVER_PID" "$RADIUS_PID" "$BEAT_PID" "$WORKER_PID" "$BACKEND_PID"; do
        if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
            kill "$pid" 2>/dev/null || true
        fi
    done
    for pid in "$FILE_SERVER_PID" "$RADIUS_PID" "$BEAT_PID" "$WORKER_PID" "$BACKEND_PID"; do
        if [ -n "$pid" ]; then
            wait "$pid" 2>/dev/null || true
        fi
    done
}
trap cleanup EXIT INT TERM

echo ""
echo "启动后端: http://localhost:$BACKEND_PORT"
echo "启动前端: http://localhost:$VITE_PORT"
echo "API 文档: http://localhost:$BACKEND_PORT/api/docs"
echo "独立服务器: RADIUS 与文件服务器（FTP/TFTP）进程"
echo "初始管理员: admin / ${INITIAL_ADMIN_PASSWORD:-admin123}（首次登录强制改密）"
echo "重置管理员密码: cd backend && ../.venv/bin/python -m scripts.reset_admin_password --password <新密码>"
echo "按 Ctrl+C 同时停止前后端与独立服务器进程。"
echo ""

(
    cd backend
    exec "../.venv/bin/python" -m uvicorn app.main:app --reload --reload-dir app --host 0.0.0.0 --port "$BACKEND_PORT" --timeout-graceful-shutdown 5
) &
BACKEND_PID=$!

# 等待后端健康检查通过，避免前端首次请求直接失败
READY=0
for ((i = 0; i < 60; i++)); do
    if ! kill -0 "$BACKEND_PID" 2>/dev/null; then
        echo "[错误] 后端启动失败，请查看上方日志。"
        exit 1
    fi
    if "$VENV_PY" - "$BACKEND_PORT" <<'PY' >/dev/null 2>&1
import sys
import urllib.request

port = sys.argv[1]
try:
    urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1)
except Exception:
    raise SystemExit(1)
PY
    then
        READY=1
        break
    fi
    sleep 1
done

if [ "$READY" -ne 1 ]; then
    echo "[错误] 后端健康检查超时，请查看上方日志。"
    exit 1
fi

mkdir -p logs

# 独立服务器进程：FTP/TFTP 文件服务器与 RADIUS 服务，各自独立进程并自动同步页面配置
echo "启动独立文件服务器进程（FTP/TFTP，日志位于 logs/file-server.log）"
(
    cd backend
    exec "../.venv/bin/python" -m app.servers.file_server
) >> "$PWD/logs/file-server.log" 2>&1 &
FILE_SERVER_PID=$!
echo "启动独立 RADIUS 服务进程（日志位于 logs/radius-server.log）"
(
    cd backend
    exec "../.venv/bin/python" -m app.servers.radius_server
) >> "$PWD/logs/radius-server.log" 2>&1 &
RADIUS_PID=$!

# TASK_MODE=celery 时同时启动 Worker 与 Beat，避免仅启动 API 导致任务全部回退本地线程
if [ "${TASK_MODE:-}" = "celery" ]; then
    echo "任务模式 TASK_MODE=celery：同时启动 Celery Worker 与 Beat（日志位于 logs/celery-*.log）"
    (
        cd backend
        exec "../.venv/bin/python" -m celery -A app.workers.celery_app.celery_app worker --pool=threads --concurrency=4 -l info
    ) >> "$PWD/logs/celery-worker.log" 2>&1 &
    WORKER_PID=$!
    (
        cd backend
        exec "../.venv/bin/python" -m celery -A app.workers.celery_app.celery_app beat -l info --schedule data/celerybeat-schedule
    ) >> "$PWD/logs/celery-beat.log" 2>&1 &
    BEAT_PID=$!
fi

cd frontend
npm run dev
