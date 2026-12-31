# 后端镜像：用于 API / worker / beat / servers（RADIUS 与文件服务器独立进程）
# 构建命令（在项目根目录执行）：
#   docker build -f backend/Dockerfile -t netauto-api:latest ./backend
# Compose 通过 target: backend 复用该镜像。

FROM python:3.12-slim AS backend

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# 自动发现 SSH / Telnet 前通过原生 ICMP 探测 IP 连通性，无法使用原始套接字时回退系统 ping，镜像内安装 iputils-ping。
RUN apt-get update \
    && apt-get install -y --no-install-recommends iputils-ping \
    && rm -rf /var/lib/apt/lists/*

# 构建上下文是 backend/，COPY 路径直接相对于该目录
COPY requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY . ./

# 独立服务器进程统一启动脚本（Dockerfile 构建上下文为 backend/）
RUN chmod +x /app/start_servers.sh && mkdir -p /app/data /app/logs

EXPOSE 8000

# 关闭 Uvicorn 自带代理头信任（--no-proxy-headers）：来源 IP 与 HTTPS 判断统一由应用层
# 依据 TRUSTED_PROXIES 解析，避免 --forwarded-allow-ips=* 信任任意来源导致 X-Forwarded-For 伪造。
# 仅在 Compose 内网使用，不要将该端口直接暴露到公网。
# --timeout-graceful-shutdown 5：收到停止信号后最多等待 5 秒关闭现有 HTTP 连接，
# 避免 Uvicorn 默认无限等待连接导致被 Docker stop_grace_period 强杀。
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-proxy-headers", "--timeout-graceful-shutdown", "5"]
