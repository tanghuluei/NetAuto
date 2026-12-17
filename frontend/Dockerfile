# 前端镜像：Node 构建 + Nginx 托管静态文件
# 构建命令（在项目根目录执行）：
#   docker build -f frontend/Dockerfile -t netauto-web:latest ./frontend
# Compose 通过 target: web 构建最终镜像。

FROM node:20-alpine AS web-build

WORKDIR /app

# 构建上下文是 frontend/，COPY 路径直接相对于该目录
COPY package.json package-lock.json ./
RUN npm ci --no-audit --no-fund

COPY . ./
RUN npm run build


FROM nginx:1.27-alpine AS web

COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=web-build /app/dist /usr/share/nginx/html

EXPOSE 80
