#!/bin/sh
# ============================================================
# 独立服务器进程统一启动脚本（Docker servers 容器 / Linux 手动运行）
# 同一容器内启动 RADIUS 与 FTP/TFTP 两个独立进程；任一进程异常退出或收到
# 停止信号时，向另一个进程发送 SIGTERM 并等待其优雅退出。
# ============================================================
set -eu

RADIUS_PID=""
FILE_SERVER_PID=""

cleanup() {
    trap - TERM INT EXIT
    if [ -n "$RADIUS_PID" ]; then
        kill -TERM "$RADIUS_PID" 2>/dev/null || true
    fi
    if [ -n "$FILE_SERVER_PID" ]; then
        kill -TERM "$FILE_SERVER_PID" 2>/dev/null || true
    fi
    if [ -n "$RADIUS_PID" ]; then
        wait "$RADIUS_PID" 2>/dev/null || true
    fi
    if [ -n "$FILE_SERVER_PID" ]; then
        wait "$FILE_SERVER_PID" 2>/dev/null || true
    fi
}

trap 'cleanup; exit 0' TERM INT

# 两个独立进程分别注入服务日志标识，写入 logs/backend.log/<服务名>/<服务名>.log
NETAUTO_LOG_SERVICE=radius-server python -m app.servers.radius_server &
RADIUS_PID=$!
NETAUTO_LOG_SERVICE=file-server python -m app.servers.file_server &
FILE_SERVER_PID=$!

EXIT_CODE=0
while :; do
    if ! kill -0 "$RADIUS_PID" 2>/dev/null; then
        wait "$RADIUS_PID" || EXIT_CODE=$?
        echo "[servers] RADIUS 服务进程已退出（code=$EXIT_CODE），准备停止文件服务器" >&2
        break
    fi
    if ! kill -0 "$FILE_SERVER_PID" 2>/dev/null; then
        wait "$FILE_SERVER_PID" || EXIT_CODE=$?
        echo "[servers] 文件服务器进程已退出（code=$EXIT_CODE），准备停止 RADIUS 服务" >&2
        break
    fi
    sleep 1
done

cleanup
exit "$EXIT_CODE"
