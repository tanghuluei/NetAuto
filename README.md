# NetAuto 网络自动化平台

面向企业网络运维团队的 Web 自动化平台：覆盖**设备资产与自动发现、配置生成、批量下发、文件传输、信息采集、配置检查、配置备份与对比、定时任务、业务工单、服务器管理（RADIUS / FTP / TFTP）、外部通知、报表中心以及系统日志 / RBAC**。

当前采用**前后端分离**架构：

- 后端 FastAPI 只提供 `/api` 接口，不托管前端静态文件；接口文档位于 `/api/docs`。
- 开发环境由 Vite 提供页面和热更新；生产环境由独立 Nginx 容器托管构建产物并反向代理 `/api`。
- 设备交互通过 Netmiko / Paramiko 等驱动；FTP/TFTP 文件服务器与 RADIUS 服务分别运行在独立进程。
- 后台任务支持 Celery + Redis，开发或降级场景由 `task_runner.py` 的本地回退 runner 执行。
- 运行日志统一写入项目根目录 `logs/`（不入库），业务配置与运行期系统设置保存在数据库。

平台不自动生成演示数据，也不提供“一键演示”。首次启动只创建初始管理员（账号 `admin`，初始口令随机生成并仅在首次创建时输出一次到启动日志 / 控制台）。**无论生产还是非生产环境，首次登录都必须先修改密码，后端在改密完成前仅放行本人信息与改密接口，其余业务接口与实时推送一律拒绝**。Mock 驱动默认关闭，仅用于测试。

> 本文档侧重**项目原理、目录结构、主要逻辑、并发与部署运维**，便于快速了解并接手项目；逐步界面操作请参见 `NetAuto使用说明书.docx`。

---

## 目录

1. [快速开始](#1-快速开始)
2. [核心原理与主要逻辑](#2-核心原理与主要逻辑)
3. [目录结构](#3-目录结构)
4. [并发、运行模式与设备锁](#4-并发运行模式与设备锁)
5. [部署拓扑与本地服务看门狗](#5-部署拓扑与本地服务看门狗)
6. [环境变量与系统设置](#6-环境变量与系统设置)
7. [日志系统](#7-日志系统)
8. [安全与可靠性](#8-安全与可靠性)
9. [主要 API](#9-主要-api)
10. [大规模部署、已知限制与 FAQ](#10-大规模部署已知限制与-faq)
11. [开发约定](#11-开发约定)

---

## 1. 快速开始

### 1.1 方式 0：一键开发启动（推荐）

项目根目录提供 `start_windows.bat`（Windows）与 `start_linux.sh`（Linux / macOS）。脚本流程：

1. 读取根目录 `.env` 并导出到当前启动进程；外部已设置的同名变量优先，不会被 `.env` 覆盖。
2. 检查 Python 3.11+ 与 Node.js / npm。
3. 创建 `.venv` 并安装后端依赖；当 `backend/requirements.txt` 更新时间晚于 `.venv/.requirements.stamp` 时自动重装，避免新增依赖（如 AD 域同步的 `ldap3`）漏装。
4. 安装前端依赖。
5. 若根目录缺少 `.env`：存在 `.env.example` 时自动复制；**当前仓库未提供 `.env.example`，脚本只打印警告、不会中止**。请先手工创建 `.env`，至少配置 `SECRET_KEY`、`CREDENTIAL_KEY`（生产环境还需 `CORS_ORIGINS` 等）。
6. 通过本地看门狗启动整套业务：Windows 上 `start_windows.bat` 执行 `python -m app.watchdog start`，在后台独立隐藏控制台运行看门狗；Linux / macOS 上 `start_linux.sh` 执行 `python -m app.watchdog local`，在前台运行看门狗。看门狗以单进程启动后端 `uvicorn app.main:app`（不再使用 `--reload`），启动阶段一次性等待 API `/health` 就绪后启动：
   - 独立文件服务器进程 `python -m app.servers.file_server`（FTP / TFTP）；
   - 独立 RADIUS 服务进程 `python -m app.servers.radius_server`；
   - `RUNTIME_MODE=celery` 时的 Celery Worker / Beat；
   - 前端 Vite `npm run dev`。
7. 后端服务（API / 文件服务器 / RADIUS / Celery Worker / Celery Beat / 看门狗）日志按服务分别写入 `logs/backend.log/<服务名>/<服务名>.log`；前端 Vite 日志写入 `logs/frontend.log/frontend.log`。Windows 下看门狗与每个服务都在各自独立隐藏控制台运行，不弹出可见命令窗口；看门狗监测 `backend/app` 下 `.py` 代码文件变更，防抖后只自动重启 API（不计入自动拉起配额），不会因 `data` 下 SQLite 写入触发重启；各服务独立控制台互不干扰。`RUNTIME_MODE=eager` 时不启动 Worker / Beat。

> Windows 本地启动脚本在后台独立隐藏控制台启动看门狗后即返回，关闭启动脚本窗口不会停止任何服务；需要停止全部服务时运行 `stop_windows.bat`（或在 `backend` 目录执行 `.venv\Scripts\python.exe -m app.watchdog stop`），由看门狗逐个停止并清理子进程后退出。\`start_windows.bat\` / \`stop_windows.bat\` 使用 GBK（CP936）编码与 CRLF 行尾保存（\`.gitattributes\` 已固定 \`.bat\` 为 CRLF），避免 \`cmd\` 解析中文时错行导致命令未执行；读取 UTF-8 的 \`.env\` 时脚本会临时切换到 65001 代码页，读取后恢复 936，修改脚本时请保持该编码与行尾约定。Linux / macOS 启动脚本仍在前台运行看门狗，按 `Ctrl+C` 或关闭终端会停止全部业务进程并退出。无论前台还是后台模式，停止动作都不会触发自动重启。看门狗只负责进程托管与“进程退出 → 拉起”，运行期间不做健康探测：启动阶段一次性等待 API `/health` 就绪后拉起文件服务器、RADIUS、Celery Worker / Beat（仅 `RUNTIME_MODE=celery` 时启动）与前端 Vite；运行期间任一托管进程退出（包括应用内自愈以退出码 75 主动退出）时，由该服务独立后台恢复线程执行“停止旧进程 → 指数退避 / 窗口判断 → 自动拉起”，主循环不被停止或拉起阻塞，其他服务保持运行；**每个服务在 1 小时滑动窗口内最多自动拉起 2 次**，窗口满额时等待窗口释放后继续自动重试（不会永久停止自动拉起），进程退出确认后与拉起失败按 `3s→10s→30s→1min→2min→5min` 退避，稳定运行 10 分钟重置退避层级、满 24 小时清空窗口计数；API 代码变更由看门狗防抖后重启（不计配额）。主循环卡死由应用内自愈负责（详见 5.2）：API、Celery Worker / Beat、文件服务器、RADIUS 服务的主循环超过 `SELF_HEAL_TIMEOUT_SECONDS`（默认 300 秒）无推进时主动退出，交由看门狗或 Docker 拉起；前端 Vite 与 Docker Nginx 没有应用内自愈，只依赖进程退出拉起。PID 记录带进程创建时间校验避免 PID 复用误伤。看门狗全程不操作数据库与 Redis，`logs/.state/watchdog.lock` 防止重复启动多个本地看门狗实例。

默认地址（可用 `.env` 中的 `BACKEND_PORT` / `FRONTEND_PORT` / `VITE_PORT` / `VITE_API_PROXY` 修改，外部环境变量优先）：

- 前端页面：<http://localhost:5173>
- 后端 API：<http://localhost:8000>
- API 文档：<http://localhost:8000/api/docs>

```bat
start_windows.bat
rem 看门狗在后台独立隐藏控制台启动；需要停止全部本地服务时运行：
stop_windows.bat
```

```bash
chmod +x start_linux.sh && ./start_linux.sh
# 修改端口示例：BACKEND_PORT=8001 FRONTEND_PORT=5174 ./start_linux.sh
```

初始管理员账号为 `admin`，初始口令随机生成并仅在首次创建时输出一次到启动日志 / 控制台（首次登录强制改密）。`SECRET_KEY` / `CREDENTIAL_KEY` 修改或轮换后已登录令牌会失效、已加密设备密码将无法解密，请妥善保管。忘记管理员密码请使用下方重置脚本。

### 1.2 方式 A：Docker Compose（生产推荐）

1. 准备根目录 `.env`，至少填写：
   - `SECRET_KEY`：至少 32 位随机字符串；
   - `CREDENTIAL_KEY`：Fernet 密钥，必须显式配置；
   - `POSTGRES_PASSWORD`：数据库密码（不填时 Compose 默认 `netauto`，生产建议强密码覆盖；只在数据目录首次初始化时生效）；
   - `DEVICE_REGIONS` / `DEVICE_TYPES`（可选）：默认 `华东,华南,华北` / `核心交换机,接入交换机,路由器`；
   - `CORS_ORIGINS`：实际访问地址，不能包含 `*`。

生成示例：

```bash
python -c "import secrets; print(secrets.token_urlsafe(48))"
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

2. 创建外部网络（已存在可跳过）：`docker network create netauto-net`
3. 启动：`docker compose up -d --build`
4. 访问前端 <http://localhost:8080>（`WEB_PORT` 可改）、API 文档 <http://localhost:8080/api/docs>；使用账号 `admin` 与启动日志中输出的随机初始口令登录，首次登录强制修改密码。

Compose 服务拓扑：`web`（Nginx）、`api`、`servers`（RADIUS + 文件服务器）、`worker`（`--pool=threads --concurrency=8`）、`beat`、`db`（PostgreSQL）、`redis`。`APP_ENV=production`、`RUNTIME_MODE=celery`。`api` / `servers` / `worker` / `beat` 共享 `./data/app` 与 `./logs`。Celery Beat 调度状态保存在 `./data/app/celerybeat-schedule`。备份时请同时备份 `./data`（PostgreSQL / Redis / 应用数据）和 `./logs`。

`servers` 容器默认映射宿主机端口（均可在 `.env` 调整）：RADIUS 认证 / 计费 UDP `1812` / `1813`，FTP 控制 TCP `21`、被动端口 `30000-30100`、TFTP UDP `69`。文件服务器进程每秒轮询配置并自动重启对应服务；RADIUS 独立进程每秒轮询监听配置，页面保存监听地址 / 端口后自动热重载（新端口绑定失败会回滚到原监听并记录 `last_reload_error`），Docker 部署仍需同步调整 Compose 端口映射 / 环境变量并重建 `servers` 容器。RADIUS 与文件服务器每 10 秒写入运行心跳，页面超过 45 秒无心跳显示离线。

> `api` / `servers` / `worker` / `beat` 复用后端镜像（默认 `netauto-api:latest`），`web` 默认 `netauto-web:latest`；可通过 `NETAUTO_API_IMAGE` / `NETAUTO_WEB_IMAGE` 指定 GHCR 预构建镜像（如 `ghcr.io/<owner>/<repo>:main-api` / `main-web`），随后 `docker compose pull && docker compose up -d`。本地构建时 `backend/Dockerfile` 与 `frontend/Dockerfile` 分别通过 `target: backend` / `target: web` 选择阶段。`api` / `worker` / `beat` 的 `stop_grace_period` 为 `10s`，`servers` 为 `15s`；全部服务均使用 `restart: unless-stopped`，容器异常退出或应用内自愈以退出码 75 主动退出后由 Docker 自动拉起（`api`、`servers` 的文件服务器 / RADIUS、`worker`、`beat` 均接入应用内自愈，`web` 的 Nginx 静态站点无应用内自愈，仅依赖容器退出后拉起）。`api` 容器启动命令启用 `--timeout-graceful-shutdown 5`；本地看门狗以单进程 Uvicorn 启动 API 开发进程并启用 `--timeout-graceful-shutdown 2`，代码热重载由看门狗监测 `backend/app` 下 `.py` 文件变更后防抖重启（不再使用 Uvicorn `--reload`）。

### 1.3 方式 B：手动前后端分离开发

后端：

```bash
python -m venv .venv
.venv\Scripts\activate        # Windows；Linux/macOS：source .venv/bin/activate
pip install -r backend/requirements.txt
cd backend
# 配置统一放在项目根目录 .env；仓库未提供 .env.example，请手工创建 .env
uvicorn app.main:app --reload --reload-dir app --port 8000
```

前端另开终端：

```bash
cd frontend
npm install
npm run dev
```

如需 RADIUS 或文件服务器，在 `backend` 目录另起进程：`python -m app.servers.radius_server` / `python -m app.servers.file_server`（Windows 用 `..\.venv\Scripts\python.exe`，Linux / macOS 用 `../.venv/bin/python`）。访问 <http://localhost:5173>，Vite 代理 `/api` 到 `http://localhost:8000`；可用 `VITE_PORT=5174 VITE_API_PROXY=http://localhost:8001 npm run dev` 覆盖。

### 1.4 测试与类型检查

后端单元测试（标准库 `unittest`，无需额外测试依赖）：

```bash
# 在项目根目录执行（已提供 backend/tests/__init__.py 支持 -t backend）
python -m unittest discover -s backend/tests -t backend
# 或在 backend 目录执行
cd backend
python -m unittest discover -s tests
```

前端类型检查与构建（TypeScript 已开启 `strict`，`npm run type-check` 同时检查 `src` 与 `vite.config.ts`）：

```bash
cd frontend
npm ci
npm run type-check
npm run build
```

CI（`.github/workflows/ci.yml`）在 push / pull request 到 `main` 时自动执行后端编译与单元测试、前端类型检查与构建。后端代码需保持 Python 3.12 兼容（`backend/Dockerfile` 基础镜像与 CI 均为 Python 3.12）；包含类型注解的模块应使用 `from __future__ import annotations` 延迟注解求值或 `typing` 标准写法，避免在 3.12 下因 `threading.Lock | None` 等运行时类型运算导致模块导入失败。 单元测试替换模块内封装函数（如受信任代理解析使用 `proxy._getaddrinfo`），不要直接替换全局 `socket.getaddrinfo`，避免进程内其他线程的 DNS 调用干扰 `call_count` 等断言导致 CI 偶发失败。

### 1.5 数据维护脚本

清空数据库并重建（保留数据前请确认不需要）：

```bash
cd backend
python -m scripts.reset_database --yes
python -m scripts.reset_database --yes --clear-logs   # 同时清理 logs/
```

脚本会删除全部表、重建并创建初始管理员 `admin`（随机初始口令仅在创建时输出一次，首次登录必须修改密码），不会生成演示业务数据。

重置管理员密码（保留业务数据，账号固定为 `admin`）：

```bash
cd backend
..\.venv\Scripts\python.exe -m scripts.reset_admin_password --password Huawei@123
# Linux/macOS：../.venv/bin/python -m scripts.reset_admin_password --password Huawei@123
```

新密码必须通过 `--password` 显式传入并满足密码策略。脚本重置后会**清除待改密标记**（下次登录不再强制改密）并使该账号旧 Token 立即失效。

### 1.6 Mock 驱动

仅用于本地测试和冒烟测试，默认关闭：`ENABLE_MOCK_DRIVER=false`。测试时可在根目录 `.env` 临时设为 `true` 并重启后端；生产环境开启会被启动校验拒绝。

---

## 2. 核心原理与主要逻辑

### 2.1 总体请求链路

- 前端（Vue 3 + TypeScript + Element Plus + Pinia）通过 `/api` 调用 FastAPI；认证采用短效 JWT Access Token（默认 15 分钟）+ HttpOnly 可轮换 Refresh Token Cookie（登录保持时长默认 12 小时，可在「系统设置 → 超时设置」调整），密码 PBKDF2-SHA256 哈希存储。
- API 路由层只负责参数校验、权限校验与写入审计/业务记录；设备连接、模板渲染、采集、检查、下发等核心逻辑集中在 `app/services`。
- 耗时任务先落库生成业务记录（批量下发任务、业务工单下发 / 撤销任务及目标、采集运行、配置检查运行、定时任务运行、文件传输作业、通知发送记录、报表记录、AD 域手动同步记录等），再由 `app/services/task_runner.py` 派发到 Celery 或本地回退 runner 后台执行；执行线程每 60 秒刷新记录 `heartbeat_at`，调度检查会回收僵尸记录。
- 设备访问统一经 `app/drivers` 的 Netmiko 驱动或业务工单 / 文件传输 / 自动发现中的 Paramiko / 原生 socket 实现；每台设备操作前按物理端点（管理 IP + 端口 / DHCP IP）获取统一互斥锁，与自动化设备同端点串行执行。

### 2.2 模块速览

| 模块 | 核心逻辑 |
| --- | --- |
| 设备管理 | 设备台账（账号 / 密码 / 特权密码 Fernet 加密），区域 / 类型来自 `DEVICE_REGIONS` / `DEVICE_TYPES`；支持批量操作（下拉含批量编辑 / 批量删除）、Excel / CSV 导入、合并导出与分区域 zip 导出；设备自动发现仅通过定时任务配置，扫描成功后按任务内的多条分类策略顺序匹配（首个命中的启用策略决定区域 / 类型），未匹配策略的设备不写入并计入失败明细；跳过已存在 IP，重名自动加 `-重名` 后缀 |
| 配置生成 | Jinja2 沙箱模板 + `StrictUndefined`，AST 自动识别变量，渲染预览与复制；保存模板时直接覆盖当前模板内容，不保留历史版本 |
| 批量下发 | 创建即执行，按任务并发数（1~32，默认 20）逐台逐行原样下发；可配置失败即停与下发前自动备份（仅留档，不自动回滚）；列表操作详情 / 编辑（保存后重新执行）/ 删除，详情展开仅展示执行日志 |
| 文件传输 | SFTP / SCP / FTP / TFTP 上传下载，按“设备 × 文件”展示进度、大小与速率；并发默认 5、范围 1~32；完成后校验文件大小；支持编辑重跑（上传未重选文件沿用原文件）、删除清理作业目录；中转文件由定时任务“传输文件清理”清理；传输作业全部接口仅管理员可访问，所有管理员共享全部作业与下载权限（`created_by` 仅用于审计）；下载方向目标成功后文件传输页通过 SSE 自动触发浏览器下载 |
| 信息采集 | 采集模板可按厂商维护“命令 + TextFSM”，保存前校验 TextFSM 语法；中英映射表自动汇总表头字段；结果仅导出 Excel；编辑保存后重新执行；删除模板保留历史结果 |
| 配置检查 | 统一型规则（配置块分支 + 整份配置步骤）；配置块按起止条件提取并逐块判断分支，整份配置步骤仅检查未被配置块覆盖的文本；检查项使用序号组合表达式；来源支持实时抓取 / 最近备份并自动回退；并发 1~32、默认 20；无导出功能 |
| 配置备份与对比 | 手动 / 下发前 / 定时备份，SHA256 变更标记；支持任意两份备份（可跨设备）并排差异对比与单份下载；备份保留天数 / 每设备份数由「系统设置 → 日志和备份」控制（默认 90 天 / 20 份） |
| 定时任务 | 类型：`backup`、`inspect`、`save`、`transfer_cleanup`、`history_cleanup`、`discover`、`ldap_sync`；统一 cron 表达式；调度检查仅创建运行记录并派发后台任务，不阻塞其他到期任务；并发字段 `max_concurrency` 1~32、默认 20（不适用于清理与 AD 同步）；`discover` 任务独立维护多条分类策略（支持启用 / 排序 / 兜底 / 匹配测试），至少一条启用策略；`ldap_sync` 与页面手动同步共用全局互斥锁，两者不会并发执行 |
| 业务工单 | 独立于自动化设备的网络设备 / DHCP 台账与命令模板；MAC 白名单 / IP-MAC 绑定 / 国际网权限三类工单，命令模板采用双花括号 DSL 与目标类型安全渲染（CLI 单行白名单校验、PowerShell 参数化传值），支持按模块审批开关、下发前确认、SSH/Telnet/PowerShell 后台下发（`deploying` 下发中状态 + 任务/目标表 + 幂等键 + 物理端点锁 + 全局并发槽位）、失败后仅重试失败目标、操作栏独立撤销与删除前必须撤销成功（已生效及下发部分成功工单需先执行撤销，撤销成功后列表显示「已撤销」且仅允许查看日志或删除）、僵尸任务回收与历史清理、台账 Excel 导入与工单导出、执行日志与具体失败原因展示 |
| 用户管理 | 本地用户：新增 / 编辑（无邮箱字段，弹窗“首次登录改密”开关逐用户控制是否强制改密，新增默认开启、编辑回显当前状态；可修改密码，填写密码后会按开关设置待改密并递增 `token_version`）/ 启用停用 / 删除，无独立“重置密码”按钮；同步用户：AD 域（LDAP）只读绑定查询与同步，支持同步范围与范围角色策略、目录树浏览（目录树展示 OU / 容器 / 组 / 用户明细，仅展示账号与状态，不展示邮箱；已选范围区域指定用户仅显示数量统计）、批量修改平台角色 / 启用状态 / 删除平台记录，AD 登录由 AD 校验密码 |
| 服务器管理 | 文件服务器：独立进程提供 FTP / TFTP 共享目录，FTP 强制账号密码（默认 `ftp/ftp`）且密码加密保存，TFTP 无认证但限制在根目录内；RADIUS 服务器：独立进程作为内置 RADIUS 服务端，支持外部 RADIUS 主备回退、NAS 客户端独立密钥、本地 / AD 认证源、授权策略、计费会话与审计日志（不含 TACACS+ 逐命令审计） |
| 外部通知 | 邮件 SMTP / Webhook / 企业微信 / 钉钉 / 飞书渠道，敏感字段加密且编辑留空保持原值；测试/发送异步执行并记录状态、响应与错误 |
| 报表中心 | 配置 / 合规 / 审计 / 巡检报表后台生成，列表查看摘要与明细分表、导出 Excel；生成任务派发到后台执行 |
| 系统设置与日志 | 运行期配置存数据库 `system_settings`，保存后无需重启（日志保留天数热同步到所有进程）；系统日志包含 Web 登录成功 / 失败审计，业务日志写入 `logs/network/deploy.log`，系统日志页“运行日志”标签仅只读转换展示 `logs/backend.log` 各服务当前活跃日志的关键信息（不写数据库、不复制日志文件）；日志文件统一最新条目置顶、跨进程锁与原子替换，固定每天 00:00 按天轮转并按保留日志天数（90~720 天）清理 |

### 2.3 设备驱动层

`app/drivers/registry.py` 维护厂商元数据（Netmiko 类型、默认端口、show 命令、保存命令），上层只依赖统一的 `BaseDriver`：`connect / disconnect / send_command / send_config / save_config / get_config`。内置厂商：华为 VRP、华三 Comware、思科 IOS / NX-OS、锐捷 RGOS、中兴 ZXROS、Juniper Junos（Mock 默认关闭）。

- 新增厂商通常在 `VENDORS` 加元数据；命令 / 配置模式特殊时在 `NetmikoDriver` 补充处理；Netmiko 不支持时实现新的 `BaseDriver` 并在 `create_driver` 分发。
- 所有命令统一走 `NetmikoDriver._send()`，按 `base_prompt` + 厂商提示符结尾构造正则判断结束，匹配不到按 `command_timeout` 超时并返回中文错误；修改主机名后使用宽松提示符收尾并刷新 `base_prompt`。
- 可能交互的命令遇到 `[y/n]`、`[yes/no]`、`Destination filename` 等提示时返回当前输出，不自动补发应答（NX-OS 的 `Destination filename` 自动回车使用默认文件名）；定时保存使用 Netmiko 官方 `save_config()`。
- `app/drivers/ssh_compat.py` 将 `diffie-hellman-group14-sha1`、`diffie-hellman-group-exchange-sha1`、`diffie-hellman-group1-sha1` 与 `ssh-rsa` 追加到 paramiko 偏好列表末尾，兼容旧固件设备；API 启动时预置，Netmiko、业务工单下发、SFTP/SCP 与自动发现均自动生效。

### 2.4 配置生成、批量下发与备份

- 配置生成模板为 Jinja2 文本，保存后 AST 自动识别变量；列表变量用英文逗号分隔；渲染结果可复制后粘贴到批量下发，批量下发只接收直接填写的配置内容 `raw_config`。
- 批量下发流程：`创建 → 连接 → 下发前备份（按任务开关，默认开启）→ 逐行原样下发并检查输出 → 记录日志`。不自动进入配置模式、提交、保存或回滚；需要保存时在配置内容中显式写入保存命令及确认。命令返回常见报错或超时时，若开启失败即停则停止该设备后续命令，否则继续但记录首个错误并标记失败；连接失败只影响当前设备。
- 备份来源为手动 / 下发前 / 定时；写入前读取设备现网配置保存，SHA256 判断是否变更；对比由后端返回结构化行数据，前端渲染左右行号、同步滚动、增删改颜色与字符级差异。
- 备份保留按全局天数（默认 90，0 不限）与每设备份数（默认 20，0 不限）清理。

### 2.5 信息采集

- 采集模板可为多个厂商分别配置采集命令与 TextFSM，均为必填；保存前后端校验 TextFSM 语法（Value 定义、Start 状态、至少一条规则），错误在对应输入框内联提示。
- 创建采集后按“模板 × 设备”生成运行记录，按设备厂商匹配对应命令与 TextFSM，不匹配设备跳过；采集结果写入数据库并保留原始输出日志。
- 中英映射表自动读取所有模板的 TextFSM 表头字段，保存后同步写入各厂商变体 `textfsm_header_cn`；结果展示与 Excel 导出优先使用中文名。结果仅支持 Excel 导出。

### 2.6 配置检查

配置检查菜单位于 `配置管理 → 配置检查`，页面分“检查记录”与“检查规则”。

- **统一型规则 `unified`**：同一规则可同时配置“配置块分支”和“整份配置步骤”；旧版整份配置 / 配置块规则启动时自动迁移为统一规则（旧配置块步骤包装为判断条件 `.*` 的默认分支）。新建 / 编辑规则弹窗的“规则名称”输入框缩短并与“查看规则说明”悬停浮层同行，“检查内容”两个复选框横向排列（整份配置检查在前、配置块检查在后），内容区也按整份配置检查在上、配置块检查在下的顺序展示；“查看规则说明”收纳详细规则说明，避免长段说明占用弹窗上下空间。弹窗内所有输入框（规则名称、步骤 / 分支组合表达式、起止条件、判断条件、检查项内容及匹配方式下拉框）在鼠标悬停时均通过原生 title 显示填写说明与示例。
- **配置块提取**：起始条件必填、结尾条件可选，均支持包含 / 正则（默认正则，按行匹配）。块内容包含起止行；遇到下一个起始行优先作为当前块边界；未匹配结尾时延伸至下一个起始块或配置末尾；块名优先取起始正则第一个捕获组，否则取起始行原文。
- **分支判断**：每个配置块可有多个分支，每个分支由**一条判断条件**（包含 / 正则 / 不包含 / 不正则 / 块内为空）和可为空的检查项组成。判断条件仅决定是否进入该分支，不作为检查项展示；“块内为空”忽略空行及 `#` / `!` 分隔符。分支检查项为空时条件命中即通过；块内命中任意一个分支即视为该块通过；未命中任何分支或命中分支检查项未通过则块未通过。分支判断条件输入框空值时的占位提示会说明“可不配置检查项、条件命中即通过；空接口可用「块内为空」或「不包含 / 不正则」判断”，鼠标悬停可查看完整提示；组合表达式输入框位于分支卡片头部（与删除分支按钮同行），占位提示直接说明表达式语法与留空默认「且」组合；分支不再提供“分支说明”字段（前后端及数据库列已移除）；整份配置步骤也不再提供“步骤说明”字段及输入框（前后端、接口、数据库列均同步移除）。配置块起止条件与分支判断收在同一张“配置块检查”大卡片内：起止条件位于顶部浅色内嵌区，分支列表带左侧引导线缩进，体现分支从属于当前配置块；结尾输入框占位提示为“建议华为结尾用正则 ^#$，思科用 ^!$”。
- **整份配置步骤**：只检查未被任何配置块覆盖的配置文本；步骤按顺序链式执行，前一步全部通过才检查下一步，某步不通过即停止；步骤头部组合表达式输入框与分支保持一致，撑满筛选操作按钮外的剩余宽度。未配置配置块时检查完整配置；未命中任何配置块时忽略配置块部分，由整份配置步骤决定结果（仅配置块的规则未命中任何块视为未通过）。
- **组合表达式**：整份配置每个步骤及配置块每个分支的检查项，均可用以 `1` 开始序号引用的 `and / or / not` 表达式（支持括号、中文“且 / 或 / 非”、`&& / ||` 等，优先级 `not > and > or`），如 `1 and (2 or 3)`；留空默认全部“且”。该表达式只组合同一组检查项，不组合分支或步骤结果。
- **检查项匹配方式**：包含（原文区分大小写）/ 正则（多行）。
- **保存校验**：至少配置整份配置步骤或配置块分支；配置块起始条件与分支判断需同时配置；每个判断条件必填且仅支持单行；正则合法；组合表达式必须覆盖全部检查项且序号在范围内。
- **配置来源**：实时抓取（SSH 读取运行配置）/ 最近备份；实时抓取失败且有备份时自动回退最近备份，无备份时回退实时抓取，两种都不可用标记异常；结果标注实际来源、回退原因与提示。
- **执行与结果**：选择规则、来源、并发数（1~32，默认 20）与目标设备后立即后台执行；记录通过 / 未通过 / 异常及步骤 / 分支 / 检查项命中明细；未通过时给出缺失内容预览。检查详情结果表展示设备名称与设备IP（设备IP为创建 / 编辑检查记录时保存的设备 host 快照，旧记录启动时从设备表自动回填）。记录长期保存，支持详情 / 编辑（保存后重新检查）/ 删除（仅非执行中），规则删除后历史记录保留（`rule_id` 置空）。**配置检查没有导出功能，规则、步骤与分支均不保留说明字段（仅保留业务检查数据）。** 规则列表“检查内容”列按配置拆分为彩色标签：整份配置（蓝色）、配置块（橙色），同时配置时两枚标签并列展示，风格与配置生成的变量标签一致。

### 2.7 文件传输与文件服务器

- 文件传输支持 FTP / SCP / SFTP / TFTP 上传下载；SFTP / SCP 使用独立 Paramiko SSH 客户端（不占用 Netmiko shell 连接），连接前启用旧算法兼容。切换协议自动填入默认端口（FTP 21 / SCP、SFTP 22 / TFTP 69）。传输列表列顺序为：名称、协议、方向、远程路径、文件数、总大小、状态、进度、创建时间、创建人、操作，状态位于进度之前以优先展示传输结果。传输作业全部接口（列表、详情、创建、编辑、删除、下载）在后端统一校验管理员权限，不依赖父路由挂载；所有管理员共享全部作业与下载权限，`created_by` 仅用于审计记录。
- 下载方向的目标文件传输成功后，文件传输页收到 SSE 事件自动调用下载接口把文件回传浏览器（多文件时浏览器可能提示允许多文件下载，需保持文件传输页处于打开状态）；下载接口校验目标本地文件必须位于传输根目录内，并记录 `transfer.download` 系统日志。
- 远端路径原样透传，仅锐捷 RGOS 的 `flash:/` 路径自动转换为设备真实文件系统路径（依次尝试 `/data/flash/...`、`/data/...`、`flash/...`、相对路径和原始路径）；其他厂商不改写。
- SFTP / SCP 通道设置空闲超时（默认 10 秒，可在系统设置调整）；登录账号密码可留空沿用设备凭据，填写时加密保存且不回显。
- 完成后校验实际文件大小（SFTP / FTP SIZE / SCP / TFTP 各自校验），不一致标记 `incomplete`（前端“文件不完整”）并记录实际与预期字节数。
- 文件服务器为独立进程 `python -m app.servers.file_server`（pyftpdlib FTP + 自研 UDP TFTP，兼容 RFC 1350 与 `blksize` / `timeout` / `tsize` 协商）。FTP 禁止匿名，权限固定为浏览 / 下载 / 上传 / 覆盖（`elrw`），不开放删除和重命名；TFTP 无认证但仅限共享根目录并拒绝目录穿越，单块超时上限 60 秒、会话最长 600 秒，启动清理 `.part` 临时文件，同一路径上传串行。进程每秒轮询数据库配置并自动启停服务，运行心跳每 10 秒一次，超过 45 秒视为离线。

### 2.8 RADIUS、工单与通知报表

- **RADIUS**：实现分层拆分在 `backend/app/radius/`（`protocol.py` 协议报文与认证向量、`config.py` 配置读写与缓存失效、`builtin.py` 内置认证授权、`accounting.py` 计费会话、`probe.py` 节点探测、`proxy.py` 外部代理与熔断、`gateway.py` 主备网关、`dedup.py` UDP 重传去重、`runtime.py` 运行状态与指标、`sessions.py` / `audit.py` / `auth_test.py`），原 `app.services.radius_service` 与 `app.servers.radius_server` 保留兼容入口（原独立兼容模块 `app/services/radius_protocol.py` 已删除，协议实现统一位于 `app/radius/protocol.py`）。独立进程监听 UDP 认证（默认 1812）/ 计费（默认 1813），配置保存在 `radius_builtin_configs`（旧表 `radius_server_configs` 启动迁移）；支持 PAP、CHAP-Challenge 注入、Message-Authenticator 与计费 Request Authenticator 校验，报文解析严格校验长度与属性边界；NAS 客户端按单 IP / CIDR 配置独立密钥与厂商，更具体前缀优先，未匹配回退全局密钥；内置认证源在前端收敛为「认证模式」四选一：仅本地用户、仅 AD 域、本地优先（AD 兜底）、AD 优先（本地兜底），前端按模式展开为后端既有 `allow_local` / `allow_ldap` / `auth_order` 三个字段（API 与数据库表结构保持不变），本地源复用平台 `users` 表本地账号，AD 源复用 `ldap.*` 配置对任意 AD 账号做 bind 校验（无需先同步为平台用户）；授权策略按优先级匹配全部 / 用户名 / AD 组 / 平台角色，放行下发权限等级、VLAN（RFC 3580）、Filter-Id、超时与厂商属性，未命中默认拒绝。
- **探测与代理**：外部服务器探测优先发送 Status-Server，剩余预算内回退合成 Access-Request（含 Message-Authenticator 与随机 User-Password），记录 `probe_method`、延迟、最近心跳与最近错误；代理转发支持单次超时与多节点共享的总超时预算、可选固定源 IP、失败指数退避熔断（5~60 秒，探测成功自动复位）、按入站 / 外部密钥重新加密签名、CHAP-Challenge 注入与响应重签。相同来源与原始报文的 UDP 重传在 TTL 内直接回放缓存响应（并发相同请求合并），运行指标记录 `dedup_hits` / `dropped_rate_limit` / `dropped_overload` / `auth_challenges` / `auth_errors` / `acct_accepts` / `acct_errors`；`GET /api/radius/runtime-status` 返回监听地址、配置摘要、最近热重载时间与错误。
- **主备与热重载**：交换机统一指向平台端口，平台按当前主用侧转发；主用内置异常 / 停用 / 缺少认证源或密钥时回退外部；主用外部按优先级尝试在线服务器，全部不可用、熔断或总预算耗尽回退内置；认证失败与策略拒绝不触发回退，主用恢复自动切回。独立进程每秒轮询监听配置并热重载，新监听绑定失败时回滚原监听并写入 `last_reload_error`。并发信号量上限 64、单 IP 限流 200 次/秒、外部探测线程池上限 8。转发时审计记录 `backend`、`primary_source`、`fallback_from`、`fallback_reason` 等。
- **RADIUS 管理页 UI**：与文件服务器等页面统一采用单卡一体化浅色工作台布局（`.wb-panel` 顶部 `.wb-toolbar` + 标准 `el-tabs` 横向标签页），卡片统一为 `el-card`，内置 RADIUS 页的运行状态卡片使用每行 4 格的紧凑 `el-descriptions` 指标网格（主值直接展示，通过 / 拒绝 / 挑战 / 异常等明细收纳在悬停提示中），配置表单使用标准横向 `el-form`，列表使用带列边框且支持拖拽表头调整列宽的 `el-table`；共 8 个标签页：内置 RADIUS、外部 RADIUS、主备与回退、NAS 客户端、授权策略、认证测试（模拟 / 真实 UDP）、计费会话、审计日志。顶部工具栏按当前标签页切换说明、筛选条件与操作按钮，默认进入「内置 RADIUS」并展示独立进程运行状态与监听 / 认证配置，保留全部筛选、分页、JSON 展开、弹窗表单校验与原有 API 逻辑。「外部 RADIUS」页只维护外部服务器列表（搜索 / 重置 / 刷新状态 / 新增，行内探测 / 编辑 / 删除）；「主备与回退」页集中主备相关能力：上方「健康状态」卡片（主用来源、内置 / 外部可用性与外部在线 / 总数、探测间隔与超时、熔断与「主备双向回退、任一侧不可用自动切换」说明、服务器优先级预览），下方「主备与自动回退」配置卡片（主用来源、探测间隔、探测超时、单次转发超时、转发总超时、转发源 IP），保存按钮位于页面工具栏「刷新状态」之后的「保存主备配置」。标签页切换时 `activeTab` 的 watch 进入 `failover` 页加载主备配置，`external` 页仅加载服务器列表；外部服务器新增 / 编辑 / 删除 / 探测后额外静默刷新主备状态（只更新状态快照，不回填正在编辑的表单）。主备配置沿用 `GET/PUT /api/server-manage/radius/failover-config`（`getRadiusFailoverConfig` / `updateRadiusFailoverConfig`）与原有数据结构，仅调整前端位置。
- **自动化测试**：`backend/tests/test_radius_server.py` 使用 `unittest` 覆盖协议向量、Message-Authenticator / Response Authenticator、报文边界、用户密码与 CHAP、内置认证 / 授权 / 计费、外部代理与预算、Status-Server / 合成探测回退、熔断与 CHAP-Challenge 注入、重传去重与并发合并、真实 UDP 认证 / 计费 / 去重集成。
- **业务工单**：独立台账 `network_devices` / `dhcp_servers` 与模板 `command_templates`；三类工单共用审批 / 下发 / 撤销流程。开启审批时提交进入待审批；关闭审批直接待下发；开启下发前确认时管理员需预览确认后下发，关闭时审批通过自动提交下发任务。网络设备可维护可选“WiFi 名称”（支持多个，添加设备表单多选/输入或 Excel 逗号分隔导入，保存后汇总去重为工单申请 WiFi 名称下拉选项）；MAC 白名单 / 国际网按“楼栋位置 + 业务类型”匹配网络设备且 WiFi 名称须在设备台账中已登记（编辑被驳回工单保留原值），IP-MAC 绑定按“园区 + 业务类型”匹配 DHCP 服务器并解析 Scope ID；模板按 `business_type + device_type + model` 匹配，MAC 按 `mac_format` 转换。网络设备按 `protocol` 选择 SSH / Telnet 并通过 Netmiko 执行（按品牌型号解析厂商），配置特权密码时先进入 enable。工单申请新增 / 编辑弹窗统一头部说明与审批状态提示，不再展示内部匹配规则说明；MAC 输入框占位提示完整列出 7 种支持格式（`AA:BB:CC:DD:EE:FF`、`AA-BB-CC-DD-EE-FF`、`AA.BB.CC.DD.EE.FF`、`AABB-CCDD-EEFF`、`AABB:CCDD:EEFF`、`AABB.CCDD.EEFF`、`AABBCCDDEEFF`），占位字号缩小且鼠标悬停可查看完整格式提示。业务工单列表、状态筛选、导出表格、校验错误提示及系统日志（含业务日志状态/级别列、审计动作与详情）中的状态统一以中文展示（待审批 / 待下发 / 下发中 / 已生效 / 已撤销 / 撤销中 / 撤销失败 / 下发失败 / 已驳回、成功 / 部分成功 / 失败等），底层数据库与判断仍使用英文状态码，历史日志中的英文状态由前端展示层兼容转换。
  - **后台下发任务（方案 C）**：新增 `network_deploy_tasks`（任务，含 `action=deploy/undo`、`idempotency_key` 唯一约束、`attempt`、`parent_task_id`、`request_snapshot`、心跳与时间字段）与 `network_deploy_targets`（目标快照与逐模板命令明细）；三类工单表新增 `deploy_message`、`undo_status`（空 / `undoing` / `undone` / `undo_failed`）、`undo_task_id`、`undone_at` 字段与 `deploying` 状态（旧库启动自动补列）。HTTP 请求只做校验、条件 `UPDATE` 原子占用工单状态（下发 `approved/failed -> deploying`，撤销原子置 `undo_status=undoing`）、生成任务与目标快照并派发到 Celery / 本地线程，不再同步等待设备返回；前端下发弹窗提交后仅轮询该任务状态与目标结果，工单列表页通过 SSE 实时刷新下发状态（也可点击“刷新”手动刷新）。
  - **并发与失败重试**：任务执行期间每 60 秒刷新心跳，每个目标在进程内 `global_concurrency_slot`（全局 64 槽位）内执行，并统一持有物理端点锁 `endpoint_lock(host, port)`（网络设备按管理 IP + 实际端口，DHCP 按服务器 IP），与自动化设备同端点互斥；不同资产配置同一 IP:端口时同样串行。任务完成后按目标结果汇总 `success / partial / failed`，回写工单 `deployed / failed`、`deploy_message`（具体失败目标与原因）与 `deploy_log`。失败工单重试只克隆最近一次任务中的失败目标（已成功目标不重复执行），每次尝试使用独立幂等键 `{action}:{module}:{request_id}:attempt:{n}`。
  - **独立撤销、删除门禁、回收与清理**：撤销不再绑定删除，操作栏为管理员提供独立「撤销」按钮（预览撤销命令后提交后台 `undo` 任务）；只有实际成功下发过设备配置的工单（`deployed`，或 `failed` 但历史下发任务存在成功目标）需要先撤销，首次撤销只针对历史下发成功的目标，部分成功工单不会误撤销未成功设备；撤销失败 / 部分失败时保留工单并标记 `undo_failed`，可点击「重试撤销」仅重试上次撤销失败目标。撤销成功标记 `undo_status=undone` 与 `undone_at`，列表显示「已撤销」标签，此时禁止重新下发（如需重新开通请新建申请）且已撤销工单不参与 MAC/IP 冲突占用，仅允许查看日志或删除。删除接口不再创建撤销任务，后端强制校验：未完成撤销、`deploying` 或 `undoing` 的工单禁止删除；批量删除只要包含未完成撤销的工单则整批拒绝并提示“请先逐条完成撤销”，未生效或已撤销工单可正常删除。僵尸任务回收（`recover_stale_network_deploy_tasks`）会把超时的任务 / 目标标记失败并把 `deploying` 工单置为 `failed`、`undoing` 工单置为 `undo_failed`；历史任务清理（`history_cleanup`）按保留天数删除终态任务 / 目标并清理 `task/network_deploy/...` 日志文件。台账与工单均支持 Excel 导入导出，工单导出状态列为中文展示；审计写入系统日志与业务日志，业务工单状态均以中文记录与展示。
  - **命令模板 DSL 与安全渲染**：模板只识别双花括号占位符 `{{变量名}}`（变量两侧可有空白），旧版单花括号 `{变量}` 在保存时拒绝，启动迁移 `_migrate_command_template_dsl` 会自动将历史模板中的已知变量转为双花括号且保留 PowerShell 脚本块花括号；保存 / 更新模板 API 校验语法、变量范围（MAC 白名单 `MAC/IP/申请人/事由/WIFI`、国际网权限 `MAC/申请人/事由/WIFI`、IP-MAC 绑定 `SERVER/SCOPE_ID/IP/MAC/申请人/事由`）与非法控制字符，前端编辑弹窗同步按相同 DSL 规则预校验。网络设备 CLI 模板对自由文本变量做单行安全字符白名单校验（拒绝换行、控制符以及分号、管道符、单双引号、反引号、$、花括号、尖括号等 CLI 元字符），结构化变量校验 MAC / IP 格式，且禁止自由文本占位符位于命令行首，渲染按单次词法替换避免二次占位符替换；DHCP PowerShell 模板禁止占位符出现在单引号字符串内，执行时占位符编译为 `${__netauto_XXX}` 变量引用，变量值统一编码为 Base64 JSON 通过 `Invoke-Command -ArgumentList`（或无凭据模式的 Base64 数据头）传入，用户输入不拼接进 `-Command` 脚本文本，预览与日志只展示脱敏后的渲染文本。工单申请 / 编辑入口同步按目标引擎校验使用人、事由和 WiFi 名称（单行、最长 512 字符；PowerShell 目标允许引号 / 分号等特殊字符并由参数化隔离）；历史数据或用户资料等未经过入口校验的值在预览与执行渲染阶段再次兜底校验。
- **AD 域**：所有 LDAP 连接 `read_only=True`，仅绑定认证、分页查询、目录浏览与组查询。同步按 LDAP 分页；同步范围支持多选 OU / 容器、组、指定用户，按“指定用户 > 组 > OU/容器（更具体 DN 优先）”确定范围角色；目录浏览树按层级返回全部 OU / 容器 / 组 / 用户明细（不读取密码等敏感属性），已选范围区域仅展示指定用户数量统计；缩小同步范围会删除平台中不再在范围内的同步账号记录（不修改 AD）；同名本地账号跳过并计入冲突。AD 同步由定时任务 `ldap_sync` 调度或“立即同步”手工触发：手动同步写入 `ldap_sync_runs` 记录并派发后台任务（Celery 优先，不可用时回退本地线程），页面通过 SSE 实时刷新列表并轮询运行状态展示结果；同步入口统一持有全局命名互斥锁（Redis 或进程内锁），手动与定时任务不会并发写 `users`；运行期间刷新心跳，超时记录由僵尸任务回收标记失败，终态记录纳入历史任务清理。AD 用户登录用 AD 绑定校验，平台资料只读、不允许改密、不触发强制改密弹窗。
- **外部通知与报表**：通知渠道敏感字段用 `CREDENTIAL_KEY` 加密保存，编辑留空保持原值，发送由后台任务执行并记录状态 / 响应 / 错误；通知渠道操作含发送消息 / 编辑 / 删除，启用停用在编辑弹窗中设置。报表创建后立即派发后台生成任务，生成完成可查看汇总与明细分表并导出 Excel。

### 2.9 实时推送（SSE）

- **目标**：页面数据变化后自动刷新，替代全站手工刷新；推送只发“某类数据已失效”的轻量主题事件，前端按主题防抖后重新调用原有查询接口，页面接口仍是唯一数据源，避免推送内容与查询结果不一致。
- **后端事件总线**（`backend/app/core/realtime.py`）：每个进程内维护 SSE 订阅者队列，并通过 Redis Pub/Sub 通道 `netauto:realtime:events` 跨进程广播（覆盖多 API Worker、Celery Worker、独立文件服务器 / RADIUS 进程）；事件带 `origin` 实例标识去重，避免本进程收到自己的 Redis 回环事件。发布只做内存入队与后台非阻塞发送，队列满时丢弃最旧事件；无 Redis 或 Redis 暂不可用时自动退避重连，本进程事件仍可推送。`REALTIME_REDIS_ENABLED=false` 可完全关闭 Redis 广播，仅保留单进程推送。
- **数据库提交钩子**：`backend/app/core/db.py` 在全局 Session 类安装 `before_flush` / `do_orm_execute` / `after_commit` / `after_rollback` 钩子，事务成功提交后按变更表（含 `Query.update()` / `delete()` 批量语句）映射为页面主题并发布，回滚不发布；系统日志写文件路径在 `system_log.py` 显式发布 `system_logs` 主题。表到主题映射集中在 `TABLE_TOPICS`（如 `batch_deploy_tasks → batch_deploy/dashboard/system_info`、`devices → devices/dashboard/system_info`、`radius_sessions → radius`），刷新令牌表 `refresh_tokens` 忽略不触发页面刷新。
- **SSE 接口**（`backend/app/api/realtime.py`）：`GET /api/realtime/events`，复用 Bearer Access Token 鉴权；响应带 `X-Accel-Buffering: no`、`Cache-Control: no-cache, no-transform`。连接建立与每 30 秒用短事务复查账号启用状态和 `token_version`，Access Token 到期或账号被禁用 / 改密后主动结束流；单用户最多 10 条并发连接，超限返回 429；可选 `topics` 查询参数过滤主题（最多 32 个）。每 10 秒发送 `server_time` 心跳（携带 ISO 时间与毫秒时间戳），每 15 秒发送 `system_info` 刷新信号兜底在线状态 / 任务数。
- **前端客户端**（`frontend/src/utils/realtime.ts`）：使用 `fetch` 流式读取 + 手动解析 SSE 帧，并携带 `Authorization: Bearer`（不使用会把令牌写入 URL 的 `EventSource`）；401 时先调用现有单飞刷新逻辑换新 Access Token 再重连；断线按 1s / 2s / 4s / 8s / 15s 指数退避重连，重连成功、标签页从隐藏恢复可见或网络恢复时触发一次全量重同步；`MainLayout.vue` 登录期间保持全局单连接，退出 / 卸载时关闭。`useRealtime(topics, handler, { debounceMs })` 在页面 `setup` 中订阅主题，收到事件后静默刷新（不显示整页加载遮罩）；`useServerClock()` 基于心跳与 `system-info` 返回的 `server_time` 校准偏移并本地每秒走秒，系统信息页的服务器时间与已运行时长因此实时递增且不额外请求接口。
- **页面接入**：仪表盘、系统设置（系统信息卡）、设备管理 / 备份、模板、批量下发、文件传输、信息采集、配置检查、报表、定时任务、通知、系统日志、用户管理、AD 同步用户、文件服务器、RADIUS、业务工单各页均已按主题接入；表单页收到事件只刷新只读状态 / 列表，不覆盖正在编辑的表单（AD 域配置脏检查后跳过、RADIUS / 文件服务器配置页不自动重置输入）；RADIUS 内置 RADIUS 页收到事件仅刷新运行状态字段，外部 RADIUS 页刷新服务器列表，主备与回退页刷新主备配置与健康状态（外部服务器新增 / 编辑 / 删除 / 探测后同样静默刷新主备状态），其余标签页按需刷新对应列表。
- **反向代理**：`frontend/nginx.conf` 为 `location = /api/realtime/events` 单独关闭 `proxy_buffering` / `proxy_cache` / gzip 并把 `proxy_read_timeout` 延长到 3600 秒；Vite 开发代理默认支持流式转发。

### 2.10 设备自动发现与分类策略

- **策略模型**：每个 `discover` 定时任务独立维护 `scheduled_task_discover_policies`（模型 `ScheduledTaskDiscoverPolicy`，随任务 `ON DELETE CASCADE`），任务不再保存固定 `discover_region` / `discover_device_type`。策略字段包含启用开关、排序、名称、条件关系、IP / 名称 / 厂商 / 型号条件、命中后写入的设备区域与设备类型；单任务最多 100 条，正则最长 128 字符，名称最长 128 字符。
- **顺序与兜底**：按 `sort_order` 从上到下匹配，首个命中的**启用**策略生效；停用策略不参与匹配。必须至少一条启用策略；“匹配全部（兜底）”不配置条件，且只能作为最后一条启用策略（其后允许存在停用策略）。未勾选兜底时至少配置一个条件；IP 与设备名称不是必须同时填写，可单独或同时配置。
- **条件关系**：策略级 `match_mode` 支持 `any`（默认，满足任一已配置条件）与 `all`（全部已配置条件同时满足），因此“仅 IP”“仅名称”“IP 或名称”“IP 且名称”均可表达。
- **条件规则**：
  - IP：`eq` 等于 / `ne` 不等于仅接受单个合法 IPv4；`in_network` 在网段或范围内 / `not_in_network` 不在网段或范围内支持 CIDR（如 `192.168.1.0/24` 自动规范化为网络地址）与 IPv4 范围（如 `192.168.1.1-250`、`10.0.0.1-10.0.0.20`）；匹配时比较 IPv4 整数边界，不展开大范围。
  - 设备名称与型号：`contains` 包含 / `eq` 等于 / `not_contains` 不包含 / `regex` 正则；比较前去除首尾空格并忽略大小写（正则使用 `re.IGNORECASE`）。设备名称使用扫描结果去掉 `.test` 后缀、追加 `-重名` 后缀之前的原始发现名称（缺失时回退目标 IP）。
  - 厂商：`eq` 等于 / `ne` 不等于，取值必须为驱动注册表中的有效厂商代码（Mock 未启用时拒绝）；厂商匹配忽略大小写。
  - 正则安全：编译前校验长度、控制字符与语法，禁止反向引用、环视 / 条件组、嵌套量词与重复分支，降低 ReDoS 风险；匹配前预编译并缓存常用表达式。
- **校验与保存**：前后端共用规则校验（后端服务层 `normalize_discover_policies` 为唯一权威校验，API 返回中文错误），保存时整体替换策略并重排 `sort_order`；策略的区域 / 类型必须属于当前 `DEVICE_REGIONS` / `DEVICE_TYPES`，执行时仍会再次校验（配置已被系统设置移除则任务失败并提示编辑任务）。
- **执行与未匹配**：扫描成功后校验厂商，再按策略顺序匹配；命中后设备以该策略的区域 / 类型写入设备管理（描述追加命中策略名称）。无启用策略命中时设备**不写入设备管理**，计入 `failed` 与运行结果新增字段 `unmatched`，消息中显示“其中未匹配策略 N 台”并在失败明细写入目标 IP、设备名称与原因；跳过已存在 IP 的统计保持不变。
- **策略匹配测试**：`POST /api/system/scheduled-tasks/discover-policies/preview`（管理员）接收未保存的策略列表与可选的目标 IP / 设备名称 / 厂商 / 型号，复用同一套校验与匹配函数返回是否命中、命中策略序号 / 名称及写入区域 / 类型；只做模拟匹配，不扫描设备、不写库。前端策略弹窗支持新增 / 编辑 / 启停 / 上移下移 / 删除，表单内提供“策略匹配测试”。
- **历史数据迁移**：启动初始化时 `_migrate_discover_policies` 将旧库仍带 `discover_region` / `discover_device_type` 的自动发现任务迁移为一条启用、`match_all=True` 的“历史默认策略”（区域 / 类型沿用旧值），已存在策略的任务不覆盖，随后删除旧列；`_ensure_columns` 不再补建旧列。SQLite 与 PostgreSQL 均兼容。

### 2.11 性能、稳定性与前端交付优化（P3）

- **SSE 有界队列**：`realtime.py` 进程内订阅队列设置容量上限 256（`_LOCAL_QUEUE_MAXSIZE`），慢消费者事件按最旧丢弃，防止异常标签页长期积压耗尽 API 内存。
- **工单列表消除 N+1**：`workflow.requests_needing_undo` 批量查询一次计算需撤销工单集合，工单列表与待审批统一走 `batch_request_dict`；`pending-approval` 改为后端分页并支持关键词搜索，返回 `{items,total,page,page_size}`。
- **批量下发日志按需加载**：批量下发详情 `GET /api/config/batch-deploy/{id}` 默认不再内联目标执行日志（`with_logs=true` 可显式兼容旧调用），前端展开目标行时调用 `GET .../targets/{target_id}/log` 只读取目标日志；业务工单下发任务序列化默认同样不内联目标日志。
- **传输清理 SQL 化与分批**：`cleanup_expired_transfer_files` 在 SQL 层按终态与完成时间过滤、`selectinload(TransferJob.targets)` 预加载并按 ID 每批 500 条处理，避免全表加载与逐作业提交。
- **报表聚合与审计统计修正**：配置报表改用 SQL 分组聚合与窗口函数取每台设备最新备份 / 每个模板最新版本，规则明细预加载避免 N+1；审计报表平台日志逐行流式读取并保留最近 1000 条明细，RADIUS 记录数 / 平台登录失败数使用 SQL `COUNT`，不再被明细 `limit(1000)` 截断。
- **系统日志尾部读取**：系统日志接口只读取活跃日志文件尾部窗口（默认最多 4MB / 20000 行）并按文件 mtime/size 缓存，响应增加 `truncated` 标识窗口是否被截断；报表统计仍通过流式遍历完整日志文件，不受窗口限制。
- **前端交付与交互**：业务与认证请求复用统一 axios 基础配置（`utils/http.ts`），`downloadBlob` 延迟释放 ObjectURL；待审批改后端分页、设备备份与比对改逐页全量拉取、批量下发展开按需加载日志；配置检查 / 采集 / 定时任务 / RADIUS 探测增加请求序号或定时器卸载清理防止竞态；路由默认布局同步增加 60 秒缓存与保存后失效；`main.ts` 不再全量注册图标库（各页面已按需具名导入）；`frontend/nginx.conf` 增加安全响应头、`index.html` 不缓存与带 hash 静态资源长期缓存。
- **未纳入本轮**：模型 JSON 字段约束与历史数据规范化需配合 Alembic 迁移，延后到数据库迁移专项处理。

### 2.12 代码质量与交互一致性维护

- **后端公共工具收敛**：时间归一化统一复用 `app/core/timeutil.py` 的 `as_utc()`，模型时间列统一使用 `app/models/base.py` 的 `UTCDateTime` / `utcnow()`（所有 ORM 时间读写均为带时区 UTC，详见 2.13）；日志文件缓存签名统一复用 `app/core/log_setup.py` 的 `file_signature()`；全局并发槽位包装统一复用 `app/services/concurrency.py` 的 `run_in_global_slot()`（批量下发与业务工单下发任务不再各自维护一份实现）；列表接口分页偏移统一复用 `app/core/pagination.py` 的 `paginate()`，设备、用户、备份、批量下发、采集、配置检查、工单、通知、报表、RADIUS、定时任务、传输、模板等查询不再各自书写 `offset/limit` 公式；前端日志路径与运行期状态目录统一由 `app/core/runtime_status.py` 提供 `frontend_log_path()` / `log_state_dir()`，`log_setup.py` 与 `watchdog.py` 复用同一实现并保留原有对外函数名兼容调用方；删除未被引用的死模块 `app/services/radius_protocol.py`，RADIUS 协议实现仍位于 `app/radius/protocol.py`。
- **前端公共逻辑抽取**：新增 `frontend/src/utils/format.ts` 统一 `formatTime` / `formatJson` / `formatBytes`（各页面与组件不再各自复制格式化函数，其中 `formatTime` 统一解析带时区 ISO 时间并对历史无时区字符串按 UTC 兜底补全）；新增公共分页组件 `frontend/src/components/PaginationBar.vue` 统一封装分页模板（默认布局为 `total, sizes, prev, pager, next, jumper`；`footer` 变体在传入 `info` 属性或 `#info` 插槽时自动去掉 `total`，避免左侧统计与分页器总数重复，未提供统计时保留 `total`）、全站统一分页选项（`50/100/200/500`，默认 `50`）与三种容器样式（`footer` 底栏统计、`plain` 标签页右对齐、`dialog` 弹窗/抽屉内分页）；新增公共搜索组件 `frontend/src/components/SearchInput.vue` 统一全站搜索框外观与交互（Search 前缀图标、`clearable` 清空、回车触发查询、点击清空即查），各列表页与弹窗搜索框均已接入，筛选宽度通过全局样式统一：搜索框由 `SearchInput` 按占位文案自适应计算（中文字符 14px / ASCII 字符 7.5px + 54px 图标内边距，限制 150~300px，经 `--na-search-width` 传给 `.wb-filter-search`，弹窗 `.dialog-toolbar` 同样生效），筛选栏下拉统一使用 `frontend/src/components/FilterSelect.vue`（选项通过 `options` 声明，支持字符串 / 数字数组或 `{ label, value, disabled }`），与 `SearchInput` 共用 `frontend/src/utils/uiWidth.ts` 的文本宽度估算（中文字符 14px / ASCII 字符 7.5px），按占位文案、全部选项文案与当前选中值计算宽度并预留左右内边距 / 下拉箭头 / 清空图标空间，限制 110~260px，经 `--na-select-width` 传给 `.wb-filters .el-select`（弹窗设备选择区的 `.picker-toolbar` 同样生效），选中项切换时宽度稳定、已选文案与选项不被截断，并保留 `filterable` 输入筛选；中屏按 ≤1440 / ≤1280 / ≤1024px 逐级收紧搜索框上限（240 / 200 / 190px）与按钮内边距，搜索框允许弹性收缩、筛选下拉保持自适应宽度不压缩，尽量维持工具栏单行，≤768px 仍由换行堆叠规则接管，重置按钮统一使用 `RefreshLeft` 图标，分页选项与默认值集中由 `frontend/src/utils/pageSize.ts` 的 `PAGE_SIZE_OPTIONS` / `DEFAULT_PAGE_SIZE` 维护，不再区分列表 / 弹窗 / 抽屉 / 日志预设；全前端 30 处分页（主列表、标签页列表、弹窗与右侧抽屉）已全部迁移，页面不再手写 `el-pagination` 模板与零散本地分页样式；服务端分页逻辑复用 `useListPagination.ts`（`usePaginationSize` 供多页签共享页大小场景复用），前端切片分页新增 `useLocalPagination.ts` 统一处理切片、页大小持久化与页码越界回退，设备备份/配置比对、配置检查结果、采集模板/映射/详情运行记录、批量下发与传输目标列表等复用；`types.ts` 不再承载展示格式化函数。
- **全站分页统一与底部固定**：全部列表、标签页、弹窗、抽屉与日志统一每页条数选项 `50/100/200/500`（默认 50），移除原有列表 / 弹窗 / 抽屉 / 日志预设区分；浏览器本地保存的旧预设每页条数（如 10/20/30）以及全局默认布局中的旧值在读取 / 同步阶段自动忽略并回退默认 50（`frontend/src/utils/pageSize.ts`、`frontend/src/utils/uiLayoutDefaults.ts`）。所有分页栏固定在各自容器最底部一行：主列表与标签页沿用 `.wb-footer` / `.pagination` 固定在面板底栏，抽屉通过 `.pagination-drawer` + `.pagination-layout`、弹窗通过 `.pagination-dialog` 配合 `.pagination-table-wrap` 让表格占满剩余高度并内部滚动，分页栏 `flex-shrink: 0` 始终停留在底部；后端业务工单列表 / 待审批接口与业务日志读取上限同步放宽到 500 条/页，保证前端选择 500 条时不被静默截断。
- **404 与路由行为**：已登录访问不存在路径（含旧路径）时直接展示 `NotFound.vue` 页面并可通过按钮返回当前角色首页，不再弹出错误提示后强制跳回首页；未登录访问仍先重定向到登录页并保留原地址；已有路由的角色越权访问仍提示“当前账号无权访问该页面”并返回当前角色默认首页。
- **布局与缓存一致性**：全局 `PersistentTable` 对所有 `el-table`（含弹窗 / 展开子表）统一强制开启 `border`，因为 Element Plus 仅在 `border=true` 时提供表头列宽拖拽；全站表格统一样式为带边框、无斑马纹（各模板中的 `stripe` 已全部移除），各表高度与列定义保持不变，拖拽后的列宽按「路由 + 列结构」自动保存到浏览器 `localStorage`，刷新页面或重新进入后恢复；路由 404 页面不提前触发角色错误提示；会话过期、主动退出与本地清理登录态时同步清空布局默认值缓存（`invalidateLayoutDefaultsCache`）；多张 `PersistentTable` 同页出现或路由切换时按路由分配实例序号隔离 localStorage 列宽缓存键（首个实例保留原键兼容既有本地数据）；`DeployDialog` 轮询成功后清空上一次错误提示，命令列表与 `ConfigDiff` / `DeployLogDialog` / 各列表 `v-for` 使用稳定唯一 key。
- **表单与无障碍**：MAC 白名单、IP-MAC 绑定、国际网权限三个工单申请表单改为 Element Plus `el-form` 字段级校验（`:rules` + `validate()`，补齐 `prop` 并在打开 / 编辑时清空校验状态）；统一密码输入框的“按住查看”改为真实 `<button type="button">`，支持鼠标按住 / 松开、键盘 Space / Enter 按住与 `aria-label` / `aria-pressed`；主布局移动端侧栏展开 / 关闭增加焦点管理、遮罩点击关闭、Esc 关闭并归还焦点与 `aria-*` 属性，移动端断点由 768px 调整为 1024px。
- **页面布局与交互统一（P0/P1/P2）**：页签类页面（系统日志、RADIUS 服务器、外部通知、同步用户、配置检查、信息采集、设备清单等）移除页签上方全局工具栏，改为各页签内独立 `.wb-toolbar`（左侧筛选与查询/重置、右侧刷新与主要操作），标签页高度继承统一面板弹性布局；系统设置、定时任务、系统日志迁移为 `workbench-page > wb-panel` 单卡一体化布局，系统设置以 `wb-body` 承载系统信息与设置页签整体纵向滚动，定时任务为工具栏 + 表格 + 底栏，系统日志三个页签各自工具栏、表格与底栏；`Devices.vue` 工具栏保留“刷新 / 导入 / 导出下拉（合并导出 / 分区域导出）/ 配置比对 / 批量操作下拉（批量编辑 / 批量删除）/ 新增设备”全部按钮常显（批量操作未勾选设备时置灰禁用，不隐藏也不折叠进导出下拉）；同步用户页工具栏同样将“批量编辑 / 批量删除”合并为“批量操作”下拉（下拉项批量删除使用危险色），厂商 / 区域 / 设备类型下拉支持输入筛选；弹窗顶部操作统一 `.dialog-toolbar`，弹窗与右侧抽屉增加 `max-width` 并在 ≤768px 全宽展示，表单列自动降为单列，筛选区与操作区自动换行；全局消息确认框（`.el-message-box`）最大宽度采用 `min(var(--el-messagebox-width, 420px), calc(100vw - 32px))`，既保留 Element Plus 默认 420px 上限又兼容窄屏（不可直接覆盖为 `calc(100vw - 32px)`，否则会叠加组件自身 `width: 100%` 将确认框拉成整行宽）；各页底栏统一 `PaginationBar` footer 模式并传入左侧统计文案，分页器不再重复显示总数；搜索框按占位文案自适应宽度（150~300px），筛选下拉由 `FilterSelect` 按占位 / 选项文案自适应宽度（110~260px）且不随选中项跳动；工具栏在 1440 / 1280 / 1024px 逐级收紧搜索框上限、间距与按钮内边距，搜索框允许弹性收缩、筛选下拉保持自适应宽度，减少中屏换行；系统日志三条过长的动态搜索占位文案精简为更短字段提示。
- **样式与安全响应头**：`.row-actions` 及修饰类（`--center` / `--dense` / `--compact`）收敛到全局 `styles.css`，各页面删除重复本地样式；页面行操作统一通过 flex gap 紧凑排列；`frontend/nginx.conf` 补充 `Content-Security-Policy`（同源脚本 / 接口，允许 Element Plus 与 Vue 运行时所需内联样式）与 `Strict-Transport-Security` 响应头。

---

### 2.13 时间与时区约定

- **数据库存储（`backend/app/models/base.py`）**：所有 ORM 模型时间列统一使用 `UTCDateTime()`（基于 `DateTime(timezone=True)` 的 `TypeDecorator`，默认值统一使用 `utcnow()`）。写入时统一转换为 UTC；SQLite 不保存时区，落库为无时区 UTC 文本，与历史数据格式完全兼容；读取时 SQLite 自动补回 UTC 时区，PostgreSQL 等带时区数据库统一转换为 UTC，保证 ORM 属性始终为 aware datetime（带 `tzinfo`）。DDL 仍为带时区时间列，无需新增迁移。
- **接口返回**：所有 datetime 字段（包括内置 RADIUS `runtime-status` 心跳 / 启动 / 热重载时间、RADIUS 会话与审计、后台任务与业务工单、备份、通知、报表、定时任务、SSE `server_time` / 事件 `at` 等）均带时区偏移（SQLite 存储的 UTC 时间输出为 `+00:00` 的 ISO 8601）。系统日志接口读取历史无时区 JSONL 时间时按 UTC 补全后输出 `+00:00`，并按解析后的 aware 时间排序。
- **文本日志与导出**：统一日志 formatter、任务日志行前缀（`append_log`）、业务日志（`deploy.log`）、采集日志“开始时间”、健康检查 / Celery Beat 心跳异常时间均输出带 `+HH:MM` 偏移的本地时间；历史不带偏移的日志行按 `TIMEZONE` 配置时区解释（业务日志、运行日志），运行日志接口统一返回配置时区 ISO 时间（固定微秒，便于排序）；报表 `_format_time` 与工单 / 模板 Excel 导出时间附加 `%z`，配置对比标签时间同样带偏移；备份与轮转文件名保持紧凑时间戳（仅作文件名标识）。Celery Beat 心跳详情中的最近心跳时间同样带时区偏移。
- **前端展示（`frontend/src/utils/format.ts`）**：所有页面统一调用 `formatTime` 将接口时间转换为浏览器本地时间展示（含系统日志业务 / 运行日志时间列、文件传输时间、内置 RADIUS 运行状态心跳等）；`formatTime` 兼容历史无时区字符串（`YYYY-MM-DD HH:mm:ss` 等按 UTC 补全 `Z`）与紧凑 `+0800` 偏移，避免浏览器把 UTC 时间误当本地时间造成固定偏移。

## 3. 目录结构

```text
NetAuto/
├── backend/
│   ├── app/
│   │   ├── api/                 # REST 接口：auth、automation、config、users、system、network、server-manage、notifications、reports、dashboard、realtime（SSE）
│   │   ├── core/                # 配置、数据库、JWT、密码哈希、凭据加密、受信任代理解析（proxy.py）、日志设置与轮转、运行期状态与控制文件（runtime_status.py）、应用内自愈（self_heal.py）、时间工具（timeutil.py）、分页工具（pagination.py）、系统日志、实时推送事件总线（realtime.py）、依赖
│   │   ├── drivers/             # 设备驱动抽象、Netmiko 驱动、厂商注册表、SSH 旧算法兼容
│   │   ├── models/              # SQLAlchemy 数据模型（自动化设备、业务工单、系统设置等）
│   │   ├── schemas.py
│   │   ├── radius/              # RADIUS 分层实现：protocol.py 协议向量、config.py 配置、builtin.py/auth.py 认证授权、accounting.py 计费、probe.py 探测、proxy.py 代理熔断、gateway.py 主备、dedup.py 去重、runtime.py 状态指标、sessions.py/audit.py/auth_test.py
│   │   ├── servers/             # 独立服务器进程入口：radius_server.py（含 UDP 监听热重载、限流、去重与指标）、file_server.py
│   │   ├── services/            # 批量下发、文件传输、采集、配置检查（config_check_service 调度执行 + config_check_engine 规则求值）、设备自动发现（discovery_service 扫描入库 + discovery_policies 策略校验匹配）、备份、调度、任务分发、设置、初始化、radius_service.py 兼容门面、并发槽位（concurrency.py）、network/（工单流程 / deploy_task_service 下发任务 / executor 执行器 / template_dsl 模板 DSL 安全渲染）、report 等
│   │   ├── workers/             # Celery 应用与任务（celery_app.py、tasks.py）
│   │   ├── main.py              # FastAPI 入口（仅 API，含 colorama 初始化与启动校验）
│   │   └── watchdog.py          # 本地服务看门狗（仅本地部署，python -m app.watchdog local|start|stop）
│   ├── scripts/
│   │   ├── reset_database.py    # 清空并重建数据库
│   │   ├── reset_admin_password.py # 重置 admin 密码（清待改密、旧 Token 失效）
│   │   └── smoke_test.py        # 冒烟测试（使用 Mock 驱动）
│   ├── tests/
│   │   ├── test_celery_heartbeat_log.py
│   │   ├── test_health_access_log.py
│   │   ├── test_log_setup.py
│   │   ├── test_loop_heartbeat.py
│   │   ├── test_network_deploy_tasks.py
│   │   ├── test_realtime.py
│   │   ├── test_trusted_proxy.py    # 受信任代理 / XFF 来源解析测试
│   │   ├── test_watchdog.py
│   │   └── test_web_login_system_log.py
│   ├── requirements.txt
│   ├── Dockerfile               # 后端镜像（API / worker / beat / servers）
│   ├── start_servers.sh         # 独立服务器进程统一启动脚本（Docker servers 容器 / Linux 手动）
│   └── .dockerignore
├── frontend/
│   ├── src/
│   │   ├── api/                 # 按业务域拆分的接口模块：http（客户端/拦截器/下载/错误消息）、auth、devices、system、network、configCheck、radius、notifications；index.ts 统一导出
│   │   ├── components/          # AccountSettings、ConfigDiff、描述表、下发弹窗、统一分页组件（PaginationBar）、统一密码输入框（MaskedPasswordInput）等
│   │   ├── composables/         # 跨页面复用逻辑：useListPagination（服务端分页页码 / 每页条数持久化 / 翻页与改页大小加载）、useLocalPagination（前端切片分页与越界回退）、useNetworkRequestPage（三类业务工单页列表/分页/导出/删除/下发弹窗公共逻辑）
│   │   ├── directives/          # labelClickGuard（表单标签空白区域点击拦截，替代原全局 DOM 观察）
│   │   ├── layouts/             # 主布局与侧边菜单
│   │   ├── router/              # 前端路由与角色守卫
│   │   ├── stores/              # auth、appSettings（业务工单开关等）
│   │   ├── views/               # 各功能页面：Devices、BatchDeploy、Transfers、Collectors、ConfigCheck、Settings、network/ 等
│   │   ├── utils/               # 通用工具：认证会话与刷新、SSE 实时客户端（realtime.ts）、分页、Tab 参数、密码校验、统一格式化（format.ts：时间/JSON/文件大小）等
│   │   └── types.ts
│   ├── nginx.conf
│   ├── Dockerfile               # 前端镜像（Node 构建 + Nginx）
│   └── .dockerignore
├── logs/                        # 运行日志（自动创建，不入库，详见第 7 节）
│   ├── .state/                  # 统一收纳的隐藏运行期状态
│   │   ├── .log_rotation_policy.json  # 跨进程共享的日志保留天数策略快照（日志固定每天 00:00 轮转）
│   │   ├── locks/               # 跨进程日志写入锁文件（记录目标日志路径，供孤儿锁清理）
│   │   ├── heartbeat/           # 前端运行状态（供系统信息接口与手动重启确认前端已换新实例）
│   │   │   └── frontend.json        # Vite 实际监听端口 / node PID / instance_token / 启动时间
│   │   ├── watchdog.lock        # 本地看门狗单实例锁文件
│   │   ├── watchdog.pid         # 后台看门狗 PID 记录（stop 命令据此定位进程）
│   │   ├── watchdog.restart     # 页面「重启服务」手动重启请求文件（看门狗消费后清理）
│   │   └── watchdog.stop        # 后台看门狗停止请求文件（控制台信号不可用时的兜底）
│   ├── backend.log/<服务名>/<服务名>.log  # api / file-server / radius-server / celery-worker / celery-beat / watchdog
│   ├── frontend.log/frontend.log
│   ├── task/<任务类型>/<YYYY-MM-DD_HH-mm-ss>/...
│   ├── network/deploy.log
│   └── system.log/system_logs.log
├── data/                        # 本地 SQLite / 运行数据（自动创建；除 ui_layout_defaults.json 外不入库）
│   └── ui_layout_defaults.json  # 全局默认表格列宽 / 分页配置
├── .env                         # 根目录环境变量（需手工创建，仓库未提供 .env.example）
├── docker-compose.yml
├── start_windows.bat
├── stop_windows.bat            # Windows 停止本地看门狗与全部受托管服务
├── start_linux.sh
├── README.md
└── NetAuto使用说明书.docx
```

> 详细的日志目录与跨进程轮转机制见第 7 节；说明书与 README 是随代码同步维护的文档，不参与运行时逻辑。

---

## 4. 并发、运行模式与设备锁

### 4.1 运行模式 `RUNTIME_MODE`

| 模式 | 行为 | 适用场景 |
| --- | --- | --- |
| `eager`（默认） | 不依赖 Redis / Worker / Beat；异步业务任务由 `task_runner.py` 的本地回退 runner 执行（固定 **8 个 worker** + 有界队列 **128**，队列满时拒绝并提示“后台任务队列已满，请稍后重试”）；定时任务由进程内本地调度线程检查到期任务 | 单机开发、小规模试用 |
| `celery` | 任务投递 Celery Worker 执行，Beat 负责按计划投递定时任务触发（`scheduled_tasks.check` 每分钟，`logs.cleanup` 每小时，`beat.heartbeat` 每 10 秒）；Celery 不可用时自动降级 | 生产、多进程 / 多实例部署 |

- **统一任务模式**（`celery` / `degraded_local` / `recovering`）由 `task_runner.py` 维护，任务分发、定时调度与设备锁共用同一状态。`celery` 模式正常时，异步业务任务（含定时任务的具体执行）由 Worker 执行；Beat 仅投递触发。API 健康检查访问汇总、Celery 状态监控、任务心跳、设备锁续期等辅助线程，以及手动备份等同步接口不属于异步派发范围；手动 AD 域同步已改为后台派发（`run_ldap_sync_task` / 本地线程），接口立即返回运行记录并轮询状态。Worker 执行单个任务时仍按任务并发数用进程内线程池并发操作多台设备。
- **降级与恢复**：启动探测或运行中监控（每 15 秒检查在线 Worker 与 Beat 心跳；Beat 心跳键 TTL 30 秒）发现异常时进入 `degraded_local`，启动本地调度线程并将异步业务任务回退到本地有界队列执行（回退日志限频 60 秒）。Celery 恢复后先进入 `recovering`：停止本地调度并等待本地回退队列排空，再切回 `celery`。Celery 任务执行状态由业务表维护，不使用 Redis 保存结果（`task_ignore_result=True`），避免堆积 `celery-task-meta-*`。
- **Celery 配置**：`task_ignore_result=True`、`worker_max_tasks_per_child=200`、`worker_prefetch_multiplier=1`、`visibility_timeout=6h`；不设置任务级总超时，单设备连接 / 命令超时由系统设置兜底。Celery 默认 `prefork`；本地看门狗拉起的 Worker 使用 `--pool=threads --concurrency=4`（`watchdog.py`），Docker Compose 的 `worker` 服务使用 `--pool=threads --concurrency=8`（`docker-compose.yml`）。这里统一用单进程多线程，是为了让 Beat 心跳小时汇总在同一个 Worker 进程内累计为一条日志，避免多进程各自汇总后重复写入。
- **Celery 主循环自愈触达**：`celery_app.py` 通过 `worker_consumer` / `beat_scheduler` 分别启用 `NetAutoConsumer` 与 `NetAutoPersistentScheduler`（`backend/app/workers/celery_heartbeat.py`），只在 Worker 事件循环（异步 `hub.call_repeatedly` / 同步 `perform_pending_operations`）与 Beat 调度 `tick()` 主线程内每 5 秒调用 `SelfHealMonitor.touch()` 刷新“最后有效工作时间”，不依赖后台线程、Redis 或 Broker；Beat 调度休眠时间上限同步限制为 5 秒，确保空闲时也持续刷新；优雅关闭时先停止自愈监控，避免排空 / 停机耗时触发误退出。超过 `SELF_HEAL_TIMEOUT_SECONDS`（默认 300 秒）无推进时以退出码 75 主动退出，由看门狗或 Docker restart policy 拉起。该机制与下方“Beat → Broker → Worker → Redis”链路心跳相互独立：后者仍供系统信息页判断整条 Beat 心跳链路是否存活。

### 4.2 并发上限

- 单任务并发数统一限制 **1~32**（前后端均收敛越界值），默认：批量下发 20、信息采集 20、配置检查 20、设备自动发现 20、定时任务 20、文件传输 5。系统设置不再提供“最大设备并发”项。
- 同一进程内所有并发业务（批量下发、业务工单下发目标、文件传输、自动发现、配置检查、信息采集、定时备份 / 保存 / 巡检 / 采集）共享进程内 `BoundedSemaphore(64)` 全局并发槽位；Celery 多进程模式下每个进程各自持有一份 64 槽位（不使用 Redis 跨进程计数）。等待全局槽位的工作线程不会丢弃任务，也不会阻塞 API 请求线程。业务工单单个下发任务最多同时执行 4 个目标线程，再受全局槽位与端点锁约束。
- 队列 / 线程池按任务自身并发数创建工作线程，超出全局 64 时等待槽位；本地回退 runner 的 8 worker 限制同时执行的后台任务数，与单任务内部设备级线程池相互独立。

### 4.3 设备锁

- 按统一任务模式选择锁后端：`celery` 模式使用 Redis 锁（Redis 连接 / 读写超时 3 秒，异常直接报错不静默降级）；`eager` 模式使用进程内锁。
- `degraded_local` / `recovering` 模式：若本次降级周期尚未启用进程内锁且 Redis 端口可达（或处于恢复排空阶段），继续使用 Redis 锁；仅当 Redis 端口不可达且经过宽限期（`CELERY_DEGRADE_GRACE_SECONDS`，默认 60 秒，0~3600）后才降级为进程内锁，宽限期内保持失败等待在途任务收尾。一旦启用进程内锁，本次降级周期保持进程内锁，直到恢复 `celery` 且本地回退队列排空后才切回 Redis，避免同一批任务跨锁域并发操作设备。
- 锁默认 5 分钟过期，持锁期间后台心跳续期；未抢到锁时单次等待 15 秒、最多重试 2 次，仍失败报“设备正在被其他任务操作”；释放 / 续期校验 token，避免误删其他任务锁。
- **统一物理端点锁**：锁键统一为 `endpoint:<host>:<port>`（`endpoint_lock(host, port)`，DHCP 等无端口场景端口记 0），覆盖自动化设备、业务网络设备（管理 IP + SSH/Telnet 实际端口）、DHCP 服务器以及 `devices` 表中同端点设备；批量下发、文件传输、采集、备份、配置检查、定时任务与业务工单下发共用同一命名空间，不同资产配置同一 IP:端口时也视为同一物理设备串行执行。
- **进程内锁只在单 API 实例内互斥**，横向扩展多个 API 实例前必须恢复 Redis；降级期间以及恢复排空窗口内应避免多实例部署（恢复瞬间 Beat 独立触发的 Worker 任务不经过 API 分发门控，可能与本地收尾任务短时重叠）。

### 4.4 任务回收与一致性

- 所有后台任务记录（定时任务、批量下发任务 / 目标、业务工单下发任务 / 目标、信息采集任务 / 运行记录、配置检查运行 / 结果、文件传输作业 / 目标、外部通知发送记录、报表记录、AD 域手动同步记录、RADIUS 后台认证测试记录）执行期间每 60 秒刷新 `heartbeat_at`。
- 调度检查回收僵尸记录：`pending` / `queued` 超过 6 小时未开始或 `running` 超过 12 小时无心跳且未回写结果的记录标记为失败并写原因；已回收记录不会被迟到结果改回成功；正常长任务因持续心跳不会被误判。业务工单任务被回收时同步把 `deploying` 工单标记为 `failed`，`deploy_message` 写入具体原因（排队超过 6 小时派发丢失 / 执行超过 12 小时无心跳），管理员核对设备后可仅重试失败目标。
- 定时任务到期检查会原子推进 `next_run_at` / `last_run_at` 后再派发，避免并发重复触发；运行状态含 `queued / running / success / partial / failed`；“立即执行”同样后台派发并返回排队记录。

---

## 5. 部署拓扑与本地服务看门狗

### 5.1 部署形态

| 形态 | 组成 | 适用场景 |
| --- | --- | --- |
| 本地开发 | 本地看门狗（`app.watchdog local`）+ Uvicorn（API）+ Vite（页面）+ 文件服务器 / RADIUS / Celery（可选）独立进程 | 日常开发、调试；应用内自愈主动退出或进程退出时只自动拉起该服务（每服务 1 小时最多 2 次） |
| 标准 Compose | web（Nginx）+ api + servers（RADIUS + FTP/TFTP 同容器）+ worker + beat + db + redis | 生产、批量下发、定时任务、RADIUS 认证 / 计费、FTP/TFTP；各容器异常退出由 Docker 重启策略自动拉起 |
| 小规模单机 | api + db，`RUNTIME_MODE=eager` | 内网小规模、希望减少依赖（服务器进程可按需启动） |

### 5.2 本地服务看门狗（`backend/app/watchdog.py`）

看门狗只用于本地部署，只依赖 Python 标准库，入口 `python -m app.watchdog local`（前台运行，Linux 启动脚本与调试使用）、`python -m app.watchdog start`（后台独立隐藏控制台启动，Windows 启动脚本使用）和 `python -m app.watchdog stop`（停止后台看门狗及全部受托管服务）。**看门狗只负责进程托管与“进程退出 → 拉起”**：启动阶段一次性等待 API `/health` 就绪后拉起依赖服务，运行期间不再做任何端口 / 健康探测，只检查托管进程是否退出（应用内自愈主动退出后同样由这里拉起）。看门狗全程不连接数据库和 Redis；数据库和 Redis 也不在停止 / 重启范围内。Docker 部署不使用看门狗，API 容器运行不带 `--reload` 的 `uvicorn`，各容器通过 `restart: unless-stopped` 处理异常退出；Linux 本地模式下每个子服务使用独立会话 / 进程组，Windows 下各服务运行在独立隐藏控制台，互不干扰。

- **应用内自愈（`backend/app/core/self_heal.py`）**：每个关键业务进程内创建 `SelfHealMonitor`，由主循环线程（API 事件循环、Celery Worker / Beat 主循环、文件服务器配置轮询主循环、RADIUS 认证 / 计费监听线程与配置轮询循环）周期调用 `touch(组件名)` 刷新“最后有效工作时间”（基于 `time.monotonic` 单调时钟，不受 NTP / 手动改系统时间影响）；首次 `touch()` 后才启动后台监控线程，因此进程初始化阶段不会被误判。后台线程默认每 5 秒检查一次，任一已登记组件超过 `SELF_HEAL_TIMEOUT_SECONDS`（默认 300 秒 / 5 分钟）没有推进时，记录关键日志、刷新日志处理器并以约定退出码 **75**（EX_TEMPFAIL）主动退出，交由看门狗（本地）或 Docker restart policy 拉起；退出前会持锁按当前单调时钟复核一次，若组件已在复核期间恢复则不退出。监控线程感知到墙钟间隔明显超过检查周期（超过“检查间隔 + 10 秒”）时，视为系统休眠 / 待机恢复或监控线程被冻结，重置全部组件时间戳并跳过本次判定；服务优雅停止时先 `stop()` 监控线程，避免关闭清理耗时超过阈值触发误退出。各进程接入的组件：
  - API：Uvicorn 主事件循环（`event-loop`，应用初始化完成后开始刷新）；
  - Celery Worker：事件循环 / 同步循环主线程（`worker-loop`）；Celery Beat：调度循环 `tick()` 主线程（`beat-scheduler`），空闲休眠上限同步限制为 5 秒；
  - 文件服务器：配置轮询主循环（`main-loop`，捕获异常后的退避重试同样计入有效推进）；
  - RADIUS 服务：认证 UDP 服务循环（`auth-loop`）、计费 UDP 服务循环（`acct-loop`）与监听配置热重载循环（`config-loop`）。
  - **盲区**：若进程因 GIL 长期被占满或硬死锁导致自愈监控线程本身也无法调度，则无法主动退出，此时需依赖人工介入；前端 Vite 与 Docker 中的 Nginx 静态站点没有应用内自愈，只依赖进程退出后由进程管理器拉起；数据库与 Redis 不在托管范围内。
- **启动阶段与依赖顺序**：先拉起 API（单进程 Uvicorn，不再使用 `--reload`），启动阶段一次性请求 `GET /health`（绕过系统代理，单次超时默认 2 秒，要求 HTTP 200 且 JSON `status == "ok"`）；就绪后依次拉起已启用的文件服务器、RADIUS、Celery（`RUNTIME_MODE=celery` 时 Worker / Beat）与前端 Vite；在 `WATCHDOG_STARTUP_GRACE`（默认 20 秒）内未就绪或 API 启动阶段退出时，按“启动失败”处理（不计入自动拉起配额，按退避重试启动）。`RUNTIME_MODE=eager` 时不启动 Worker / Beat。`GET /health` 仅检查 API 自身，不因数据库 / Redis 抖动触发整套服务停机。
- **运行期拉起（仅按进程退出）**：主循环默认每 `WATCHDOG_POLL_INTERVAL`（3 秒）检查一次各托管进程存活；任一服务进程退出（包括应用内自愈以退出码 75 主动退出）时，由该服务独立后台恢复线程执行“停止旧进程 → 指数退避 / 窗口判断 → 重新拉起”，主循环不被停止或拉起阻塞，其他服务继续运行；只有异常服务会被重启，不会牵连文件服务器、RADIUS、Celery 与前端。进程存活但主循环卡死的情况由应用内自愈负责（见上）。看门狗作为父进程精确托管子进程树（Windows Job Object + 针对托管根 PID 的 `taskkill /T` 兜底；Linux / macOS 独立会话 / 进程组），不按进程名误杀。
- **API 代码变更重启（替代 Uvicorn `--reload`）**：看门狗周期比对 `backend/app` 下 `.py` 文件的路径 / 大小 / 修改时间快照，发现变更后在 `WATCHDOG_API_RELOAD_DEBOUNCE`（默认 1 秒）内防抖，随后只停止并重启 API 进程（不计入自动拉起配额），不因 `data` 下 SQLite 写入或其他目录变化触发；前端仍由 Vite 自身热更新。
- **Windows 独立隐藏控制台**：`start` 通过 `CREATE_NEW_CONSOLE` + `STARTF_USESHOWWINDOW / SW_HIDE` 为看门狗创建独立隐藏控制台；看门狗为 API、文件服务器、RADIUS、Celery Worker / Beat、前端各自创建独立隐藏控制台，子进程 stdout / stderr 通过管道由看门狗统一写日志。停止单个服务时，看门狗通过隐藏辅助进程附加到该服务的独立控制台广播 `CTRL_BREAK` 做优雅停止，超时后按 Job Object / 进程树精确强杀，不依赖共享控制台信号；看门狗自身与每个服务的控制台互不干扰。
- **后台启动与停止**：`start` 启动看门狗后写入 `logs/.state/watchdog.pid` 并等待确认启动成功，启动脚本随后返回；看门狗运行中在 `logs/.state/watchdog.pid` 记录自身 PID 与进程创建时间标识（`process_created_at`）；`start` / `stop` 读取时校验 PID 存活且创建时间一致，避免看门狗退出后 PID 被其他进程复用时误判或误发控制台信号。`stop`（`stop_windows.bat` 调用）写入 `logs/.state/watchdog.stop` 停止请求并发送控制台 `CTRL_BREAK`（Linux 发送 `SIGTERM`），等待看门狗按“先依赖服务后 API”的顺序停止全部业务进程、清理 PID / 停止请求文件并释放 `logs/.state/watchdog.lock` 后退出；停止请求文件同时作为控制台信号失败时的兜底，看门狗主循环每个周期检查一次。
- **页面手动重启（「系统设置 → 重启服务」）**：仅本地看门狗托管模式支持（API 进程带有 `NETAUTO_INSTANCE_TOKEN` 且 `logs/.state/watchdog.pid` 指向存活的看门狗）；`POST /api/system/settings/restart-services` 由管理员触发并记录系统日志，接口原子写入 `logs/.state/watchdog.restart` 后立即返回 202，看门狗主循环在 `not_before` 之后消费该请求，只为 `api` 与 `frontend` 启动各自后台恢复线程执行停止旧进程 → 拉起新进程，不占自动拉起配额、不影响文件服务器 / RADIUS / Celery / 数据库 / Redis；非法或过期请求文件启动 / 退出时自动清理。前端确认后提交请求，等待 API 启动时间变化与前端同源首页可访问后自动整页刷新（前端 `logs/.state/heartbeat/frontend.json` 仍记录 node PID / `instance_token` / 实际监听端口 / 启动时间，供系统信息接口 `frontend_pid` / `frontend_started_at` 与重启确认使用，看门狗运行期不读取）。Docker 部署无本地看门狗，接口返回 409。
- **自动拉起配额与退避**：按服务独立统计，初始启动、启动失败重试、API 代码变更重启、页面手动重启与手动停止（`stop` / `stop_windows.bat` / 前台 `Ctrl+C`）不计入自动拉起次数；每个服务在 1 小时滑动窗口内最多自动拉起 2 次（`WATCHDOG_RESTART_LIMIT` / `WATCHDOG_RESTART_WINDOW`）。窗口内次数已满时不再永久停用，而是记录告警并等待最早一次拉起滑出窗口（`window_retry_delay`）后自动继续重试。运行期进程退出确认后与每次拉起失败均按 `WATCHDOG_RESTART_BACKOFF_SECONDS`（默认 `3,10,30,60,120,300` 秒）指数退避，稳定运行达到 `WATCHDOG_STABLE_BACKOFF_RESET`（默认 10 分钟）清零退避层级，稳定运行满 24 小时（`WATCHDOG_STABLE_RESET`）清空窗口计数。手动停止（Windows 后台模式执行 `stop_windows.bat` 或 `python -m app.watchdog stop`；Linux 前台模式按 `Ctrl+C` 或关闭终端）会停止全部业务进程并干净退出，不触发自动重启。`logs/.state/watchdog.lock` 防止本地重复启动。
- **监控范围**：看门狗只托管本地业务进程（API、文件服务器、RADIUS、Celery Worker / Beat、前端 Vite）并按其进程退出拉起，不监控也不管理数据库与 Redis。
- **日志**：启动就绪等待、进程退出检测、自动拉起、启动失败重试、API 代码变更重启、手动重启、退避重试、窗口满额等待、稳定运行重置等事件都写入 `logs/backend.log/watchdog/watchdog.log`；应用内自愈触发的主动退出记录在各服务自身日志（`self_heal` 日志器）中。本地模式由看门狗进程内共享写入器将子进程 stdout / stderr 管道按服务分别头插写入 `logs/backend.log/<服务名>/<服务名>.log` 与 `logs/frontend.log/frontend.log`，并通过 `NETAUTO_LOG_SERVICE` 标识子进程服务、通过 `NETAUTO_LOG_STDOUT_CAPTURED=1` 让 Python 子进程只保留控制台流输出、不直接打开服务日志文件，避免 Windows 下多进程句柄导致轮转重命名失败，也避免重复落盘。日志名区分来源：`netauto.watchdog.local` 看门狗、`uvicorn*` API、`__main__` 独立服务器、`celery*` Worker/Beat。

看门狗配置（可写在根目录 `.env`，本地由启动脚本导出；非法值会导致看门狗启动失败并退出）：

| 变量 | 作用 | 默认值 |
| --- | --- | --- |
| `WATCHDOG_API_URL` | API 启动就绪检查地址；本地默认 `http://127.0.0.1:${BACKEND_PORT}/health` | 见左 |
| `WATCHDOG_POLL_INTERVAL` | 主循环进程退出检查与 API 代码变更检测间隔（秒，> 0） | `3` |
| `WATCHDOG_HTTP_TIMEOUT` | 启动阶段单次 `/health` 就绪探测超时（秒，> 0） | `2` |
| `WATCHDOG_STARTUP_GRACE` | API 启动就绪等待宽限期（秒，> 0），超时按启动失败重试且不计配额 | `20` |
| `WATCHDOG_STOP_TIMEOUT` | 停止单个业务进程组的优雅等待秒数（> 0），超时强制结束 | `20` |
| `WATCHDOG_RESTART_LIMIT` | 单服务滑动窗口内最多自动拉起次数（整数，>= 1） | `2` |
| `WATCHDOG_RESTART_WINDOW` | 自动拉起次数滑动窗口（秒，> 0） | `3600` |
| `WATCHDOG_STABLE_RESET` | 自动拉起后连续稳定运行多久清空该服务计数（秒，> 0） | `86400` |
| `WATCHDOG_API_RELOAD_DEBOUNCE` | API 代码文件变更防抖时间（秒，>= 0，0 关闭自动重启） | `1` |
| `WATCHDOG_RESTART_BACKOFF_SECONDS` | 进程退出确认后 / 拉起失败的指数退避序列（逗号分隔秒数，每项 > 0） | `3,10,30,60,120,300` |
| `WATCHDOG_STABLE_BACKOFF_RESET` | 稳定运行多久重置退避层级（秒，> 0） | `600` |

应用内自愈配置（`SELF_HEAL_*`，可写在根目录 `.env`，对所有接入自愈的进程生效；非法值记录告警并回退默认值，不会导致启动失败）：

| 变量 | 作用 | 默认值 |
| --- | --- | --- |
| `SELF_HEAL_ENABLED` | 是否开启应用内自愈（`true` / `false`，仅调试时可临时关闭） | `true` |
| `SELF_HEAL_TIMEOUT_SECONDS` | 主循环“最后有效工作时间”超过多少秒未推进时主动退出（秒，> 0） | `300` |
| `SELF_HEAL_CHECK_INTERVAL_SECONDS` | 后台监控线程检查间隔（秒，> 0）；不允许超过超时阈值的一半，超过时自动收缩 | `5` |
| `SELF_HEAL_RESUME_DETECT_GAP_SECONDS` | 监控线程相邻两轮墙钟间隔超过“检查间隔 + 该余量”时视为系统休眠恢复 / 线程被冻结并重置时间戳（秒，>= 0） | `10` |

> 修改 `WATCHDOG_*` 或 `SELF_HEAL_*` 后需重新执行本地启动脚本 / 重启对应服务。看门狗默认每 **3 秒**检查一次进程存活，启动阶段一次性等待 API `/health` 就绪，运行期不做健康探测；应用内自愈默认每 5 秒检查一次、主循环 300 秒无推进时以退出码 75 退出，由看门狗或 Docker restart policy 拉起。API 对 `/health` 的逐条访问日志和 `beat.heartbeat` 逐条日志均会被汇总为每小时一条（见第 7 节）。
---

## 6. 环境变量与系统设置

### 6.1 当前 `.env` 变量

环境变量统一配置在根目录 `.env`（仓库未提供 `.env.example`，需手工创建；后端固定读取项目根目录 `.env`，与工作目录无关），启动时读取，修改后需重启后端 / 重建容器。超时设置、日志保留天数、备份保留等运行期配置**不从环境变量读取**，由数据库 `system_settings` 管理（见 6.3）；密码策略（至少 8 位且包含大写字母、小写字母、数字、特殊符号中的 3 种）与高危命令检查为内置固定行为，不提供配置项。

| 变量 | 作用 | 代码默认值 / 要求 |
| --- | --- | --- |
| `APP_NAME` | 平台名称（API 文档、健康检查、系统信息） | `NetAuto 网络自动化平台` |
| `APP_ENV` | 运行环境：`development` / `production` / `test`；`production` 开启严格启动校验 | `development`；Compose 设为 `production` |
| `TIMEZONE` | 后端配置时区（日志时间、导出 / 报表时间、定时任务 cron 及历史无时区日志解释）；数据库统一存 UTC，接口时间均带时区偏移，前端按浏览器本地时区展示（见 2.13） | `Asia/Shanghai` |
| `DEBUG` | 后端调试日志 | `false` |
| `SECRET_KEY` | JWT 签名密钥 | 开发默认值不安全；**生产必填**，>=32 位随机 |
| `ACCESS_TOKEN_EXPIRE_MINUTES` | Access Token（JWT）有效期（分钟）；短效令牌，过期后前端自动用 HttpOnly Refresh Cookie 续期 | `15` |
| `REFRESH_TOKEN_EXPIRE_HOURS` | Refresh Token 默认登录保持时长（小时）；可在系统设置「超时设置 → 登录保持时长（小时）」中覆盖（键 `timeout.login_idle_hours`，1~168） | `12` |
| `AUTH_COOKIE_SECURE` | Refresh Cookie 的 `Secure` 属性：`auto` 按请求是否 HTTPS 自动决定（兼容当前纯 HTTP 与未来 HTTPS 反代），`true` 始终开启，`false` 关闭 | `auto` |
| `DATABASE_URL` | 数据库连接串 | 本地 SQLite `./data/netauto.db`；Compose 覆盖为 PostgreSQL |
| `REDIS_URL` | Celery 消息代理、设备锁与 SSE 跨进程事件广播 Redis 地址 | `redis://localhost:6379/0`；仅 `RUNTIME_MODE=celery` 使用 |
| `REALTIME_REDIS_ENABLED` | SSE 事件是否通过 Redis Pub/Sub 跨进程广播；设为 `false` 时仅进程内推送（无 Redis 的单机部署可关闭） | `true` |
| `RUNTIME_MODE` | 运行模式：`eager`（本地回退 runner：8 worker + 有界队列 128）/ `celery`（Worker + Beat，失联自动降级 `degraded_local`）；兼容旧环境变量 `TASK_MODE` | `eager`；Compose 用 `celery` |
| `CELERY_DEGRADE_GRACE_SECONDS` | Celery 失联后设备锁宽限期（秒），0 表示立即降级 | `60`，范围 0~3600 |
| `SELF_HEAL_*` | 应用内自愈参数（`SELF_HEAL_ENABLED` / `SELF_HEAL_TIMEOUT_SECONDS` / `SELF_HEAL_CHECK_INTERVAL_SECONDS` / `SELF_HEAL_RESUME_DETECT_GAP_SECONDS`，见 5.2；API、Celery Worker / Beat、文件服务器、RADIUS 进程生效） | 默认开启；超时 `300` 秒；检查间隔 `5` 秒；休眠恢复检测余量 `10` 秒 |
| `DATA_DIR` | 运行数据目录（上传 / 下载中转、FTP/TFTP 共享根目录、布局默认值、Celery Beat 调度文件） | `./data`；Compose 为 `/app/data` |
| `CREDENTIAL_KEY` | 设备密码、网络设备密码、传输密码、渠道 / RADIUS / AD 等敏感字段的 Fernet 密钥 | 空；为空时开发环境从 `SECRET_KEY` 派生；**生产必填且必须显式配置** |
| `AUTO_CREATE_TABLES` | 启动时自动建表、初始化管理员与业务种子数据 | `true` |
| `ENABLE_MOCK_DRIVER` | 启用 Mock 设备驱动（仅测试） | `false`；生产禁止开启 |
| `DEVICE_REGIONS` | 设备区域下拉选项（英文 / 中文逗号分隔，分区域导出作文件名） | `华东,华南,华北`；至少一个合法选项 |
| `DEVICE_TYPES` | 设备类型下拉选项（分区域导出作 sheet 名） | `核心交换机,接入交换机,路由器`；至少一个合法选项 |
| `CORS_ORIGINS` | 允许跨域的前端来源，逗号分隔 | `http://localhost:5173,http://127.0.0.1:5173`；生产须为实际地址且不能含 `*` |
| `TRUSTED_PROXIES` | 受信任反向代理地址（逗号分隔，支持单个 IP、CIDR 网段与主机名，如 Compose 服务名 `web`）；仅直连来源命中时采信 `X-Forwarded-For` / `X-Forwarded-Proto`。优先比对 IP / CIDR；仅配置主机名且未命中时才在后台解析，请求最多等待 200 毫秒，慢 DNS 不阻塞请求；成功结果按完成时刻缓存 60 秒，失败结果按完成时刻负缓存 5 秒后重试 | 空 |
| `POSTGRES_PASSWORD` | Compose 中 PostgreSQL 密码 | Compose 默认 `netauto`；仅首次初始化数据目录时生效 |
| `LOG_DIR` | 日志目录 | `./logs`；Compose 为 `/app/logs` |
| `API_PREFIX` | API 路径前缀（一般不改） | `/api` |

**设备选项校验**：`DEVICE_REGIONS` / `DEVICE_TYPES` 至少一个选项、不可重复、每项不超过 31 字符，不能包含 `\ / * ? : [ ] < > " |` 或控制字符，不能以单引号开头 / 结尾；区域作为文件名不能以 `.` 结尾，不能使用 `CON / NUL / COM1` 等 Windows 保留名。不合法时后端拒绝启动并提示变量与选项。

**生产启动校验**（`APP_ENV=production`）：`SECRET_KEY` 必须替换为至少 32 位随机值、`CREDENTIAL_KEY` 必须显式配置、`CORS_ORIGINS` 不能含 `*`、`ENABLE_MOCK_DRIVER` 必须关闭，否则拒绝启动；初始管理员口令随机生成且仅在首次创建时输出一次，不再提供固定初始口令。`SECRET_KEY`、`CREDENTIAL_KEY` 上线后不要随意修改。

### 6.2 Compose / 启动脚本 / 独立进程额外变量

| 变量 | 作用 | 默认值 |
| --- | --- | --- |
| `NETAUTO_API_IMAGE` / `NETAUTO_WEB_IMAGE` | Compose 使用的后端 / 前端镜像 | `netauto-api:latest` / `netauto-web:latest` |
| `WEB_PORT` | Compose 前端映射到宿主机端口 | `8080` |
| `FTP_HOST_PORT` / `FTP_CONTAINER_PORT` | FTP 宿主机映射端口 / 容器内监听端口 | `21` / `21` |
| `FTP_PASSIVE_PORTS` | Compose 与文件服务器进程共用的被动端口范围 | `30000-30100` |
| `TFTP_HOST_PORT` / `TFTP_CONTAINER_PORT` | TFTP 宿主机映射端口 / 容器内监听端口（UDP） | `69` / `69` |
| `FILE_SERVER_BIND_HOST` | 文件服务器进程监听地址 | `0.0.0.0` |
| `FTP_PORT` / `TFTP_PORT` | 文件服务器进程端口覆盖（优先于页面配置，Compose 由容器端口变量注入） | 取页面配置（21 / 69） |
| `RADIUS_AUTH_HOST_PORT` / `RADIUS_AUTH_CONTAINER_PORT` | RADIUS 认证端口宿主机映射 / 容器监听（UDP） | `1812` / `1812` |
| `RADIUS_ACCT_HOST_PORT` / `RADIUS_ACCT_CONTAINER_PORT` | RADIUS 计费端口宿主机映射 / 容器监听（UDP） | `1813` / `1813` |
| `RADIUS_BIND_HOST` | RADIUS 进程监听地址覆盖（Compose 固定 `0.0.0.0`） | 取页面配置（0.0.0.0） |
| `RADIUS_AUTH_PORT` / `RADIUS_ACCT_PORT` | RADIUS 进程认证 / 计费端口覆盖 | 取页面配置（1812 / 1813） |
| `BACKEND_PORT` | 本地开发后端端口 | `8000` |
| `FRONTEND_PORT` | 本地开发前端端口 | `5173`（可由 `VITE_PORT` 派生） |
| `VITE_PORT` / `VITE_API_PROXY` | Vite 开发服务器端口 / 后端代理地址 | `5173` / `http://localhost:8000` |
| `WATCHDOG_*` | 看门狗参数（见 5.2） | 进程存活检查间隔 `3` 秒；启动阶段一次性等待 `/health`（宽限 `20` 秒）；API 代码变更防抖 `1` 秒；每服务 1 小时最多自动拉起 2 次（满额等待窗口释放继续重试）；指数退避 3s→10s→30s→1min→2min→5min；稳定 10 分钟重置退避、24 小时清空窗口计数 |
| `SELF_HEAL_*` | 应用内自愈参数（见 5.2） | 默认开启；主循环 300 秒无推进时主动退出（退出码 75）；检查间隔 `5` 秒（自动收缩为超时阈值一半以内）；休眠恢复检测余量 `10` 秒 |

### 6.3 系统设置（`system_settings` 表）

系统设置与文件服务器配置保存在数据库，按 `settings_service.py` 的 `SETTING_DEFINITIONS` 管理，默认值如下：

| 分组 | 配置项 | 默认值 / 范围 |
| --- | --- | --- |
| 超时设置 | SSH 连接超时 | 16 秒，1~300 |
| 超时设置 | Telnet 连接超时 | 2 秒，1~300 |
| 超时设置 | 命令超时 | 60 秒，1~1800；覆盖查看、读取配置、下发、提交与保存 |
| 超时设置 | 文件传输超时 | 10 秒，1~300；SCP / SFTP 通道空闲超时 |
| 超时设置 | 自动发现最长执行时长 | 12 小时，0~168；0 表示不限制 |
| 超时设置 | 登录保持时长（小时） | 12，1~168；登录后在该时长内打开页面或有操作会自动顺延，连续超过该时长无活动则需重新登录（键 `timeout.login_idle_hours`，映射 `refresh_token_expire_hours`） |
| 日志和备份 | 保留日志天数 | 90，90~720；所有类型日志固定每天 00:00 按天轮转，按文件修改时间保留该天数内的历史日志与轮转备份，超期自动清理，当前活跃日志始终保留 |
| 日志和备份 | 备份保留天数 | 90，0~3650；0 表示不按天数清理 |
| 日志和备份 | 每台设备保留份数 | 20，0~10000；0 表示不按份数清理 |
| 业务工单 | MAC 白名单 / IP-MAC 绑定需要审批 | 关闭；开启后提交进入待审批，关闭直接待下发 |
| 业务工单 | 国际网权限需要审批 | 开启 |
| 业务工单 | 三类下发前确认 | 开启；开启时管理员预览命令后确认，关闭时审批通过自动下发 |
| 业务工单 | 各类审批人 | 默认空（全部 `approver` 可审批，`admin` 始终可审批）；仅列出 `approver` 账号 |
| 业务工单 | DHCP PowerShell 超时 | 60 秒，1~600 |

- **页面交互**：页头有“刷新”“重启服务”“保存设置”，没有全页“恢复默认”；“重启服务”二次确认后调用 `POST /api/system/settings/restart-services` 请求本地看门狗重启前端 Web 与后端 API（不重启文件服务器 / RADIUS / Celery / 数据库），按钮在等待服务恢复期间显示“重启中...”，恢复后自动刷新页面，Docker 部署或未检测到本地看门狗时提示无法重启。每个设置项旁有“恢复默认”，点击后仅重置该表单项（含清空密钥类字段，保存时传 null 清除），需再点击“保存设置”才写入数据库。密码 / 密钥类字段留空保存表示保持原值。系统设置页签内的表单区支持纵向滚动，避免固定高度卡片裁剪较长分组；其中“业务工单”分组按“审批设置 / 下发前确认 / 审批人 / 其他设置”拆分子分组，桌面端以两列卡片展示、窄屏（≤1100px）自动降为单列，开关项的说明文字与标签同行完整换行展示（不再单行省略），输入 / 下拉类控件的说明文字直接作为控件框内占位文字（悬停查看完整说明），卡片的子分组与控件复用公共字段组件 `frontend/src/components/SettingFieldControl.vue`，较矮屏幕仍可纵向滚动查看全部配置项。
- **热生效**：运行参数修改后立即生效，无需重启；日志固定每天 00:00 按天轮转（不再提供轮转方式 / 周期 / 单文件大小上限配置），保留日志天数写入 `logs/.state/.log_rotation_policy.json` 由所有进程热同步；自动发现最长时长对新执行任务生效；登录保持时长对后续登录 / 刷新签发的新会话生效。旧键 `security.login_idle_hours`、`log.rotation`、`log.when`、`log.max_bytes`、`log.backup_count` 启动时自动迁移或清理，分组 `device` / `security` → `timeout`、`backup` / `log` → `log_backup`。部分规则（如 AD 域绑定密码留空保持原值）按各配置接口定义。
- **文件服务器配置**（「服务器管理 → 文件服务器」，键前缀 `server_manage.file_server.*`，分组 `server_manage_file_server`）：共享根目录 `file_server`（相对 `DATA_DIR`，也支持绝对路径，不存在自动创建）、启用 FTP（默认开，默认账号密码 `ftp/ftp`）、FTP 端口 21（1~65535）、FTP 账号 `ftp`、FTP 密码 `ftp`（加密保存，页面默认 `*` 掩码、按住眼睛查看明文，留空保持原密码，恢复默认并保存恢复为默认密码 `ftp`）、FTP 被动端口 `30000-30100`、启用 TFTP（默认开）、TFTP 端口 69（UDP）。旧版 `server_config.file_server.*` 与 `file_server.*` 键启动时自动迁移为当前键并删除旧键。页面按钮“刷新”“保存配置”及每项“恢复默认”；保存后由独立进程约 1 秒内检测应用。
- **系统信息面板**（`GET /api/system/settings/system-info`，只读采集、不返回密钥 / 连接串）：分三组——**运行状态**（运行模式（配置值 `runtime_mode`：eager / celery）、任务模式（实际运行状态 `task_mode`：celery / degraded_local / recovering）、Celery Beat、Redis、设备锁、降级开始时间、设备锁宽限期、本地待处理任务、本地调度线程、进行中任务、启用定时任务、最近触发时间；eager 模式下 Beat / Redis 显示“不适用”；鼠标悬停 Celery Beat 状态标签时通过 `beat_detail` 查看整条 Redis 心跳链路详情：最近心跳时间（带时区偏移）、Redis 键 TTL 剩余秒数，或键缺失 / Redis 读取失败等异常原因与可能故障环节）、**数据规模**（设备数、备份数、用户数（启用 / 总数）、数据库类型与 SQLite 大小，PostgreSQL 不采集库大小）、**运行环境**（服务、版本、环境、Mock 驱动、主机名、PID、操作系统、Python、时区、已运行时长、服务器时间、启动时间、日志目录、服务日志（后端各服务与前端日志生成数量 / 总大小，悬停查看逐项路径与大小）、数据目录、数据盘可用；其中日志目录、服务日志、数据目录、数据盘可用在运行环境表下方以单行四列描述表按顺序展示并单行省略，悬停可查看完整路径 / 明细）。不再展示单独“运行说明”行，统一任务模式说明在悬停“任务模式”标签（对应 `task_mode`）时显示。
- **通用交互**：登录后主布局保持一条 SSE 实时连接，所有菜单页（含仪表盘、工单申请 / 审批、设备管理、配置管理、服务器管理、用户管理、系统设置 / 日志等列表页与状态卡）在对应数据变化后自动静默刷新，也可通过页头“刷新”按钮手动刷新；系统信息页服务器时间与已运行时长由心跳校准后每秒本地走秒。SSE 事件经防抖后合并刷新，不显示整页加载遮罩；断线重连或标签页恢复可见后自动补齐当前页数据。表单页收到事件只刷新只读状态 / 列表，不覆盖正在编辑的表单；AD 域配置存在未保存修改时不自动覆盖。仅后台任务提交后的进度弹窗 / 任务状态查询仍按任务生命周期轮询并以终态停止。刷新保留已展开详情行，同一时间只展开一行；全局加载遮罩（`.el-loading-mask`）禁用文本选中，系统设置页刷新请求未完成前忽略重复调用，快速双击刷新不会重复请求也不会选中页面文字；全站分页统一每页 50/100/200/500（默认 50），所有分页栏固定在页面 / 标签页 / 弹窗 / 抽屉容器最底部一行，详情抽屉 / 弹窗中的表格占满剩余高度并内部滚动，支持切换每页条数与跳转到指定页。`GET /api/system/settings/public` 仅返回工单公开配置（`network`，含业务工单开关与当前用户审批权限）；`layout-defaults` 保存在 `DATA_DIR/ui_layout_defaults.json`（管理员访问 `/ui-save` 写入全局默认，版本号更新后所有浏览器下次刷新 / 切页强制覆盖本地记录）；调整表格模板默认列宽时需同步移除该文件中对应表的旧列宽并提升版本号，避免旧全局默认覆盖新模板列宽。

---

## 7. 日志系统

日志不写入数据库，统一放在项目根目录 `logs/`（Docker 中 `/app/logs`）：

```text
logs/
├── .state/                         # 统一收纳的隐藏运行期状态
│   ├── .log_rotation_policy.json   # 跨进程共享的日志保留天数策略快照（固定每天 00:00 轮转，API 启动 / 保存设置时原子更新）
│   ├── locks/                      # 跨进程日志写入锁文件（msvcrt / flock，记录目标日志路径）
│   ├── heartbeat/                  # 前端运行状态（系统信息 frontend_pid / frontend_started_at 与手动重启确认用，看门狗运行期不读取）
│   │   └── frontend.json           # 前端 Vite 实际监听端口 / node PID / instance_token / 启动时间
│   ├── watchdog.lock               # 本地看门狗单实例锁文件
│   ├── watchdog.pid                # 后台看门狗 PID 记录（start 写入 / stop 读取，含进程创建时间防 PID 复用）
│   ├── watchdog.restart            # 页面「重启服务」手动重启请求文件（看门狗消费后清理）
│   └── watchdog.stop               # 后台看门狗停止请求文件（stop 写入 / 看门狗退出时清理）
├── backend.log/
│   ├── api/api.log                 # API 进程（Uvicorn 启动 / 运行 / 访问日志、/health 小时汇总）
│   ├── file-server/file-server.log # 独立 FTP / TFTP 文件服务器
│   ├── radius-server/radius-server.log # 独立 RADIUS 服务
│   ├── celery-worker/celery-worker.log # Celery Worker（含 Celery Beat 心跳小时汇总）
│   ├── celery-beat/celery-beat.log # Celery Beat 调度进程
│   └── watchdog/watchdog.log       # 本地服务看门狗（启动就绪等待、进程退出拉起、API 代码变更重启、手动重启、退避重试、窗口等待、稳定运行重置）
├── frontend.log/
│   └── frontend.log                # 前端 Vite 开发服务器输出（本地看门狗启动时写入）
├── task/
│   ├── batch_deploy/<YYYY-MM-DD_HH-mm-ss>/task_<id>/target_<id>.log
│   └── collector/<YYYY-MM-DD_HH-mm-ss>/collector_<id>/run_<id>.log
├── network/
│   └── deploy.log                  # 业务日志（业务工单下发记录）
├── system.log/system_logs.log
```

- **最新条目置顶**：`backend.log/<服务名>/<服务名>.log`、`frontend.log/frontend.log`、任务日志（`task/`）、系统日志（`system.log/system_logs.log`）与业务日志（`network/deploy.log`）均按“最新条目在文件最上方”写入；单条多行记录（异常堆栈）和多行任务 / 设备输出块内部行序不变，整块置于旧内容上方；看门狗从管道读取带时间戳日志时将续行归入同一条记录。日志处理器先在内存缓冲并按 0.5 秒批量刷新（单批超过 256KB 立即刷新），避免每条日志重写整个文件；`read_log` 按新→旧返回任务日志，`read_deploy_log` 对历史正序文件兼容并按时间戳倒序分页；统一日志格式时间戳附带配置时区偏移（`+HH:MM`），`append_log` 任务日志行前缀、业务日志（`deploy.log`）与采集日志头同样附带偏移。
- **多进程写入与轮转安全**：所有写入先获取进程间文件锁（Windows `msvcrt` / Linux `flock`，锁文件在 `logs/.state/locks/`），在同目录写临时文件后原子替换，不长期持有日志文件句柄；看门狗 / API / 服务器 / Celery / Docker 容器同时写入不会交错，Windows 下轮转 `os.replace` 也不会因其他进程占用服务日志文件失败；外部程序短暂占用导致替换失败时重试，仍失败则跳过本次轮转等待下次重试，最后退回原地覆写保证日志不丢失。所有运行日志（各后端服务日志、`frontend.log`、`network/deploy.log`）固定每天 00:00 按本地日期轮转，不再提供按大小 / 每周 / 每月轮转配置；备份文件命名为 `<源日志名>_<YYYY-MM-DD_HH-MM-SS>.log`（如 `api_2026-12-22_00-15-47.log`，同秒多次追加 `_1`、`_2`），并按保留日志天数（90~720 天）清理超过天数的旧备份。
- **保留天数策略跨进程热同步**：日志固定每天 00:00 按天轮转，API 启动及每次保存“日志和备份”设置时，把运行期保留日志天数原子写入 `logs/.state/.log_rotation_policy.json`；所有进程的共享写入器在轮转清理旧备份时读取该策略（按文件 `mtime` 检测变化自动切换），文件缺失或损坏时回退默认 90 天。API、watchdog、文件服务器、RADIUS、Celery Worker / Beat、`frontend.log` 与 `network/deploy.log` 均无需重启即应用最新保留天数；Docker 各容器通过共享 `./logs` 读取同一策略文件。旧 `logs/backend/`、`logs/frontend/`、`logs/server.log/` 目录不再生成新文件（旧轮转备份仍可被清理任务回收）。
- **本地看门狗管道捕获与去重**：本地看门狗把子进程 `stdout / stderr` 接到管道，由进程内共享写入器按服务头插写入 `logs/backend.log/<服务名>/<服务名>.log` 与 `logs/frontend.log/frontend.log`，并通过 `NETAUTO_LOG_SERVICE` 注入服务名、通过 `NETAUTO_LOG_STDOUT_CAPTURED=1` 告知 Python 子进程只保留控制台流日志、不添加服务文件处理器（不直接打开日志文件），Uvicorn 日志也经管道统一落盘；Docker 容器或手动启动（未设置该变量）时保留控制台输出，并由各进程自动写入自己的服务日志文件（API 为 `logs/backend.log/api/api.log`）。Celery 心跳小时汇总在捕获模式下同样经控制台流管道写入 Worker 服务日志。
- **API 服务日志**：写入 `logs/backend.log/api/api.log`，含 Uvicorn 启动、运行与访问日志，统一带配置时区偏移的本地时间戳（如 `2027-01-02 19:37:56,123+08:00`）。`uvicorn.access` 中 `GET /health` 记录被汇总过滤，由后台线程每小时通过 `app.health_access` 输出一条汇总：`[最近 1 小时] 探测 N 次，正常 X 次，异常 Y 次；异常时间：...`（正常指 HTTP 200，无请求周期不输出），汇总随 API 服务日志落入 `logs/backend.log/api/api.log`，其他接口访问日志保持原样。
- **Celery Beat 心跳日志与状态**：`beat.heartbeat` 每 10 秒投递 / 接收的 INFO 逐条日志被过滤（WARNING 及以上仍实时输出，不影响其他任务日志）；执行结果在 Worker 进程的 `record_celery_beat_heartbeat()` 累计，每小时由后台线程通过 `app.celery_heartbeat` 输出汇总：`[最近 1 小时] 探测 N 次，正常 X 次，异常 Y 次；异常时间：...`，独立写入 `logs/backend.log/celery-worker/celery-worker.log`，不受 Celery 接管 root 日志器影响；Celery Beat 自身日志写入 `logs/backend.log/celery-beat/celery-beat.log`。该 Redis 链路心跳（Beat 投递 → Broker → Worker 消费执行 → 写 Redis 键 `netauto:celery:beat:heartbeat`，TTL 30 秒 → API 查询键存在）供系统信息页判断整条 Beat 心跳链路是否存活：任一链路环节异常最终都会使页面 Celery Beat 显示“未检测到心跳”，但悬停标签可通过 `beat_detail` 区分是键缺失 / 过期还是 Redis 读取失败，并了解整条链路可能故障点（详情中的最近心跳时间带时区偏移）；Beat 调度循环本身是否卡死由应用内自愈判断（超过 `SELF_HEAL_TIMEOUT_SECONDS` 无推进时退出码 75 主动退出交由看门狗 / Docker 拉起）。
- **业务日志**：`network/deploy.log`，最新置顶，通过统一写入器固定每天 00:00 按天轮转（多进程锁 + 原子替换，备份文件 `deploy_<YYYY-MM-DD_HH-MM-SS>.log`）；系统日志页“业务日志”标签支持关键词搜索、告警级别筛选（全部 / 仅错误 / 仅信息）与分页，共 8 列：时间、级别、模块、操作人、设备、状态、命令、信息；新写入行时间带配置时区偏移，历史无偏移行按 `TIMEZONE` 解释后统一返回带偏移的 ISO 时间。
- **运行日志**：系统日志页“运行日志”标签（仅管理员可见）以只读方式转换展示 `logs/backend.log/<服务名>/<服务名>.log` 下 6 个后端服务（API 服务、文件服务器、RADIUS 服务器、Celery Worker、Celery Beat、看门狗）的**当前活跃日志**，不读取 `<服务名>_YYYY-MM-DD_HH-MM-SS.log` 轮转备份、不写数据库、不新增表字段、不复制日志文件，也不改变现有日志写入与轮转逻辑。仅保留智能关键事件：全部 WARNING / ERROR / CRITICAL 及多行异常堆栈合并展示；纳入服务启停、应用启动 / 关闭、运行模式切换与 Celery 恢复、看门狗启停 / 进程退出拉起 / 启动失败重试 / API 代码变更重启 / 手动重启 / 退避与窗口等待 / 稳定运行计数重置、任务失败 / 重试等关键 INFO（应用内自愈主动退出为 CRITICAL / ERROR 级别，始终保留）；过滤 HTTP 访问日志、正常健康检查 / Celery 心跳小时汇总、Celery 任务逐条 received / succeeded、Beat 逐条 Sending due task、普通调试与启动横幅等刷屏噪音。页面支持共用关键词搜索、服务筛选（全部 + 6 服务）、级别筛选（全部关键 / 警告 / 错误）、查询 / 重置 / 手动刷新与分页，接口返回的时间统一为配置时区带偏移的 ISO 8601（历史无偏移日志按 `TIMEZONE` 补全，排序按 UTC aware 时间）。表格列为时间、服务、级别、关键信息（多行堆栈保留换行并在单元格内滚动查看，单条超长截断）。后端 `GET /api/system/runtime-logs`（仅管理员）按文件 `mtime` / 大小做内存缓存，文件未变化不重复解析；运行日志不做 SSE 自动刷新，由用户手动刷新，避免无关事件覆盖当前查看内容。运行日志的监控口径：本地看门狗仅负责启动阶段就绪等待与“进程退出 → 拉起”，不做运行期健康探测；应用内自愈在主循环超过阈值（默认 300 秒）无有效推进后记录严重日志并以退出码 75 主动退出，随后由看门狗或 Docker 重新拉起；前端 Vite 与 Docker Nginx 无应用内自愈，仅依赖进程退出后拉起。
- **系统日志**：记录平台操作审计（含 Web 登录成功 / 失败结果、账号、原因与来源 IP），统一写入 `system.log/system_logs.log`，最新记录置顶。列表接口只读取文件尾部窗口（默认最多 4MB / 20000 行）并按 mtime/size 缓存，响应携带 `truncated` 标识是否被截断；报表中心统计通过流式遍历完整日志文件，不受该窗口限制。列表接口新增可选 `actions` 查询参数（逗号分隔动作码白名单），白名单过滤发生在分页前；系统日志页固定传入 `SYSTEM_LOG_WHITELIST`，不再由前端二次过滤，保证 `total` 与当前页列表口径一致；接口返回前将时间规范为带 `+00:00` 的 ISO 字符串（历史无时区记录按 UTC 解释）并按 aware 时间倒序。
- **任务日志**：统一归档到 `task/<任务类型>/<执行时间>/...`（精确到秒，使用系统配置时区）：批量下发 `task/batch_deploy/<时间>/task_<id>/target_<id>.log`（同一任务所有目标共用开始时间目录），业务工单下发 `task/network_deploy/<时间>/task_<id>/target_<id>.log`，信息采集 `task/collector/<时间>/collector_<id>/run_<id>.log`；数据库只存 `log_path`，前端详情按需读取。单设备下发日志、单次采集日志均可直接下载；任务日志行前缀与采集日志“开始时间”带配置时区偏移。
- **清理**：所有类型日志统一按“保留日志天数”（默认 90 天，范围 90~720 天）清理：启动时一次、运行期间每小时一次，Celery Beat 投递 `logs.cleanup` 任务；运行日志按文件修改时间删除超过天数的轮转备份（`backend.log/<服务名>/<服务名>_*.log`、`frontend.log/frontend_*.log`、`network/deploy_*.log`，并兼容清理旧目录 `backend/app_*.log`、`frontend/frontend_*.log`），始终保留当前活跃文件；`task/`、`system.log/` 及旧版 `tasks/`、`collectors/` 目录同样按文件修改时间清理超期文件（系统日志活跃文件 `system_logs.log` 始终保留），任务日志删除后同步清理 `task/` 下已空的任务类型 / 时间 / 任务目录。清理时会删除 `logs/.state/locks/` 中没有对应目标日志的孤儿锁（宽限 5 分钟内、仍被进程占用或对应日志仍存在的锁不会删除）。
- **性能**：系统日志列表按文件 `mtime` / 大小缓存读取与 JSON 解析，运行日志按各服务活跃日志文件 `mtime` / 大小缓存关键事件解析结果，文件未变化不重复解析；模板、采集模板、定时任务、配置检查规则等列表预加载关联数据避免 N+1 查询。
- Docker Compose 为 `api`、`servers`、`worker`、`beat` 共享宿主机 `./logs`（容器内 `/app/logs`），保证写入与页面下载一致；各容器通过 `NETAUTO_LOG_SERVICE` 或启动参数写入自己的服务日志文件。

---

## 8. 安全与可靠性

- **凭据加密**：设备账号 / 密码 / 特权密码、业务网络设备密码、文件传输密码、AD 绑定密码、FTP 密码、RADIUS 共享密钥、通知渠道密钥等均用 `CREDENTIAL_KEY` 做 Fernet 对称加密存储；接口不回显密码明文（仅文件服务器 FTP 密码（默认 `ftp`）与 AD 绑定密码按接口设计供管理员页面掩码 + 按住眼睛查看，编辑留空保持原值）。全站密码输入框统一使用原生 `type="password"` 语义（浏览器原生掩码、兼容密码管理器与自动填充，且不显示查看按钮）；仅文件服务器 FTP 密码与 AD 绑定密码按设计保留「按住眼睛临时查看」交互。
- **密码与令牌**：密码 PBKDF2-SHA256（260,000 次迭代）哈希；校验历史哈希迭代次数限制在 10,000~2,000,000。内置密码策略固定为至少 8 位且至少包含大写字母、小写字母、数字、特殊符号中的 3 种字符类型（前后端一致，不提供系统设置项）。修改 / 管理员改密 / 脚本重置递增 `token_version`，旧 Access Token 立即失效；账号禁用 / 删除后旧 Token 失效。
- **登录保持与自动续期**：Access Token 为默认 15 分钟有效的短效 JWT（`type=access`，通过 `Authorization: Bearer` 携带）；Refresh Token 为不透明随机串，仅通过 `HttpOnly`、`SameSite=lax`、`Path=/api/auth` 的 Cookie `netauto_refresh_token` 下发（`Secure` 由 `AUTH_COOKIE_SECURE` 控制，默认 `auto`），响应 JSON 与 `localStorage` 均不保存 Refresh Token 原文，数据库仅存 SHA-256 哈希。每次刷新轮换令牌并滑动顺延「登录保持时长」（系统设置 `timeout.login_idle_hours`，默认 12 小时，范围 1~168；连续超过该时长无活动则失效）；同一会话族 `family_id` 在宽限窗口（30 秒）外的旧令牌重放会撤销整组会话并记录告警。窗口内并发刷新返回 409 并附带 `Retry-After`（剩余宽限秒数），不清理共享 Cookie；前端使用 Web Locks 串行化同源多标签页刷新、401 单飞刷新并重放原请求，刷新请求采用 `fetch(..., { keepalive: true })` 避免页面刷新中断响应丢失新 Cookie；遇到 409 在宽限窗口内轮询共享 Cookie / 对端标签页广播的新令牌，窗口结束后再探测一次，若仍冲突则按会话失效统一清理登录态回登录页，不把 409 当普通临时错误长期挂起。后端刷新失败返回 401 时通过异常响应头真正下发删除旧 Refresh Cookie 的 `Set-Cookie`，避免失效 Cookie 被反复携带重试。改密 / 管理员重置密码 / 禁用或删除用户 / LDAP 同步禁用或删除时撤销该用户 Refresh 会话；改密后当前浏览器重新签发会话，其他设备需重新登录；退出登录撤销当前会话并清除 Cookie。前端仅在页面可见且最近有用户操作时通过 30 秒心跳提前续期，应用启动 / 页面刷新由路由守卫等待单次 Cookie 恢复与 `fetchMe` 结果并统一处理重定向，不在守卫期间发起未等待的后台刷新，避免双重导航与 `redirect` 参数丢失。
- **前端路由访问控制**：未登录（本地无有效 Access Token 且无法通过 HttpOnly Refresh Cookie 静默恢复）时，访问除登录页外的任意路径（含旧路径、不存在路径、尾斜杠写法）统一重定向到 `/login` 并携带 `redirect` 保留原地址；登录成功后先由路由守卫按目标路由的 `meta.roles` 判断角色是否可访问，无权访问已有页面时提示“当前账号无权访问该页面”并回到当前角色默认首页；已登录访问不存在路径（含旧路径）时直接展示 `NotFound.vue` 404 页面，可点击按钮返回当前角色首页，不再弹出错误提示并强制跳回首页；无权页面不会提前触发布局同步等加载逻辑。已登录访问登录页直接回到对应角色默认首页。登录页仅接受站内跳转路径，过滤外链、登录页自身与反斜杠等非法地址。后端接口仍按角色独立校验并返回 403。
- **强制改密**：初始管理员 `admin` 首次创建时生成高强度随机一次性口令（24 位、含大写字母 / 小写字母 / 数字 / 特殊符号），仅本次启动日志 / 控制台输出一次，`must_change_password=True`，无论生产还是非生产环境首次登录都必须改密；后端在 `get_current_user` 统一强制校验并拦截 SSE 实时连接，待改密期间仅放行 `/api/auth/me`、`/api/auth/change-password`、`/api/auth/logout`、`/api/auth/refresh`，其余业务接口一律返回 403（前端弹窗仅作提示）；新增 / 编辑本地用户弹窗提供“首次登录改密”开关（对应 `must_change_password`，新增默认开启，编辑回显当前状态）：管理员编辑并填写新密码且未显式关闭开关时仍标记待改密并递增 `token_version`，显式开关值优先；`reset_admin_password.py` 清除 `must_change_password` 并递增 `token_version`（登录后不再强制改密）。AD 同步用户不触发强制改密弹窗。
- **传输作业授权**：`/api/config/transfers` 全部接口（列表、详情、创建、编辑、删除、下载）在各自路由上统一使用 `require_admin` 后端校验，不依赖父路由挂载；所有管理员共享全部传输作业与下载权限，`created_by` 仅用于审计记录。
- **沙箱与模板**：Jinja2 使用 `SandboxedEnvironment` + `StrictUndefined`，避免任意代码执行和未定义变量静默错误。
- **设备操作防护**：每台设备操作前获取设备级互斥锁（见 4.3），并发上限 1~32，单进程全局 64 并发槽位；批量下发可选下发前自动备份 + 失败即停，**平台不提供自动回滚**，需回滚时通过配置比对后重新下发。高危命令检查为内置固定行为：设备执行命令与批量下发在提交前始终由后端扫描高危命令、前端二次确认，确认后后端按确认结果记录审计（不提供系统设置开关）。
- **审计**：设备、模板、批量下发、备份、配置下载、系统设置、用户、AD 同步、RADIUS、业务工单、通知、报表、配置检查等均写系统日志；业务下发写业务日志；Web 登录成功 / 失败写系统日志（`login` / `user`，含结果、原因、来源 IP）；执行记录（批量下发、采集、传输、备份、定时运行等）仅管理员可见并记录创建人（传输作业创建人仅用于审计，所有管理员共享全部作业）。
- **来源 IP**：默认取直连地址，仅直连命中 `TRUSTED_PROXIES`（IP / CIDR / 主机名）时采信 `X-Forwarded-For`，从右向左跳过受信任代理取最右侧客户端地址；`frontend/nginx.conf` 以 `$remote_addr` 覆盖式写入 `X-Forwarded-For` 防止客户端伪造；后端容器关闭 Uvicorn 代理头信任（`--no-proxy-headers`），统一由应用层解析来源 IP 与 HTTPS 协议。IP / CIDR 字面量优先匹配；主机名解析在后台守护线程执行，请求线程最多等待 200 毫秒，DNS 慢或解析失败时安全按未命中处理，不会阻塞登录 / 刷新等认证请求；正 / 负缓存 TTL 均从解析完成时刻起算。
- **前端安全响应头**：`frontend/nginx.conf` 为静态页与 `/api` 代理响应统一添加 `Content-Security-Policy`（默认仅同源；`style-src` 保留 `'unsafe-inline'` 以兼容 Vue / Element Plus 运行时内联样式；禁用对象嵌入并限制 `base-uri` / `frame-ancestors` / `form-action`）与 `Strict-Transport-Security`（HTTPS 访问时浏览器缓存一年，含子域；纯 HTTP 内网访问时浏览器忽略该头），并继续保留 `X-Content-Type-Options`、`X-Frame-Options`、`Referrer-Policy`、`Permissions-Policy`。
- **生产加固**：启动校验默认密钥、CORS 与 Mock；初始管理员使用随机一次性口令并强制首次改密；`SECRET_KEY` / `CREDENTIAL_KEY` / `POSTGRES_PASSWORD` 使用强随机值，`CORS_ORIGINS` 限定来源；`docker-compose.yml` 限制访问权限；FTP/TFTP 仅在受控内网开放；RADIUS UDP 仅可信网络开放并为不同 NAS 配置独立密钥。
- **可靠性机制**：任务记录心跳与僵尸回收（见 4.4）；Celery 统一任务模式降级 / 恢复与设备锁域隔离；日志多进程锁 + 原子替换；应用内自愈（API / Celery Worker / Beat / 文件服务器 / RADIUS 主循环超过阈值无推进时以退出码 75 主动退出，休眠恢复重置时间戳；前端 Vite 与 Docker Nginx 无应用内自愈）；本地服务看门狗只按进程退出逐服务后台拉起（每服务 1 小时最多 2 次，满额等待窗口释放后继续重试；指数退避 3s→10s→30s→1min→2min→5min，稳定运行 10 分钟重置退避、24 小时清空窗口计数；启动阶段一次性等待 API `/health`，运行期不做健康探测；API 代码变更防抖重启）；Docker 容器异常退出由 `restart: unless-stopped` 自动拉起；`GET /health` 只检查 API 自身，不因数据库 / Redis 抖动触发整套停机。

---

## 9. 主要 API

API 以 `/api` 为前缀，按菜单分组：设备管理 `/api/automation/*`，配置管理 `/api/config/*`，用户管理 `/api/users/*`，系统管理 `/api/system/*`，业务工单 `/api/network/*`，服务器管理 `/api/server-manage/*`，外部通知 `/api/notifications/*`，报表中心 `/api/reports/*`，认证与仪表盘 `/api/auth/*`、`/api/dashboard/*`。旧版路径（如 `/api/aaa/*`、`/api/server-config/*`）已移除并返回 404。完整 OpenAPI 见 `/api/docs`，主要接口如下：

| 分组 | 代表接口 |
| --- | --- |
| 认证 | `POST /api/auth/login`（下发 HttpOnly Refresh Cookie）、`POST /api/auth/refresh`（轮换 Refresh Cookie 并换发 Access Token）、`POST /api/auth/logout`（撤销会话并清除 Cookie）、`GET /api/auth/me`、`PUT /api/auth/profile`、`POST /api/auth/change-password`（撤销全部会话并为当前浏览器重签） |
| 设备管理 | `GET/POST /api/automation/devices`、`POST .../batch-update`、`POST .../batch-delete`、`GET .../options`、`GET .../ids`、`GET .../export?mode=merge|region`、`GET .../import-template`、`POST .../import`、`POST .../danger-check`、`POST .../{id}/exec`、`GET .../{id}/config`、`POST .../{id}/backup`；备份 `GET /api/automation/backups`、`GET /api/automation/backups/diff`、`GET /api/automation/backups/{id}/download` |
| 配置生成 | `GET/POST /api/config/templates`、`PUT .../{id}`、`POST .../{id}/render` |
| 批量下发 | `POST /api/config/batch-deploy`、`POST .../check`、`GET /api/config/batch-deploy`、`GET/PUT/DELETE .../{id}`、`GET .../{id}/targets/{target_id}/log` |
| 文件传输 | `GET/POST /api/config/transfers`、`GET/PUT/DELETE .../{id}`、`GET .../{id}/targets/{target_id}/download` |
| 信息采集 | `GET/POST /api/config/collectors`、`PUT/DELETE .../{id}`、`POST .../validate-textfsm`、`GET/PUT .../header-mapping`、`POST/GET .../tasks`、`GET/PUT/DELETE .../tasks/{id}`、`GET .../tasks/{id}/export` |
| 配置检查 | `GET/POST /api/config/config-check/rules`、`GET/PUT/DELETE .../rules/{id}`、`POST/GET .../runs`、`GET/PUT/DELETE .../runs/{id}` |
| 用户管理 | `GET/POST /api/users/local`、`PUT/DELETE .../local/{id}`、`GET /api/users/sync`、`GET/PUT .../sync/config`、`GET .../sync/browse`、`POST .../sync/run`、`POST .../sync/batch-update`、`POST .../sync/batch-delete` |
| 系统管理 | `GET/POST /api/system/scheduled-tasks`、`PUT/DELETE .../{id}`、`POST .../{id}/run`、`GET .../{id}/runs`、`POST /api/system/scheduled-tasks/discover-policies/preview`（自动发现策略匹配测试）；`GET/PUT /api/system/settings`、`GET .../public`、`GET .../system-info`、`POST .../restart-services`（提交重启 Web 与 API 请求，仅本地看门狗模式）、`GET/PUT .../layout-defaults`、`GET /api/system/log-files/info`、`GET /api/system/logs`、`GET /api/system/runtime-logs`（只读转换展示 `backend.log` 6 个服务当前活跃日志的关键信息） |
| 文件服务器 | `GET/PUT /api/server-manage/file-server/config`、`GET .../status` |
| RADIUS | `GET/PUT .../radius/builtin-config`、`GET .../radius/runtime-status`、`GET/PUT .../radius/failover-config`、`GET/POST .../radius/external-servers`、`PUT/DELETE .../external-servers/{id}`、`POST .../external-servers/{id}/probe`、`GET/POST .../radius/nas-clients`、`PUT/DELETE .../nas-clients/{id}`、`POST .../radius/auth-test`（支持 `test_mode=simulate|udp`）、`GET/POST .../radius/policies`、`PUT/DELETE .../policies/{id}`、`GET .../radius/sessions`、`GET .../radius/audit-logs` |
| 业务工单 | `GET/POST /api/network/devices`（及 `{id}` 更新删除、`locations`、`wifi-names`、`business-types`）、`GET/POST .../dhcp-servers`（及 `campuses`、`business-types`）、`GET/POST .../command-templates`、`GET/POST .../mac-whitelist|ip-binding|international`、`GET .../{module}/pending-approval`、`POST .../{module}/{id}/approve`、`GET .../{module}/deploy-preview/{id}`（可选 `?action=undo` 预览撤销命令）、`POST .../deploy|undo/{id}`（提交后台任务并返回 `task_id` / 任务快照；下发失败重试由再次 `deploy` 仅克隆最近任务失败目标完成）、`PUT/DELETE .../{module}/{id}`（删除前校验撤销状态）、`POST .../batch-delete`（含未完成撤销工单整批拒绝）、`POST .../ip-binding/resolve-scope`、`GET .../stats|business-logs`（仪表盘汇总 `/api/dashboard/summary` 内联 `my_requests` 与 `pending_tasks`）、`GET /api/network/deploy-tasks/{task_id}`（轮询下发任务 / 目标结果）、`POST .../import/{kind}`、`GET .../export/{kind}` |
| 通知与报表 | `GET/POST /api/notifications/channels`、`PUT/DELETE .../{id}`、`POST .../{id}/send`、`GET .../logs`；`GET/POST /api/reports`、`GET/DELETE /api/reports/{id}`、`GET /api/reports/{id}/export` |
| 实时推送 | `GET /api/realtime/events`（SSE，`Authorization: Bearer`，支持 `topics` 过滤，心跳携带 `server_time`） |
| 仪表盘 | `GET /api/dashboard/summary` |

---

## 10. 大规模部署、已知限制与 FAQ

### 10.1 面向 500~5000 台设备的部署建议

1. **PostgreSQL + 多 Celery Worker**：按机房 / 厂商拆队列，按设备性能调整 worker 并发；注意每个进程各自 64 全局并发槽位与任务并发 1~32 的限制，大批量任务拆分执行。
2. **Redis 设备锁**保证跨 Worker 互斥；Redis 不可达时统一任务模式降级为 `degraded_local`，宽限期结束后设备锁降级为进程内锁，此期间只能运行单个 API 实例，Redis 恢复后再扩容 API。
3. **连接与超时**：通过系统设置控制超时；`RUNTIME_MODE=celery` 下合理配置 Worker 与 Beat 心跳监控，观察系统设置“系统信息”面板中的运行状态。
4. **存储与可观测性**：备份记录（配置对比用）可改存对象存储；采集原始输出已落文件；日志集中采集，链路接入 Prometheus / 监控告警。
5. **实时推送与代理**：多 API Worker / Celery / 独立服务部署时保持 `REALTIME_REDIS_ENABLED=true` 并确保各进程使用同一 Redis；反向代理为 `/api/realtime/events` 关闭响应缓冲并设置足够长的读取超时（参考 `frontend/nginx.conf`），网关空闲超时建议不小于 60 秒以兼容 10 秒心跳。
6. **高可用与迁移**：API 与 Worker 无状态化，数据库主从、Redis Sentinel / Cluster；当前自动建表（`create_all`），生产建议引入 Alembic 迁移。

### 10.2 已知限制

- 文件传输暂不支持目录级上传；配置类操作依赖 SSH / Telnet CLI，不含 NETCONF / RESTCONF 配置驱动（自动发现支持 SNMP）。
- 不提供基于厂商 `configure replace` / candidate config 的精确 diff 与原子回滚；批量下发失败时需人工通过备份对比后重新下发。
- 配置模板不支持 CSV / Excel 批量变量与按设备差异化变量；批量下发暂无标签目标选择与逐行 SSE 实时日志（列表与详情进度仍通过 SSE 自动刷新）。
- RADIUS 审计不含 TACACS+ 逐命令审计；配置检查无导出功能；配置模板保存不保留历史版本。
- 数据库迁移依赖启动自动建表 / 兼容处理，未使用 Alembic；SQLite 删除历史记录后文件不会自动缩小（需手动 `VACUUM`）。

### 10.3 常见问题（FAQ）

- **Q1：启动脚本提示未找到 `.env.example` / 无法启动？**
  当前仓库根目录确实缺少 `.env.example`，脚本只警告不中止。请手工在根目录创建 `.env`，至少填写 `SECRET_KEY`、`CREDENTIAL_KEY`（生产还需 `CORS_ORIGINS` 等）。
- **Q2：页面能打开但接口 401 / 403 或无法登录？**
  确认后端（默认 8000）已启动且前端代理正确；生产环境在 `CORS_ORIGINS` 配置实际前端地址；忘记管理员密码使用 `reset_admin_password.py`（会清除待改密标记并使旧 Token 失效）。
- **Q3：修改系统设置何时生效？**
  保存后运行参数立即生效（日志保留天数热同步，超时 / 并发等对新执行任务生效）；布局默认值由管理员访问 `/ui-save` 保存后，其他浏览器刷新 / 切页覆盖本地记录。
- **Q4：后台任务一直排队或未执行？**
  检查 `RUNTIME_MODE`：`eager` 模式由本地回退 runner（固定 8 worker + 有界队列 128）与本地调度线程执行，不依赖 Redis；`celery` 模式需 Redis、Worker、Beat 正常，异常时自动回退本地 runner 与本地调度，能力不受影响但吞吐较低。系统设置“系统信息”面板可查看运行模式（配置值 `runtime_mode`）、任务模式（实际运行状态 `task_mode`）、本地待处理任务与调度线程状态。
- **Q5：批量下发后能否自动回滚？**
  平台不提供自动回滚，仅提供“失败即停”“下发前自动备份”与设备级互斥锁；需回滚时通过配置比对找出差异后重新下发。
- **Q6：上传 / 下载中转文件占满磁盘？**
  在“定时任务”中新建并启用“传输文件清理”并设置保留天数（默认 3 天）；未创建时不会自动清理。历史任务记录过多时使用“历史任务记录清理”。
- **Q7：设备无法连接或命令超时？**
  在“系统设置 → 超时设置”调整 SSH / Telnet 连接超时、命令超时、文件传输超时；检查设备管理中的协议、端口、账号密码、特权密码及网络 / 防火墙。
- **Q8：采集模板保存失败？**
  检查每个已填写厂商的采集命令与 TextFSM 均非空且 TextFSM 语法正确（Value 定义、Start 状态、至少一条规则）；错误会内联提示。
- **Q9：配置检查来源为实时抓取却显示备份结果？**
  实时抓取设备失败时自动回退最近备份，并在结果中标注实际来源与回退原因。
- **Q10：文件服务器保存后未生效或 FTP 无法登录？**
  确认独立文件服务器进程在线（页面显示运行状态与心跳）；FTP 默认账号密码为 `ftp/ftp`，账号与密码不能为空（建议首次使用后修改）；修改端口 / 被动端口后同步防火墙 / Docker 映射。
- **Q11：RADIUS 认证失败但账号密码正确？**
  依次检查内置 RADIUS 是否启用、NAS 客户端 / 全局默认共享密钥是否与交换机一致、认证模式是否与预期一致（仅本地用户 / 仅 AD 域 / 本地优先 / AD 优先）、授权策略是否有更高优先级拒绝规则；可用“认证测试”模拟定位。
- **Q12：为什么审批人配置看不到管理员？**
  审批人下拉仅列出 `approver` 账号，`admin` 不显示但始终可审批；留空表示全部 `approver` 可审批。
- **Q13：修改密码后其他页面提示登录失效？**
  安全设计：改密后 `token_version` 递增使旧 Access Token 立即失效，并撤销该账号所有 Refresh 会话，其他设备需重新登录；当前浏览器会重新签发新的 Access Token 与 Refresh Cookie，无需重新登录。
- **Q14：为什么同步用户无法修改密码或资料？**
  AD 同步账号的资料与密码以 AD 域为准，平台只读，需在 AD 域修改；平台不允许其改密且不触发强制改密弹窗。
- **Q15：初始管理员登录后为什么被要求改密？**
  初始管理员首次创建时随机生成一次性口令并仅输出一次到启动日志 / 控制台，首次登录必须改密；待改密期间后端仅放行本人信息与改密接口，其余业务接口与 SSE 实时连接均返回 403；通过 `reset_admin_password.py` 重置后会清除待改密标记。AD 同步用户不受影响。
- **Q16：登录保持时长如何计算，为什么一段时间没操作又要重新登录？**
  在「系统设置 → 超时设置 → 登录保持时长（小时）」配置（键 `timeout.login_idle_hours`，默认 12，范围 1~168）。登录后在时长内打开页面、切回标签页或有操作，前端会通过 `/api/auth/refresh` 轮换 Refresh Cookie 并重新顺延；连续超过该时长无任何活动则 Refresh Cookie 过期，需要重新登录。页面刷新（F5）时由路由守卫等待单次 Cookie 恢复与用户信息校验：Access Token 过期会先尝试刷新并重放原请求，成功则保留当前地址；Cookie 已失效时后端返回 401 并清除旧 Cookie，前端只执行一次导航回登录页并保留 `redirect` 参数。多标签页并发刷新由 Web Locks 串行化并由 BroadcastChannel / localStorage 同步新令牌，后端 30 秒宽限窗口内的 409 通过 `Retry-After` 控制轮询等待；窗口结束仍冲突则统一失效退出，不会出现页面刷新无效或需要反复刷新多次的情况。
- **Q17：页面没有实时刷新 / 实时连接断开怎么办？**
  确认已登录且浏览器网络面板中 `/api/realtime/events` 返回 `200 text/event-stream`；若经 Nginx 等反向代理，请确认已对 SSE 路径关闭缓冲并延长读取超时（参考 `frontend/nginx.conf`）。多 API 实例或 Celery Worker 产生的变更需通过 Redis 广播，请保持 `REALTIME_REDIS_ENABLED=true` 且各进程 `REDIS_URL` 指向同一实例；单机无 Redis 可设 `REALTIME_REDIS_ENABLED=false`，本进程任务事件仍会推送但跨进程事件不会到达。连接断开后前端会自动指数退避重连并在重连后重同步当前页数据，Access Token 到期时自动刷新令牌后重连。

---

## 11. 开发约定

- 所有接口以 `/api` 为前缀，错误统一返回 `{ "detail": "..." }`。
- 新增业务逻辑优先放 `app/services`，路由层只做参数校验、权限控制与审计；耗时任务必须通过后台派发（Celery 或本地回退 runner），不要在请求线程串行等待。
- 所有并发输入统一限制 1~32 并共享进程内 64 全局并发槽位；新增并发业务需沿用设备锁。
- 新增厂商驱动后把元数据补进 `app/drivers/registry.py` 的 `VENDORS`，并同步更新本 README 与说明书。
- 新增 / 修改系统设置项时在 `settings_service.py` 定义默认值、范围与校验，并同步更新 README、说明书与前端展示。
- 前端布局、菜单、表格列宽与分页交互保持统一（复用现有组件与样式）；UI 名称变更须同步数据库、后端、API、路由与文档。
- 前端 UI 统一采用「单卡一体化 · 现代浅色工作台」风格：全局设计变量（`--na-*`）与公共页面骨架（`.workbench-page` / `.wb-panel` / `.wb-toolbar` / `.wb-filters` / `.wb-actions` / `.wb-table-wrap` / `.wb-footer` / `.wb-body` 及面板内标签页适配样式）集中定义在 `frontend/src/styles.css`，纵向间距紧凑、横向留白放松；列表页统一按「工具栏筛选与操作 → 带边框且支持拖拽列宽的表格 → 底部统计与分页」组织，标签页页面在统一面板内按页签组织工具栏、表格与底栏，表单/看板页在统一面板内提供可滚动内容区（`.wb-body`），弹窗/抽屉作为面板兄弟节点保留。所有表头、工具栏、输入框、弹窗头部/底栏与按钮圆角统一走全局变量；搜索框由 `SearchInput` 按占位文案自适应宽度（150~300px），筛选下拉统一由 `FilterSelect` 按占位文案、全部选项与当前选中值自适应宽度（110~260px）并保持切换宽度稳定；工具栏在 1440 / 1280 / 1024px 断点逐级收紧搜索框上限、间距与按钮内边距，搜索框允许弹性收缩、筛选下拉保持自适应宽度，窄屏再按 768px 规则换行堆叠；工具栏中导入、导出等辅助操作统一使用默认按钮样式，主要操作使用主色按钮，删除等破坏性操作保留危险色，行操作按钮使用 flex gap 紧凑排列；表格列宽按内容收紧、单元格左右间距 12~14px（宽表密集页面收紧到 8px），地址等关键列禁止折行、超长内容以省略号 + 悬停提示展示，1440 默认视口下主表列宽总和控制在容器宽度内完整展示，窄屏通过表格外层横向滚动避免列被压缩成竖排折行。行操作容器统一复用全局 `.row-actions`（修饰类 `--center` / `--dense` / `--compact`），各页面不再重复定义本地样式；列表页日期 / JSON / 文件大小展示统一复用 `utils/format.ts`，分页页面统一复用 `components/PaginationBar.vue` 与 `composables/useListPagination.ts` / `useLocalPagination.ts`（服务端分页用 `useListPagination`，前端切片分页用 `useLocalPagination`；全站统一每页条数选项 50/100/200/500（默认 50），不再区分预设，容器使用 `footer` / `plain` / `dialog` 变体并分别固定在页面 / 弹窗 / 抽屉最底部一行（弹窗 `.pagination-dialog` 与抽屉 `.pagination-drawer` 内表格占满剩余高度并内部滚动，分页栏 `flex-shrink: 0`），禁止再手写 `el-pagination` 模板、零散分页样式与 `readPageSize/savePageSize` 调用）；`PersistentTable` 全局统一开启表头列宽拖拽（Element Plus 仅 `border=true` 时支持拖拽，因此各 `el-table` 统一显示列边框、无斑马纹，高度保持不变），拖拽后的列宽按「路由 + 列结构」保存在浏览器 `localStorage`，同一浏览器同一域名下刷新或重新进入后恢复，清理站点数据后回到默认列宽；在同一路由挂载多张表时按实例序号隔离列宽缓存键，首个实例保留原键兼容既有本地列宽数据；移动端（小于 1024px）侧栏收起为抽屉式菜单，支持打开后自动聚焦、点击遮罩或按 Esc 关闭并将焦点归还菜单按钮，菜单按钮提供 `aria-label` / `aria-controls` / `aria-expanded`。公共表格组件 `frontend/src/components/PersistentTable.vue` 的列宽归一化逻辑同步做了保护：容器宽度小于已保存 / 声明列宽时，先按比例回收宽屏保存的「超出模板基准宽度」的额外列宽（不低于模板声明基准），仍超出时保留各列基准宽度并由表格自身横向滚动承载，不再把所有列（含日期、操作列）强行压到 40px 造成竖排折行；宽表（仪表盘工单、定时任务、文件传输、报表中心、设备管理、业务工单申请 / 审批、RADIUS 外部服务器 / 授权策略等）操作列固定在右侧，横向滚动时仍可直接操作。仪表盘两张工单卡片在 1200~1919px 上下整行展示、≥1920px 并排；表单较长规则说明从占位符移到下方提示（`.form-tip`），列表空态统一使用 `el-empty`；系统设置运行环境的路径 / 磁盘信息在运行环境表下方以单行四列描述表展示并单行省略 + 悬停标题，业务工单设置分组按“审批设置 / 下发前确认 / 审批人 / 其他设置”子分组两列卡片展示，输入 / 下拉类控件的说明文字内置为框内占位提示，随 `wb-body` 整体纵向滚动；RADIUS 弹窗的认证 / 计费端口与会话 / 空闲超时拆为独立两行；`main.ts` 在安装 Element Plus 时跳过内置 `ElTable` 注册后再注册 `PersistentTable`，消除重复注册控制台警告。该风格已覆盖全部菜单页面：仪表盘、设备管理、配置管理（配置生成 / 批量下发 / 文件传输 / 信息采集 / 配置检查）、业务工单（设备清单 / 命令模板 / 工单申请 / 工单审批）、用户管理（本地用户 / 同步用户）、服务器管理（RADIUS 服务器 / 文件服务器）、外部通知与报表中心，以及系统管理 3 页（系统设置 / 定时任务 / 系统日志）；系统设置采用 `wb-body` 承载系统信息与设置页签整体纵向滚动，定时任务采用工具栏 + 表格 + 底栏，系统日志按页签组织各自工具栏 / 表格 / 底栏。侧栏菜单保留原深色风格（`#1f2d3d` 背景 + `#409eff` 激活主色），顶栏、登录页与内容区为浅色现代工作台视觉；导航、权限、接口、字段、路由、SSE 与本地持久化 key 均未改变。
- 代码修改或删除须同步补充注释并更新 README 与 `NetAuto使用说明书.docx`。
- 后端新增服务端分页列表查询统一复用 `app/core/pagination.py` 的 `paginate(query, page, page_size)`，不要在新路由中重复书写 `offset((page - 1) * page_size).limit(page_size)`。
