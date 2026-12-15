# 单仓库多阶段镜像：backend 目标用于 API / worker / beat，web 目标用于 Nginx 前端。
# 构建上下文为项目根目录，例如：
#   docker build --target backend -t netauto-api .
#   docker build --target web -t netauto-web .

FROM python:3.12-slim AS backend

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY backend/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY backend/ ./

RUN mkdir -p /app/data /app/logs

EXPOSE 8000

# 信任 Nginx 容器转发的 X-Forwarded-* 头，保证系统日志记录真实客户端 IP。
# 仅在 Compose 内网使用，不要将该端口直接暴露到公网。
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips=*"]


FROM node:20-alpine AS web-build

WORKDIR /app

COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund

COPY frontend/ ./
RUN npm run build


FROM nginx:1.27-alpine AS web

COPY frontend/nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=web-build /app/dist /usr/share/nginx/html

EXPOSE 80
