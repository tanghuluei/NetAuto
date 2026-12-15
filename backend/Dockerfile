# 后端镜像：用于 API / worker / beat
# 构建命令（在项目根目录执行）：
#   docker build -f backend/Dockerfile -t netauto-api:latest ./backend
# Compose 通过 target: backend 复用该镜像。

FROM python:3.12-slim AS backend

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# 构建上下文是 backend/，COPY 路径直接相对于该目录
COPY requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY . ./

RUN mkdir -p /app/data /app/logs

EXPOSE 8000

# 信任 Nginx 容器转发的 X-Forwarded-* 头，保证系统日志记录真实客户端 IP。
# 仅在 Compose 内网使用，不要将该端口直接暴露到公网。
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips=*"]
