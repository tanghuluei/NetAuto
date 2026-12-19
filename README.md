# NetAuto 网络自动化平台

面向网络设备的 Web 自动化平台：**设备资产管理（含设备自动发现）+ 配置生成 + 批量下发 + 文件传输 + 信息采集 + 配置检查 + 配置对比 + 定时任务 + 业务工单（MAC 白名单 / IP-MAC 绑定 / 国际网权限）+ 系统日志 / RBAC**。

当前采用 **前后端分离** 架构：

- 后端 FastAPI 只提供 `/api` 接口，不再托管前端静态文件。
- 开发环境由 Vite 提供页面和热更新。
- 生产环境由独立 Nginx 容器托管构建产物，并反向代理 `/api` 到后端。

平台不再自动生成演示数据，也不再内置“一键演示”流程。首次启动只创建初始管理员（账号 `admin`，初始密码 `admin123`），首次登录强制修改密码。Mock 驱动默认关闭，仅用于测试。

---

## 一、功能概览

| 模块 | 能力 |
| --- | --- |
| 设备资产 | 单台设备独立账号 / 密码 / 特权密码（Fernet 加密），设备区域 / 设备类型下拉选项由环境变量配置；SSH / Telnet 协议切换自动填入默认端口 22 / 23，按厂商、区域、类型筛选；设备管理支持勾选多台设备批量修改设备区域 / 设备类型 / 账号 / 密码 / 特权密码（留空项不修改）与批量删除；支持 Excel / CSV 导入（区域、类型必填并校验），导出支持合并导出与分区域打包导出（不再导出 CSV）；设备管理页直接展示设备表格（无标签栏）；定时任务「设备自动发现」扫描成功后直接把设备加入设备管理，自动加入的设备名称与型号可在编辑时修正 |
| 配置生成 | Jinja2 模板内容，自动识别变量（按首次出现顺序），渲染预览，复制渲染结果，保存时直接更新当前内容 |
| 批量下发 | 填写命令 / 配置内容后逐台逐行下发，单台 / 批量目标设备，设备模糊搜索与批量选择，新建 / 编辑弹窗配置并发数、失败即停与下发前自动备份，创建即执行，逐设备日志，高危命令提交前二次确认；列表操作统一为「详情 / 编辑 / 删除」，编辑保存后直接重新执行，不再提供取消 / 重试；详情表格分页并单行展开；列表进度条与详情进度均显示数字百分比 |
| 内嵌 FTP/TFTP 服务器 | 在「系统设置 → FTP/TFTP 服务器」标签页管理服务开关、共享根目录、FTP 端口 / 账号 / 密码 / 被动端口范围与 TFTP 端口；FTP/TFTP 共用根目录并支持上传、下载与覆盖，FTP 强制账号密码登录（禁止匿名、密码加密保存，页面默认以 * 掩码展示，按住眼睛图标查看明文、松开恢复掩码），TFTP 无认证但限制在共享根目录内；保存后立即启停，应用重启按保存状态自动恢复，页面展示运行状态与启动失败原因 |
| 文件传输 | 支持 FTP / SCP / SFTP / TFTP 上传与下载；浏览器选择本地文件，按「设备 × 文件」展示实时进度、数字百分比、文件大小与速率；切换协议自动填入默认端口（FTP 21 / SCP、SFTP 22 / TFTP 69），端口可自定义，可配置并发数；SFTP / SCP / FTP 可在新建 / 编辑传输时填写登录账号密码，留空则沿用设备管理中保存的账号密码；列表操作统一为「详情 / 编辑 / 删除」，编辑保存后直接重新执行，上传作业未重新选文件时沿用原文件，删除记录同时清理作业目录；传输完成后校验文件大小，大小不一致标记为「文件不完整」，失败原因不再为空；详情目标表支持分页；可在定时任务中通过 cron 表达式配置「传输文件清理」与保留天数（默认 3 天），定时清理服务端上传 / 下载中转文件；SFTP / SCP 使用独立 SSH 传输连接，锐捷 RGOS 的 `flash:/xxx` 自动转换为设备真实文件系统路径 |
| 信息采集 | 选择采集模板与目标设备后直接执行，采集记录进度条显示数字百分比；一个模板可按厂商维护不同命令 + TextFSM，采集时自动匹配设备厂商；新增「中英映射表」标签页，自动读取所有采集模板的 TextFSM 表头字段生成映射行（不显示表头行，英文表头右对齐并保留列宽拖拽调整），只需填写对应中文名称，用于采集结果展示与导出；列表操作统一为「详情 / 编辑 / 删除」并额外保留「Excel」，编辑保存后直接重新执行，结果仅支持导出 Excel；详情结果表支持分页与单行展开；删除采集模板仅删除模板及厂商配置并保留历史采集结果，删除采集记录时才一并删除关联采集结果 |
| 配置检查 | 列表操作统一为「详情 / 编辑 / 删除」，编辑保存后直接重新执行；详情结果表支持分页与单行展开；自定义检查规则，支持「整份配置」与「配置块」两种检查类型；配置块按起始 / 结尾条件（包含或正则，逐行匹配）提取多个配置块（块内容含起止行），每个配置块按分支判断逐块检查：每个分支由一条判断条件和多条检查项（支持组合表达式）组成，块内命中任意一个分支即视为正常，可定位具体哪个接口未通过分支及缺少哪些配置；整份配置的步骤与配置块分支检查项均支持用序号表达式自定义「且 / 或 / 非」组合（如 1 and (2 or 3)，留空默认全部且），每项可选「包含」或「正则」；配置可实时抓取或取最近备份，读取失败自动回退到另一来源并标注回退原因，保存执行历史与逐块 / 逐分支 / 逐项命中明细 |
| 配置对比 | 手动 / 下发前 / 定时备份，SHA256 变更标记，任意两份备份对比，Beyond Compare 风格并排差异，单份下载 |
| 定时任务 | 自动备份、自动巡检（可多选采集模板）、自动保存（厂商保存命令）、传输文件清理（可配置保留天数）、设备自动发现（按 IP / 网段 / 范围，通过 SSH / Telnet 登录、SNMP v2c 团体名扫描，或 SNMP + CLI 混合模式（优先 SNMP，失败后回退 SSH，再失败回退 Telnet），扫描成功后直接把设备加入设备管理，并发数放在端口后面（与协议 / 端口同一行），纯 SNMP 的团体名与设备管理登录协议 / 登录端口在同一组三列布局中展示，SNMP + CLI 的团体名与 SSH / Telnet 端口在同一组三列布局中展示（不再单独选择登录协议 / 登录端口），账号 / 密码 / 特权密码保持同一行，默认 32、最大 64），统一使用 cron 表达式配置周期，支持多设备目标，定时执行、手动执行和运行记录（运行记录结果列显示完成百分比，支持展开查看消息详情） |
| 系统设置 | SSH / Telnet 连接超时、文件传输超时等设备超时、备份保留、密码策略、日志轮转与 FTP/TFTP 服务器等运行期配置，保存后无需重启；页面均提供手动刷新，所有菜单页面固定每 5 秒自动刷新，仅刷新当前可见页面（浏览器标签页切到后台或离开当前页面时暂停请求，切回后立即刷新），自动刷新保留表格已展开的详情行不会收起 |
| 日志管理 | 应用日志、业务日志、采集日志、系统日志写入 `logs/` 文件目录，默认按时间或大小（任一条件先到即轮转），所有日志类型统一按「保留历史文件数」自动清理 |
| 用户管理 | 一级菜单，分「本地用户」与「同步用户」：本地账号列表 / 新建 / 编辑 / 重置密码 / 启用停用 / 删除；同步用户配置 AD 域（LDAP）并手动同步，可视目录树实时只读浏览 AD 的 OU / 容器、组与用户明细，可多选同步范围（含指定用户）；同步用户支持批量修改平台角色 / 启用状态与批量删除平台记录，同步账号支持使用 AD 域账号密码登录 Web 平台 |
| 账号中心 | 个人资料、自助修改密码（AD 域同步账号需在 AD 域修改）、管理员重置后强制改密、旧 JWT 自动失效 |
| 业务工单 | 独立的网络设备 / DHCP 服务器台账、命令模板、MAC 白名单 / IP-MAC 绑定 / 国际网权限三类工单（工单申请页三个标签页）；支持按模块开关审批与下发确认、SSH / Telnet / PowerShell 下发、删除已生效工单自动撤销、台账 Excel 导入与工单导出、下发预览与业务日志 |
| 平台能力 | 分组侧边菜单、JWT 登录、RBAC（管理员 / 审批用户 / 普通用户）、设备管理、用户管理（本地 + AD 域同步）、仪表盘、系统日志、Docker Compose 部署 |
**内置厂商驱动**：华为 VRP、华三 Comware、思科 IOS / NX-OS、锐捷 RGOS、中兴 ZXROS、Juniper Junos。Mock 模拟驱动默认关闭。

---

## 二、技术栈

- 后端：Python 3.11+（Docker 使用 3.12）+ FastAPI + SQLAlchemy 2.0 + Pydantic v2
- 设备交互：Netmiko（SSH / Telnet；定时任务自动发现 CLI 使用 paramiko / 原生 Telnet），驱动层可扩展 NETCONF / SNMP / RESTCONF
- 模板与解析：Jinja2（沙箱）+ TextFSM
- 任务：Celery + Redis（开发模式可退回单进程线程，无需 Redis）
- 数据库：PostgreSQL（开发可用 SQLite）
- 前端：Vue 3 + TypeScript + Vite + Element Plus + Pinia
- 部署：前后端分离；开发用 Vite，生产用 Nginx + FastAPI

### 部署形态

| 形态 | 组成 | 适用场景 |
| --- | --- | --- |
| 本地开发 | Uvicorn（API）+ Vite（页面） | 日常开发、调试 |
| 标准 Compose | web（Nginx）+ api + worker + beat + db + redis | 生产、批量下发、定时任务 |
| 小规模单机 | api + db，`TASK_MODE=eager` | 内网小规模、希望减少依赖 |

- 开发模式不需要 Redis、worker、beat，任务在 API 进程内用线程执行。
- Compose 中 `web` 只负责静态页面与反向代理，`api` 只提供接口，`worker` 执行下发 / 采集 / 备份，`beat` 投递定时任务。
- API 不再提供 `/` 页面，只返回服务信息；页面入口是 Vite（开发）或 Nginx（生产）。

---

## 三、目录结构

```text
NetAuto/
├── backend/
│   ├── app/
│   │   ├── api/                 # REST 接口（认证、设备、模板、批量下发、文件传输、采集、备份、设置、系统日志、业务工单）
│   │   ├── core/                # 配置、数据库、JWT、密码哈希、凭据加密、日志轮转、系统日志、依赖
│   │   ├── drivers/             # 设备驱动抽象层 + Netmiko 驱动 + 厂商注册表
│   │   ├── models/              # SQLAlchemy 数据模型（含 system_settings、network_mgmt）
│   │   ├── services/            # 批量下发、文件传输、采集、备份、调度、任务分发、设置、初始化、network/
│   │   ├── workers/             # Celery 应用与任务
│   │   ├── schemas.py
│   │   └── main.py              # FastAPI 入口（仅 API，含 colorama 初始化）
│   ├── scripts/
│   │   ├── reset_database.py    # 清空并重建数据库
│   │   └── smoke_test.py        # 冒烟测试（使用 Mock 驱动）
│   ├── requirements.txt
│   ├── Dockerfile               # 后端镜像（API / worker / beat）
│   ├── .dockerignore
│   └── data/                    # SQLite / 运行数据（不入库）
├── frontend/
│   ├── src/
│   │   ├── components/          # AccountSettings.vue、ConfigDiff.vue、network/ 下发弹窗等
│   │   ├── stores/              # auth、appSettings（含业务工单开关与审批权限）
│   │   ├── views/               # Settings.vue、BatchDeploy.vue、Transfers.vue、network/ 等
│   │   ├── api/index.ts
│   │   └── types.ts
│   ├── nginx.conf
│   ├── Dockerfile               # 前端镜像（Node 构建 + Nginx）
│   ├── .dockerignore
│   └── vite.config.ts
├── logs/                        # 应用 / 业务 / 下发 / 采集日志（自动创建，不入库）
├── .env                         # 环境变量 .env
├── docker-compose.yml
├── start_windows.bat            # Windows 开发启动
├── start_linux.sh               # Linux / macOS 开发启动
└── README.md
```

---

## 四、快速开始

### 方式 0：一键开发启动（推荐）

项目根目录提供两个开发脚本：

- `start_windows.bat`：Windows
- `start_linux.sh`：Linux / macOS

脚本会：

1. 读取根目录 `.env` 环境变量并导出到当前启动进程，外部已设置的同名变量优先，不会被 `.env` 覆盖。
2. 检查 Python 3.11+ 和 Node.js / npm。
3. 创建 `.venv` 并安装后端依赖；当 `backend/requirements.txt` 更新时间晚于 `.venv/.requirements.stamp` 时自动重新安装，避免新增依赖（例如 AD 域同步的 `ldap3`）漏装。
4. 安装前端依赖。
5. 同时启动后端 `uvicorn --reload --reload-dir app` 和前端 `vite`；后端仅监听 `app` 代码目录变更，不会因 `data` 下的 SQLite 数据库文件写入触发无谓重启。

不会生成任何演示数据。

> 启动脚本中的端口等默认值仅在外部环境和 `.env` 都未配置时生效；`BACKEND_PORT` / `FRONTEND_PORT` / `VITE_PORT` / `VITE_API_PROXY` 均可直接写在根目录 `.env` 中。`SECRET_KEY` / `CREDENTIAL_KEY` 修改或轮换后已登录令牌会失效，已加密保存的设备密码将无法解密，请同步修改并妥善保管。初始管理员固定为 `admin / admin123`，已有账号重置密码请使用下方的密码重置脚本。

Windows：

```bat
start_windows.bat
```

Linux / macOS：

```bash
chmod +x start_linux.sh
./start_linux.sh
```

默认地址：

- 前端页面：<http://localhost:5173>
- 后端 API：<http://localhost:8000>
- API 文档：<http://localhost:8000/api/docs>

修改端口：

```bash
# Linux / macOS
BACKEND_PORT=8001 FRONTEND_PORT=5174 ./start_linux.sh
```

Windows 可先设置环境变量：

```bat
set BACKEND_PORT=8001
set FRONTEND_PORT=5174
start_windows.bat
```

> `start_windows.bat` 使用 UTF-8 编码，确保 Windows 命令行正常显示。
>
> 后端入口已调用 `colorama.init(autoreset=True)`，Windows `cmd` / PowerShell 下可正确转换 ANSI 颜色并自动复位。

### 方式 A：Docker Compose（生产推荐）

1. 至少填写：

- `SECRET_KEY`：至少 32 位随机字符串
- `CREDENTIAL_KEY`：Fernet 密钥
- `POSTGRES_PASSWORD`：数据库密码（可留空，Compose 默认使用 `netauto`；生产环境建议填写强密码覆盖）
- `DEVICE_REGIONS` / `DEVICE_TYPES`（可选）：设备区域 / 设备类型下拉选项，英文逗号分隔，默认 `华东,华南,华北` / `核心交换机,接入交换机,路由器`；选项名称不能超过 31 个字符、不能包含 Excel 文件名 / sheet 名非法字符或 Windows 保留文件名，否则后端拒绝启动

生成示例：

```bash
python -c "import secrets; print(secrets.token_urlsafe(48))"
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

2. 首次部署创建外部网络（`docker-compose.yml` 默认使用 `netauto-net`；网络已存在可跳过）：

```bash
docker network create netauto-net
```

3. 启动：

```bash
docker compose up -d --build
```

4. 访问：

- 前端页面：<http://localhost:8080>（可用 `WEB_PORT` 修改宿主机端口）
- API 文档：<http://localhost:8080/api/docs>

首次使用 `admin / admin123` 登录，系统会强制修改密码。

> `APP_ENV=production` 时，后端会检查 `SECRET_KEY`、`CREDENTIAL_KEY`、CORS 和 Mock 开关。检测到默认值或不安全配置会直接拒绝启动。
>
> `POSTGRES_PASSWORD` 不填时 `docker-compose.yml` 内置默认值 `netauto`，也可以在根目录 `.env` 中填写强密码覆盖；它只在数据库数据目录首次初始化时生效，`./data/postgres` 已有数据时修改环境变量不会自动改数据库密码。
>
> `api`、`worker`、`beat` 通过 `env_file` 读取根目录 `.env`，因此访问令牌有效期等未在 Compose 中显式覆盖的配置同样生效；Compose 的 `environment` 优先级更高，数据库 / Redis / 生产环境等关键项仍由 `docker-compose.yml` 控制。设备连接超时、备份保留和日志轮转不再通过环境变量配置，统一在登录后的「系统设置」页面维护。
>
> `api`、`worker`、`beat` 共用同一个后端镜像，并共享宿主机 `./data/app` 与 `./logs` 目录（容器内 `/app/data`、`/app/logs`）；日志不会写入数据库。备份时请同时备份 `./data`（PostgreSQL / Redis / 应用数据）和 `./logs`。Celery Beat 的调度状态文件保存在 `./data/app/celerybeat-schedule`，容器重建后不会丢失进度。
>
> `api` 容器启动命令与开发启动脚本（`start_windows.bat` / `start_linux.sh`）均启用 `--timeout-graceful-shutdown 5`，收到停止信号后最多等待 5 秒关闭现有 HTTP 连接，不会无限等待；Compose 中 `api` / `worker` / `beat` 的 `stop_grace_period` 均为 `10s`。
>
> 内嵌 FTP/TFTP 服务运行在 `api` 容器内，FTP 与 TFTP 开关默认开启（FTP 首次使用需在系统设置中配置密码）。`docker-compose.yml` 默认映射 FTP `21/TCP`、被动端口 `30000-30100/TCP` 与 TFTP `69/UDP` 到宿主机。启用前请确认宿主机端口未被占用并在防火墙放行；如修改了系统设置中的 FTP / TFTP 端口或被动端口范围，需同步在 `.env` 中设置 `FTP_HOST_PORT` / `FTP_CONTAINER_PORT` / `FTP_PASSIVE_PORTS` / `TFTP_HOST_PORT` / `TFTP_CONTAINER_PORT` 后重新执行 `docker compose up -d`。共享根目录默认位于宿主机 `./data/app/file_server`。
>
> `api` / `worker` / `beat` 的镜像名由 `NETAUTO_API_IMAGE` 控制（默认 `netauto-api:latest`），`web` 由 `NETAUTO_WEB_IMAGE` 控制（默认 `netauto-web:latest`）。服务器拉取 GitHub Actions 构建的镜像时，在 `.env` 中改成实际地址，例如：
>
> ```bash
> NETAUTO_API_IMAGE=ghcr.io/<owner>/<repo>:main-api
> NETAUTO_WEB_IMAGE=ghcr.io/<owner>/<repo>:main-web
> ```
>
> 然后执行 `docker compose pull && docker compose up -d`（不要加 `--build`），即可直接使用仓库镜像。
>
> `backend/Dockerfile` 与 `frontend/Dockerfile` 分别构建后端和前端镜像，Compose 通过 `target: backend` / `target: web` 选择构建阶段。本地构建：
>
> ```bash
> docker build -f backend/Dockerfile -t netauto-api:latest ./backend
> docker build -f frontend/Dockerfile -t netauto-web:latest ./frontend
> ```
>
> GitHub Actions 会分别推送 `-api` 与 `-web` 后缀的 GHCR 镜像（例如 `main-api`、`main-web`）。

### 方式 B：手动前后端分离开发

后端：

```bash
python -m venv .venv
# Windows
.venv\Scripts\activate
# Linux / macOS
source .venv/bin/activate

pip install -r backend/requirements.txt
cd backend
# 配置统一放在项目根目录 .env；确保已从根目录 .env.example 复制
uvicorn app.main:app --reload --reload-dir app --port 8000
```

前端另开终端：

```bash
cd frontend
npm install
npm run dev
```

访问 <http://localhost:5173>。Vite 会把 `/api` 代理到 `http://localhost:8000`。

可用环境变量：

```bash
VITE_PORT=5174 VITE_API_PROXY=http://localhost:8001 npm run dev
```

### 方式 C：清空数据库 / 清理演示数据

如果从旧版本升级，数据库中可能残留演示设备、模板、采集模板、备份和任务。可以执行：

```bash
cd backend
python -m scripts.reset_database --yes
```

该脚本会：

- 删除全部表和数据。
- 重新建表。
- 重新创建初始管理员 `admin`（初始密码 `admin123`，首次登录需修改）。
- 不会生成任何演示业务数据。

如需同时清理 `logs/` 日志目录：

```bash
python -m scripts.reset_database --yes --clear-logs
```

执行前请确认不需要保留现有数据。

### 重置管理员密码（保留数据）

忘记管理员密码或需要强制重置时（管理员账号固定为 `admin`，新密码必须通过 `--password` 显式传入，且满足密码最小长度与至少 2 种字符类型要求）：

```bash
cd backend
# Windows
..\.venv\Scripts\python.exe -m scripts.reset_admin_password --password Huawei@123
# Linux / macOS
../.venv/bin/python -m scripts.reset_admin_password --password Huawei@123
```

该脚本只重置管理员密码并取消“首次登录强制改密”，不会删除任何业务数据；重置后该账号已签发的旧 Token 立即失效。

### 关于 Mock 驱动

Mock 驱动仅用于本地测试和冒烟测试，默认关闭：

```env
ENABLE_MOCK_DRIVER=false
```

需要测试时在根目录 `.env` 中临时改为 `true`，重启后端即可在设备厂商列表中看到 Mock。生产环境开启会被启动校验拒绝。

### 环境变量说明

环境变量统一配置在根目录 `.env`，后端启动时读取；修改后需重启后端或重建容器生效。本地开发与 Docker Compose 共用根目录 `.env`，Compose 会覆盖其中部分数据库 / Redis / 生产环境配置。

#### 当前 `.env` 变量

| 变量 | 作用 | 什么时候用 | 代码默认值 | 是否必填 |
| --- | --- | --- | --- | --- |
| `APP_NAME` | 平台名称，显示在 API 文档标题、健康检查、系统信息里 | 启动时读取 | `NetAuto 网络自动化平台` | 可选 |
| `APP_ENV` | 运行环境，取值 `development` / `production` / `test` | 启动时判断；设为 `production` 会开启严格安全检查，并强制首次登录改密 | `development` | 可选；生产环境由 Compose 设为 `production` |
| `TIMEZONE` | 后端时区，用于导出文件时间、日志时间、定时任务 cron 等；数据库仍统一存 UTC | 启动及导出/调度时使用 | `Asia/Shanghai` | 可选 |
| `DEBUG` | 是否输出调试级别后端日志 | 启动日志初始化时使用 | `false` | 可选 |
| `SECRET_KEY` | 登录 Token（JWT）签名密钥 | 每次登录、校验 Token 时使用 | 一个不安全的开发默认值 | **生产必填**，至少 32 位随机字符串 |
| `ACCESS_TOKEN_EXPIRE_MINUTES` | 登录 Token 有效期（分钟） | 登录签发 Token 时使用 | `720`（12 小时） | 可选 |
| `DATABASE_URL` | 数据库连接地址 | 启动时连接数据库 | 本地 SQLite：`backend/data/netauto.db` | 本地可选；Compose 会自动覆盖为 PostgreSQL |
| `REDIS_URL` | Redis 地址，用于 Celery 任务队列和跨进程锁 | 仅 `TASK_MODE=celery` 时使用 | `redis://localhost:6379/0` | `eager` 开发模式可不配；`celery` 模式需要 |
| `TASK_MODE` | 任务执行模式：`eager` 单进程线程；`celery` 独立 Worker/Beat | 启动时决定任务执行方式 | `eager` | 可选；生产 Compose 用 `celery` |
| `DATA_DIR` | 运行数据目录，存放上传/下载中转文件、FTP/TFTP 共享根目录（默认其下的 `file_server`）等 | 启动时初始化目录 | `./backend/data`（相对项目根目录） | 可选；Compose 设为 `/app/data` |
| `CREDENTIAL_KEY` | 设备密码、网络设备密码、传输作业密码的 Fernet 加密密钥 | 保存/读取加密凭据时使用 | 空字符串；为空时开发环境会从 `SECRET_KEY` 派生 | **生产必填**，且必须显式配置 |
| `AUTO_CREATE_TABLES` | 启动时自动建表、初始化管理员和业务种子数据 | 启动时使用 | `true` | 可选 |
| `ENABLE_MOCK_DRIVER` | 是否启用 Mock 厂商驱动，仅用于测试 | 启动时读取，生产环境禁止开启 | `false` | 可选；生产必须 `false` |
| `DEVICE_REGIONS` | 设备管理「设备区域」下拉选项，英文逗号分隔；分区域导出时作为 Excel 文件名 | 启动时读取并校验，接口返回给前端 | `华东,华南,华北` | 可选，但必须至少一个合法选项 |
| `DEVICE_TYPES` | 设备管理「设备类型」下拉选项，英文逗号分隔；分区域导出时作为 sheet 名 | 同上 | `核心交换机,接入交换机,路由器` | 可选，但必须至少一个合法选项 |
| `CORS_ORIGINS` | 允许跨域访问后端的前端地址，逗号分隔 | 浏览器跨域请求时使用 | `http://localhost:5173,http://127.0.0.1:5173` | 可选；生产要填实际访问地址且不能含 `*` |
| `POSTGRES_PASSWORD` | Docker Compose 里 PostgreSQL 的密码 | 仅使用 `docker-compose.yml` 时生效 | Compose 默认 `netauto` | 可选但生产强烈建议设置强密码 |

设备选项说明：

- `DEVICE_REGIONS` / `DEVICE_TYPES` 格式是英文逗号分隔，也兼容中文逗号；至少配置一个选项，不能重复。
- 每个选项不超过 31 个字符，不能包含 `\ / * ? : [ ] < > " |` 或控制字符，不能以单引号开头/结尾。
- 设备区域还会作为文件名，不能以 `.` 结尾，不能使用 `CON`、`NUL`、`COM1` 等 Windows 保留文件名。
- 配置不合法时后端会直接拒绝启动，并提示对应环境变量和问题选项。

#### Compose / 启动脚本额外用到的环境变量

| 变量 | 作用 | 默认值 | 什么时候用 |
| --- | --- | --- | --- |
| `NETAUTO_API_IMAGE` | 后端镜像地址 | `netauto-api:latest` | Docker Compose 拉取/构建镜像 |
| `NETAUTO_WEB_IMAGE` | 前端镜像地址 | `netauto-web:latest` | 同上 |
| `WEB_PORT` | Compose 前端映射到宿主机的端口 | `8080` | Docker Compose |
| `FTP_HOST_PORT` | Compose FTP 控制连接映射到宿主机的端口 | `21` | Docker Compose（启用内嵌 FTP 时调整） |
| `FTP_CONTAINER_PORT` | Compose FTP 容器内监听端口，需与系统设置 FTP 端口一致 | `21` | Docker Compose |
| `FTP_PASSIVE_PORTS` | Compose FTP 被动端口范围（宿主机与容器使用同一范围），需与系统设置被动端口范围一致 | `30000-30100` | Docker Compose |
| `TFTP_HOST_PORT` | Compose TFTP 映射到宿主机的端口（UDP） | `69` | Docker Compose（启用内嵌 TFTP 时调整） |
| `TFTP_CONTAINER_PORT` | Compose TFTP 容器内监听端口（UDP），需与系统设置 TFTP 端口一致 | `69` | Docker Compose |
| `BACKEND_PORT` | 本地开发后端端口 | `8000` | `start_windows.bat` / `start_linux.sh`（可写在 `.env`，外部变量优先） |
| `FRONTEND_PORT` | 本地开发前端端口 | `5173`（未设置时可由 `VITE_PORT` 派生） | 同上 |
| `VITE_PORT` | Vite 开发服务器端口 | `5173` | 直接跑前端 `npm run dev` 或启动脚本读取 `.env` / `FRONTEND_PORT` 派生 |
| `VITE_API_PROXY` | Vite 开发代理的后端地址 | `http://localhost:8000` | 同上（可写在 `.env`，未配置时按 `BACKEND_PORT` 生成） |
| `LOG_DIR` | 日志目录 | `./logs` | 代码支持；Compose 覆盖为 `/app/logs` |
| `API_PREFIX` | API 路径前缀 | `/api` | 代码支持的高级项，一般不用改 |

生产环境启动时会强制检查 `SECRET_KEY`、`CREDENTIAL_KEY`、`CORS_ORIGINS` 和 `ENABLE_MOCK_DRIVER`；`SECRET_KEY`、`CREDENTIAL_KEY` 上线后不要随意修改，否则会导致已登录 Token 失效或已加密密码无法解密。

---

## 五、系统设置

系统设置保存在数据库 `system_settings` 表，设备连接、日志轮转与 FTP/TFTP 服务器等配置登录后在「系统设置」页面修改，不需要环境变量。修改后约 3 秒内生效，无需重启服务。所有菜单页面均提供手动刷新并每 5 秒自动刷新当前页面数据；自动刷新仅在浏览器标签页可见且停留在当前页面时执行（后台标签页或切换到其他页面时暂停，切回前台后立即刷新），不再提供轮询间隔配置。正在编辑系统设置、AD 域配置或中英映射表时会暂停覆盖表单的刷新，仅刷新只读状态或等待保存/取消后再恢复。自动刷新保留表格中已展开的详情行（运行记录、采集 / 检查 / 下发详情等），不会因刷新自动收起；所有展开型表格同一时间只允许展开一行，展开新行时自动收起其他行；所有详情抽屉 / 弹窗中的表格均提供「条/页」与「跳转」分页。

| 分组 | 配置项 | 说明 |
| --- | --- | --- |
| 设备连接 | SSH 连接超时 | SSH 建立连接超时，默认 16 秒 |
| 设备连接 | Telnet 连接超时 | Telnet 建立连接超时，默认 2 秒 |
| 设备连接 | 命令超时 | 单条命令读取超时，覆盖查看、读取完整配置、配置下发、提交与保存 |
| 设备连接 | 文件传输超时 | SCP / SFTP 通道空闲超时，超过该时间无任何收发即判定设备无响应，默认 10 秒 |
| 设备连接 | 最大设备并发 | 批量任务共享的连接并发上限 |
| 日志轮转 | 轮转方式 | `time` 按时间 / `size` 按大小 / `time+size` 时间或大小（默认，任一条件先到即轮转） |
| 日志轮转 | 时间轮转周期 | `midnight`、`H`、`D` 等 |
| 日志轮转 | 单文件大小上限 | 按大小或时间或大小轮转时使用，默认 10 MB |
| 日志轮转 | 保留历史文件数 | 所有类型日志统一保留的最近文件数量 |
| 备份保留 | 备份保留天数 | 默认 90 天，0 表示不按天数清理 |
| 备份保留 | 每台设备保留份数 | 默认 20 份，0 表示不按份数清理 |
| FTP/TFTP 服务器 | 共享根目录 | FTP 与 TFTP 共用目录，支持上传 / 下载 / 覆盖；相对路径基于 `DATA_DIR`（如默认 `file_server` 即 `backend/data/file_server`），也支持绝对路径，不存在时自动创建 |
| FTP/TFTP 服务器 | 启用 FTP 服务器 | 默认开启；首次使用需设置 FTP 密码，未设置密码时状态面板提示启动失败；按保存配置立即启停 |
| FTP/TFTP 服务器 | FTP 端口 | 默认 21（TCP），范围 1~65535；修改后立即重启 FTP 服务 |
| FTP/TFTP 服务器 | FTP 账号 | 默认 `netauto`；启用 FTP 时不能为空 |
| FTP/TFTP 服务器 | FTP 密码 | 启用 FTP 前必须设置；使用 `CREDENTIAL_KEY` 加密存入 `system_settings`，仅管理员设置接口返回明文供页面展示；页面默认以 `*` 掩码展示，按住眼睛图标查看明文、松开即恢复掩码；留空保存保持原密码，点击「恢复默认」后保存会清空密码 |
| FTP/TFTP 服务器 | FTP 被动端口范围 | 默认 `30000-30100`，支持单个端口或 `起始-结束`；防火墙 / Docker 需放行相同范围 |
| FTP/TFTP 服务器 | 启用 TFTP 服务器 | 默认开启；内嵌 TFTP 服务监听 UDP，协议本身无认证，访问范围限制在共享根目录内 |
| FTP/TFTP 服务器 | TFTP 端口（UDP） | 默认 69，范围 1~65535；修改后立即重启 TFTP 服务 |
| 安全 | 密码最小长度 | 修改 / 重置密码和创建用户时使用；密码还需至少包含大写字母、小写字母、数字、特殊符号中的 2 种类型 |
| 安全 | 新用户首次登录强制改密 | 新建用户后是否要求改密 |
| 业务工单 | MAC白名单需要审批 | 开启后提交进入待审批；关闭后直接进入待下发 |
| 业务工单 | IP-MAC绑定需要审批 | 开启后提交进入待审批；关闭后直接进入待下发 |
| 业务工单 | 国际网权限需要审批 | 默认开启；开启后提交进入待审批 |
| 业务工单 | 各模块下发前确认 | 开启时管理员下发前先预览命令；关闭时审批通过后自动下发 |
| 业务工单 | 各模块审批人 | 下拉多选，仅显示 `approver` 角色账号（不含 `admin`）；留空表示 `approver` 角色可审批；`admin` 始终可审批 |
| 业务工单 | DHCP PowerShell 超时 | DHCP 保留命令通过 PowerShell 执行的最长等待时间 |

说明：

- `SECRET_KEY`、`CREDENTIAL_KEY`、`DATABASE_URL` 等启动级配置仍由 `.env` 管理，页面不提供修改；设备区域 / 设备类型下拉选项由 `.env` 中 `DEVICE_REGIONS` / `DEVICE_TYPES` 维护；设备交互和日志轮转配置无需写入 `.env`。
- 设置页面还提供“系统信息”面板：版本、运行环境、任务模式、数据库类型、时区、设备数、备份数、Mock 开关、日志目录；面板内表格紧贴卡片边框左右铺满并压缩单元格上下留白，保持紧凑易读。
- FTP/TFTP 服务内嵌在 API 进程内运行（`pyftpdlib` FTP + 自研 UDP TFTP，兼容 RFC 1350 与 `blksize` / `timeout` / `tsize` 选项协商），共用共享根目录，支持上传、下载和覆盖；FTP 必须账号密码认证，禁止匿名访问；TFTP 协议本身无认证，仅能访问共享根目录内的文件（拒绝目录穿越）。保存该分组配置后立即按最新配置启停，API 进程启动时按上次保存的开关状态自动恢复，退出时停止服务。设置页「FTP/TFTP 服务器」标签页展示共享根目录、FTP/TFTP 运行状态与错误原因（如端口占用、密码未设置、共享根目录不可用）；保存配置时即使服务启动失败也不会阻断配置保存，错误会显示在状态面板中。
- FTP/TFTP 服务仅建议在受信任内网使用，不要在公网直接暴露端口；服务运行在单个 API 进程内，请保持 `uvicorn` 单 worker 运行，多 worker 会争抢同一监听端口；Docker Compose 部署时需在 `.env` 中按需调整端口映射并与系统设置保持一致。
- 时间存储与展示：数据库统一按 UTC 保存时间，前端展示自动转换为浏览器本地时间；后端生成的文件名、导出文件时间、日志时间戳及定时任务 cron 调度统一按 `.env` 中 `TIMEZONE`（默认 `Asia/Shanghai`）转换。
- `GET /api/system/settings/public` 返回前端需要的密码策略、高危命令检查开关与业务工单公开配置（不再包含轮询间隔）；`GET/PUT /api/system/settings` 仅管理员可用。
- `GET /api/system/settings/layout-defaults` 返回全局默认表格列宽与分页大小（登录用户）；`PUT /api/system/settings/layout-defaults` 仅管理员可保存，配置保存在数据目录下的 `ui_layout_defaults.json` 文件（默认 `backend/data/ui_layout_defaults.json`，Docker 中为 `DATA_DIR`），项目启动时读取加载，不再写入数据库；保存后版本号递增，所有浏览器下次刷新或切换页面时会强制覆盖本地记录。

### 日志文件与轮转

日志不再写入数据库，统一放在项目根目录 `logs/` 目录（Docker 中为 `/app/logs`）：

```text
logs/
├── app.log                                  # 应用运行日志，按时间或大小轮转
├── tasks/
│   └── 2026-12-11/
│       └── task_12/
│           └── target_34.log                # 单设备下发执行日志
├── collectors/
│   └── 2026-12-11/
│       └── collector_5/
│           └── run_88.log                   # 单次采集原始输出
└── network/
    └── deploy.log                           # 业务日志（业务工单下发记录）
```

- 应用日志由 `TimedRotatingFileHandler` / `RotatingFileHandler` 负责轮转，参数可在系统设置“日志轮转”中修改，保存后立即重建 Handler。
- 业务日志写入 `network/deploy.log`，按文件大小轮转；系统日志页「业务日志」标签页支持关键词搜索、告警级别筛选和分页浏览。
- 下发、采集和系统日志按日期目录保存，数据库只存 `log_path`，前端详情页按需读取文件内容。
- 单设备下发日志、单次采集日志均可直接下载。
- 所有类型日志（应用日志、下发、采集、系统日志）统一按「保留历史日志文件数」清理：启动时清理一次，运行期间每小时检查一次，Celery Beat 也会投递 `logs.cleanup` 任务。
- Docker Compose 为 `api`、`worker`、`beat` 共享宿主机 `./logs` 目录（容器内 `/app/logs`），保证日志写入与页面下载一致。

---

## 六、账号与安全

- 左侧菜单「用户管理」为一级菜单，分「本地用户」与「同步用户」：本地用户管理平台本地账号、角色、启用状态与密码重置；同步用户配置 AD 域（LDAP）连接并可手动执行同步，域账号按用户名新增 / 更新 / 重新启用，未配置同步范围时域中已不存在的同步账号自动停用；同名本地账号不会被域账号覆盖（跳过并计入冲突统计）。
- AD 同步范围支持多选 OU / 容器、多个 AD 组与指定用户：在「AD 域配置」点击「浏览 AD 目录选择 OU / 组 / 用户」打开树形选择框，弹框支持输入关键词在整个 Base DN 下按名称 / 账号 / 邮箱实时只读搜索 OU / 容器 / 组 / 用户并直接勾选（最多返回前 300 条），目录树与搜索结果均实时只读读取 AD 明细（账号、姓名、邮箱、AD 账号启用状态，不读取密码等敏感属性）；多选的 OU / 容器按目录子树取用户并集，多选的组按组成员取并集（通过 AD 链式匹配规则自动包含嵌套子组），多选的指定用户按用户 DN 取并集，结果按用户名去重；全部范围留空时同步 Base DN 下全部用户。**缩小同步范围后，原有但不在新范围内的平台同步账号会直接从平台删除**（仅删除平台 `users` 表中 `source='ldap'` 的记录，不删除或修改 AD 域账号）；范围内 AD 已禁用的账号同步时停用平台账号。选择范围后需保存配置再执行同步。
- 同步用户登录 Web 平台时由 AD 域（LDAP 简单绑定）校验账号密码，不校验平台本地密码：后端先以绑定账号只读查询出用户 DN，再用该 DN 与用户输入的密码单独建立 LDAP 连接向 AD 域发起绑定校验；登录用户名不区分大小写，兼容 `DOMAIN\user` 与 `user@domain` 写法。登录失败时会返回 AD 域校验结果（密码错误、账号锁定、密码过期、AD 域中已禁用、AD 域连接失败等），不再与本地密码混淆；角色与菜单权限按平台中保存的角色生效。
- 同步用户列表支持勾选后「批量编辑」（仅修改平台角色 / 启用状态）与「批量删除」（仅删除平台中的同步账号记录，不删除或修改 AD 域账号；点击删除确认框会明确提示，若账号仍在同步范围内下次同步会重新创建）。批量删除不能删除当前登录账号，批量停用不能停用当前登录账号；批量操作写入系统日志。
- **AD 域连接强制只读**：所有 LDAP 连接均启用 `read_only=True`，平台对 AD 仅执行绑定认证、分页查询、目录浏览与组查询；不会调用任何 AD 新增、修改、删除、改密或移动目录接口。批量编辑 / 批量删除仅操作平台本地数据库 `users` 表中 `source='ldap'` 的记录。
- AD 域绑定密码使用 Fernet 加密保存在 `system_settings` 的 `ldap.*` 配置中，接口只返回是否已设置、不回显明文；`bind_password` 留空保存表示保持原密码；已设置密码时定时任务与 AD 域配置的密码输入框仅以 `********` 占位/掩码展示，不显示「留空保持原值」等提示文字。LDAP 登录仅允许 `ldap://` / `ldaps://` 服务器地址。
- AD 域同步依赖 `ldap3`（已列入 `backend/requirements.txt`），启动脚本会在依赖文件更新后自动重装，也可手动执行 `pip install -r backend/requirements.txt` 后重启后端。同步按 LDAP 分页查询用户，域中无匹配用户时按成功处理（配置范围时删除范围外的平台同步账号，未配置范围时停用已不存在的历史同步账号）；绑定账号或密码错误返回明确的 AD 域认证失败提示。
- 同步用户登录时由 AD 域（LDAP 绑定）校验密码，不校验本地哈希密码；同步用户不允许在 Web 平台修改密码（需在 AD 域修改），账号设置页不显示修改密码页签，后端拒绝其改密请求，也不会触发首次登录强制改密弹窗。
- 右上角头像菜单提供“账号设置”，可修改姓名、邮箱和密码。
- 修改密码后 `token_version` 递增，其他设备上的旧 JWT 立即失效。
- 管理员新建用户或重置密码后，用户下次登录会被要求修改密码（可在系统设置中关闭新用户强制改密）。
- 初始管理员固定为账号 `admin`、初始密码 `admin123`，首次登录必须修改密码；管理员新增 / 重置密码、用户自行修改密码及重置脚本均要求密码至少包含大写字母、小写字母、数字、特殊符号中的 2 种类型。
- 密码使用 PBKDF2-SHA256（260,000 次迭代）哈希存储。
- 设备密码使用 Fernet 对称加密存储，接口不回传密码；设备清单与设备管理编辑时密码框仅以 `********` 掩码提示已配置，不提供查看明文入口。全站所有密码输入框统一以 `*` 掩码展示输入内容且不显示查看按钮，仅「系统设置 → FTP/TFTP 服务器」的 FTP 密码保留眼睛图标，按住显示明文、松开隐藏；定时任务与 AD 域配置已有密码时只显示 `********`，不附带其他提示文字。
- 配置下载仅管理员可用，并写入系统日志。
- 生产环境启动前会校验默认密钥、通配符 CORS 和 Mock 开关。

---

## 七、核心设计

### 1. 设备驱动层

`app/drivers/registry.py` 维护厂商元数据（Netmiko 类型、默认端口、show 命令、保存命令），上层业务只依赖统一的 `BaseDriver`：

```text
connect / disconnect
send_command / send_config / save_config / get_config
```

新增厂商通常只需要：

1. 在 `VENDORS` 中加一条元数据；
2. 如命令 / 配置模式特殊，在 `NetmikoDriver` 中补充处理；
3. 如果 Netmiko 不支持，实现新的 `BaseDriver` 子类并在 `create_driver` 中分发。

**命令下发与提示符匹配**：查看、配置、保存等所有命令统一走 `NetmikoDriver._send()`，按 `base_prompt` + 厂商提示符结尾（Cisco / 锐捷 / 中兴 / Juniper 为 `>`、`#`，华为 / 华三为 `>`、`]`，其他平台兜底 `>`、`#`、`$`、`]`，Telnet 的 `_telnet` 设备类型自动归一化）构造正则判断命令结束；匹配不到提示符时统一按 `command_timeout` 超时并返回中文错误，不再使用固定等待静默的 timing 方式。修改主机名（`hostname` / `sysname` / `switchname`，含 `no` / `undo` 形式）后提示符会变化，这类命令使用不依赖 `base_prompt` 且不区分厂商的宽松提示符收尾（统一匹配行尾 `>` / `#` / `]` / `$`），并从实际提示符提取主机名前缀刷新 `base_prompt`（不在配置模式调用 Netmiko `set_base_prompt()`，避免把 `R2(config)#` 误记为 `R2(config)`），后续命令继续正常下发；主机名变更处理对 `send_command` / `send_config` 等所有入口均生效；普通保存命令及 `save` / `sa` / `write` / `copy` / `delete` / `format` / `reset` / `reboot` / `reload` 等可能交互的命令遇到 `[y/n]`、`[yes/no]`、`Destination filename` 等提示时返回当前输出，不自动补发应答，由后续命令（如手工执行时下一行输入 `y`）继续处理（NX-OS 的 `Destination filename` 提示自动回车使用默认文件名）；定时任务中的定时保存使用 Netmiko 官方 `save_config()`，由 Netmiko 按厂商处理确认交互。

**旧设备 SSH 兼容**：paramiko 4 / 5 默认移除了 SHA-1 系列密钥交换和 `ssh-rsa` 主机密钥，连接老固件的华为、华三、锐捷、中兴设备时会报 `Incompatible ssh peer (no acceptable kex algorithm)`。`app/drivers/ssh_compat.py` 会内置把 `diffie-hellman-group14-sha1`、`diffie-hellman-group-exchange-sha1`、`diffie-hellman-group1-sha1` 以及 `ssh-rsa` 重新注册到 paramiko 并追加到偏好列表末尾（新算法仍然优先），无需任何开关或环境变量配置。

该兼容层覆盖所有 SSH 网络设备连接：API 进程启动时会调用一次预置，Netmiko 驱动（`app/drivers/netmiko_driver.py`）、业务工单下发（`app/services/network/executor.py`）通过 Netmiko 建立连接；文件传输的 SFTP / SCP 通道（`app/services/transfer_service.py`）与定时任务自动发现（`app/services/discovery_service.py`）的 SSH 直接使用 paramiko，同样在连接前自动启用旧算法兼容；Telnet 使用原生 socket 会话。

### 2. 配置生成

模板 = Jinja2 文本。保存后使用 Jinja2 AST 自动识别模板变量，渲染时按变量名直接填写；列表变量用英文逗号分隔。模板使用 `SandboxedEnvironment` + `StrictUndefined`，避免未定义变量静默产出错误配置。

渲染预览中的变量默认每行 4 个，变量名较长时自动减少列数。点击「渲染」生成配置，结果可直接复制后粘贴到批量下发使用；模板保存时直接覆盖当前内容。

批量下发只接收直接填写的配置内容（`raw_config`），不再读取或保存「已生成配置」。

### 3. 批量下发引擎

每台设备是一个独立的 `BatchDeployTarget`，创建记录后立即执行：

```text
创建 → 连接 → 下发前备份（按任务开关，默认开启，读取现网配置保存备份）
     → 使用填写的配置内容逐行原样下发并检查命令输出 → 记录日志
     → 命令报错或超时按「失败即停」开关决定是否停止该设备后续命令
```

- **创建即执行**：页面通过「新建下发」按钮打开弹窗填写参数，不再把表单平铺在列表上方；创建后立即开始下发，不保留“保存任务 + 手动开始”的中间态。弹窗中可配置最大并发数（默认 20）、失败即停（默认开启）和下发前自动备份（默认开启）。列表操作统一为「详情 / 编辑 / 删除」：编辑复用同一弹窗并回显原配置、设备与参数，保存后直接重新下发；删除仅允许非执行中的记录。
- **执行逻辑**：与「设备管理 → 执行命令」保持一致，逐行原样调用 `send_command()` 下发，不再自动进入配置模式、自动提交、自动保存或自动回滚；需要保存配置时在内容中显式填写厂商保存命令及后续确认（如 `save` / `y`）。
- **下发前自动备份**：按任务保存在 `batch_deploy_tasks.backup_before_deploy`；开启时实际写入设备前自动保存当前配置并记录备份 ID，仅用于留档核对，不自动回滚；不再生成或展示配置差异对比。
- **执行日志**：目标设备列表展示设备名称与设备 IP（`device_ip`，旧记录从设备表回填）并支持分页，分页条固定在详情抽屉底部；展开目标设备仅展示执行日志、不再展示消息与下发配置内容；日志去除任务 / 设备 / 开始时间等头部信息（旧日志按 `------` 分隔线自动截取），带时间戳的下发命令以 `> ` 开头用蓝色高亮显示，失败 / 错误等带时间戳的日志行红色高亮显示（连接、备份等普通信息保持常规颜色），设备命令回显原样展示不添加时间戳；日志黑框随内容自适应高度、不出现内部滚动；开启失败即停且命令失败时，结束日志 `执行结束，状态: failed` 后追加「由于开启了失败即停，后续命令不会执行。」，未开启失败即停不追加；页面每 5 秒自动刷新时保留已展开的目标设备日志，不会自动收起；同一时间只允许展开一行，展开新行时自动收起其他行。目标设备表格支持「条/页」与「跳转」分页。
- **并发**：按记录设置的并发数执行，并受全局最大设备并发限制。
- **失败即停**：`stop_on_error=true` 时，设备返回常见命令报错（如 `% Invalid input`、`Error: Unrecognized command`、`Wrong parameter`、`syntax error`）或命令超时后，立即停止下发该设备的后续命令并标记失败；`stop_on_error=false` 时继续执行剩余命令，但设备仍标记失败并记录首个错误。连接失败 / 超时只影响当前设备，不会跳过其他设备；失败日志仅记录简明错误信息和对应命令输出，不再输出完整 Traceback。
- **设备锁**：Celery 模式使用 Redis，eager 模式使用进程内锁。锁默认 5 分钟过期，持锁期间后台心跳自动续期；未抢到锁时等待一个锁周期后重试，最多重试 2 次，仍失败则报「设备正在被其他任务操作」；释放 / 续期均校验 token，避免误删其他任务的锁。
- **系统日志**：创建 / 编辑 / 删除、手工执行命令、备份、模板变更等都会写系统日志。

### 4. 信息采集

信息采集页面通过「新建采集」按钮打开弹窗填写参数，页面直接展示采集记录，不再有独立的任务创建 / 开始步骤：

- 选择采集模板与目标设备后立即执行，系统按「模板 × 设备」生成 `CollectorRun`。
- 一个采集模板可以按厂商维护多套“命令 + TextFSM”，采集时按设备厂商自动匹配；不匹配的设备会被跳过。
- 每个厂商变体的采集命令和 TextFSM 模板均为必填项，留空不允许保存；保存前还会通过后端校验 TextFSM 语法（需包含合法的 Value 定义、Start 状态及至少一条解析规则）。采集命令或 TextFSM 为空、TextFSM 语法错误均在对应输入框内联提示；厂商下拉框不显示校验错误，未选择任何厂商时保存会给出提示。
- 采集记录列表操作统一为「详情 / 编辑 / 删除」并额外保留「Excel」；编辑复用新建弹窗并回显名称、模板、设备与并发数，保存后直接重新执行；删除清理关联采集结果；不再提供 CSV、取消与重试操作。
- 采集结果仅支持导出为 Excel（`.xlsx`）；已配置中文映射的 TextFSM 表头字段在结果展示、详情与导出列名中显示为中文，未配置或留空的字段保留原英文名。
- 采集详情抽屉的结果表格支持「条/页」与「跳转」分页，展开行同一时间仅展开一行。
- 采集模板可按厂商分别配置命令与 TextFSM：选择厂商并填写内容即添加该厂商，切换到其他厂商可继续添加；未填写内容的厂商不会保存，清空内容即移除该厂商；采集模板不再保存描述字段，列表与编辑弹窗均不展示描述。
- 「采集模板」与「中英映射表」均与系统其他列表页一致支持分页（总数、每页条数、页码与跳转，记住每页条数）；采集模板按模板条数分页，中英映射表按表头字段分页（每页条数即字段数，每行展示 5 组字段）。
- 「中英映射表」标签页自动读取所有采集模板的 TextFSM 表头字段并生成映射行（无需选择模板 / 厂商，也无需手动添加字段），使用与采集模板一致的固定边框表格但不再显示表头行，每行展示五组「TextFSM 英文表头字段 + 中文名称」，英文表头字段右对齐、变量名称与输入框对齐，表格外框固定、列分隔线可拖拽调整列宽并持久化，用户只需填写对应中文名称；分页每页条数默认 30、可选 30 / 100 / 200 并持久化；保存按钮位于刷新按钮之后，保存后同步写入包含对应表头字段的所有厂商变体（`collector_variants.textfsm_header_cn`），仅保留当前 TextFSM 模板中存在的字段；编辑采集模板时已配置的映射会保留。

自动巡检任务支持同时选择多个采集模板。

### 5. 配置检查

配置检查按自定义规则对一批设备做配置基线核对，菜单位于 `网络自动化 → 配置检查`，页面分为「检查记录」和「检查规则」两个标签页。

**规则类型**

- `整份配置`（默认，兼容旧规则）：在完整设备配置文本中执行步骤与检查项。
- `配置块`：先按起始 / 结尾条件从配置中提取所有匹配的配置块，再在每个配置块内按「分支判断」逐块检查，用于检查“哪些接口缺少哪些配置”。
  - 起始 / 结尾条件均支持 `包含` / `正则`（默认 `正则`），按行匹配：`包含`=该行包含文本，`正则`=该行正则搜索（区分大小写，条件仅支持单行）。
  - 起始条件必填；结尾条件可选，留空时块持续到下一个起始块或配置末尾。例如华为配置块结尾用正则 `^#$`，思科用正则 `^!$`。
  - 无论是否填写结尾条件，遇到下一个起始行都会优先作为当前块边界，避免缺失结尾符时吞掉后续块。
  - 块内容包含起始行和结尾行（未匹配到结尾行时包含起始行到下一个起始行之前或配置末尾），便于判断条件与检查项直接匹配起止行；块名优先取起始正则的第一个捕获组，否则取起始行原文（如 `interface GigabitEthernet0/0/3`）。
  - 每个配置块独立执行分支判断：配置块规则可配置多个分支，每个分支由**一条判断条件**和该分支的检查项（多条，支持组合表达式）组成。
    - 判断条件支持 `包含` / `正则`，仅用于判断块内是否存在某段配置（如 `switchport mode access` / `switchport mode trunk`），命中后才按该分支的组合表达式检查这些检查项，判断条件本身不作为检查项或缺失项展示。
    - 一个配置块命中任意一个分支（判断条件命中且该分支检查项按组合表达式通过）即视为该块通过；判断条件未命中时该分支不检查检查项。
    - 一个配置块未命中任何分支判断条件、或命中的分支检查项未通过，则该块未通过；所有匹配到的配置块都通过时整条规则通过。
  - 每台设备需至少匹配到 1 个配置块且所有块通过才算通过；未匹配到任何配置块视为未通过。
  - 结果按配置块展示：概要显示匹配块数、未通过块数及前几个缺失项预览（未命中任何分支判断条件时提示对应配置块未命中分支，命中分支检查项未通过时提示缺失配置）；详情列出每个配置块名称与通过状态，未通过的块展开显示各分支的判断条件命中情况与已执行分支的组合表达式、检查项明细。
  - 兼容旧数据：应用启动时自动将旧版配置块检查的规则级步骤合并迁移为一个判断条件 `.*` 的默认分支（命中任意配置块），执行结果与旧版保持一致；旧客户端只提交 `steps` 创建 / 更新配置块规则时也会自动合并包装为该默认分支；上一版分支下提交多个 `steps` 时服务端会合并为分支检查项的组合表达式。

**分支判断、步骤与检查项**

- 整份配置检查由多个步骤组成；配置块检查的每个分支直接包含多条检查项，不再有检查步骤层级。整份配置的步骤按顺序执行：前一步全部满足后才会继续检查下一步，某一步不通过即停止（即“先检查 A/B/C，存在后再检查 a/b/c”的链式逻辑）。
- 每个步骤（整份配置）以及每个配置块分支的检查项都用自定义组合表达式指定各项之间的 `and`（且）/ `or`（或）/ `not`（非）关系：表达式用 `1` 开始的检查项序号引用本步骤 / 本分支的检查项，支持括号与大小写不敏感的 `and` / `or` / `not`（也可写 `且` / `或` / `非`、`&&` / `||`、`!` / `&` / `|`），优先级 `not` > `and` > `or`，例如 `1 and (2 or 3)` 表示第 1 项必须存在且第 2、3 项至少存在一项；留空时默认全部检查项按「且」组合，兼容旧规则按原 `relation` 组合。
- 每条检查项可单独选择匹配方式：`包含`（按配置原文包含匹配，区分大小写）/ `正则`（多行正则匹配），默认 `正则`。
- 保存时校验：整份配置规则至少一个步骤、每步至少一条检查项；配置块规则至少一个分支，每个分支的判断条件必填且仅支持单行（正则必须合法）并至少配置一条检查项；所有组合表达式语法合法且引用的检查项序号在范围内（并要求覆盖全部检查项，避免漏用检查项）、配置块起始条件必填、正则表达式必须合法。

**配置来源**

- 实时抓取：通过 SSH 读取设备当前运行配置（准确，但受设备可达性与耗时影响）。
- 最近备份：使用设备最近一次备份内容（速度快，但可能不是最新配置）。
- 自动回退：实时抓取失败且存在备份时回退到最近备份；无备份时回退到实时抓取；两种方式都不可用才标记为异常。发生回退时结果会标注实际来源、回退原因与提示（列表消息与详情展开均可看到）。

**执行与结果**

- 选择规则、配置来源与目标设备后立即执行，后台逐台检查并实时更新进度；检查记录列表进度条与详情进度均显示数字百分比。
- 记录每台设备的通过 / 未通过 / 异常状态，以及每个步骤、每条检查项的命中或缺失明细（配置块检查同时记录每个配置块、每个分支判断条件是否命中及已执行分支的检查项明细）；未通过的步骤 / 分支会直接给出缺失内容预览，配置块检查会给出具体未通过块、未命中分支或缺失配置预览。
- 检查记录长期保存，列表先关键词后状态，支持查询 / 重置，操作统一为「详情 / 编辑 / 删除」：编辑复用发起检查弹窗并回显规则、来源与目标设备（旧记录未保存 `device_ids` 时从检查结果推导），保存后直接重新执行；删除仅允许非执行中的记录。详情统一从右侧抽屉打开（与采集 / 批量下发 / 传输详情一致），结果表格支持「条/页」与「跳转」分页；每 5 秒自动刷新期间保留结果行展开状态，且同一时间只允许展开一行；规则删除后历史记录保留（记录中的 `rule_id` 置空）。
- 规则支持新建、编辑（整体替换步骤 / 分支判断）和删除，规则列表支持按名称关键词过滤并提供查询 / 重置；检查规则不再保存说明字段，列表与编辑弹窗均不展示说明；执行、规则变更与删除均写入系统日志（`config_check.*`）。

### 6. 配置对比

- 备份来源：手动、下发前、定时。
- 勾选任意两份备份对比；设备管理页提供“配置比对”入口，可跨设备选择。
- 对比结果由后端返回结构化行数据，前端渲染为并排视图：
  - 左右行号、同步滚动；
  - 新增绿色、删除红色、修改黄色；
  - 行内字符级差异高亮；
  - 默认展开全部差异内容，自动换行；
  - 顶部展示两份备份的设备、时间、来源与大小。
- 单份备份可直接下载为 `.cfg`，下载动作写系统日志。
- 支持跨设备对比，但会提示结构可能不可比。

### 7. 文件传输

- 页面通过「新建传输」按钮打开弹窗填写参数，不再把表单平铺在列表上方。
- 支持 FTP / SCP / SFTP / TFTP 上传与下载。
- SFTP / SCP 使用独立 paramiko SSH 客户端建立传输连接，只打开 SFTP 子系统或 SCP 执行通道，不再复用 Netmiko 交互式 shell 连接，避免部分设备（如华为）单连接通道限制导致 `Unable to open channel.` / `Channel closed.`；连接前自动启用旧设备 SSH 算法兼容。FTP / TFTP 保持各自协议实现。
- 远端路径默认按用户填写原样透传；锐捷 RGOS 设备填写的 `flash:/config.text` 等 CLI 路径会被设备 SSH shell 的工作目录 /data 拼成 `/data/flash:/config.text`，因此锐捷设备会自动转换为真实文件系统路径 `/data/flash/config.text`（上 / 下载均按独立连接依次尝试 `/data/flash/...`、`/data/...`、`flash/...`、相对路径与原始路径，避免设备在首个路径报错后关闭连接导致后续重试出现空错误）；其他厂商不改写用户填写的路径。
- SFTP 通道打开失败时会给出明确提示，需确认设备已开启 SFTP 服务且当前账号具备 SFTP 权限，设备不支持 SFTP 时可改用 SCP。
- 传输超时：SFTP / SCP 通道统一设置空闲超时（无任何收发即超时），默认 10 秒，可在「系统设置 → 设备连接 → 文件传输超时」调整；设备在传输途中掉线时目标会失败并提示「传输超时：X 秒内设备无响应，可能已中途掉线」，不会永久阻塞。
- 切换协议时自动填入默认端口（FTP 21 / SCP、SFTP 22 / TFTP 69），端口可再手动调整；留空时后端按协议默认端口执行。
- 登录账号 / 登录密码为可选表单项，SFTP / SCP / FTP 可填写，密码使用 `CREDENTIAL_KEY` 加密保存且接口不回显；留空时沿用设备管理中为该设备配置的账号密码；TFTP 不需要账号密码。
- 上传文件由浏览器选择，后端接收后保存到作业目录；下载文件保存到服务端作业目录，可从页面下载。
- 列表操作统一为「详情 / 编辑 / 删除」：编辑复用新建弹窗并回显名称、协议、方向、设备、远程路径、端口、并发数与登录账号（登录密码留空沿用原密码），保存后直接重新传输；上传作业未重新选择文件时沿用原上传文件；删除仅允许非执行中的记录，同时清理作业目录中的中转文件。不再提供取消与重试操作。
- 失败原因可读：传输目标异常统一转换为可展示的错误文本（`EOFError`、连接超时等空消息异常会回退为异常类型说明），并记录完整堆栈到应用日志，详情目标表的分页表格中可查看每个设备 / 文件的失败原因。
- 大小校验：传输完成后校验实际文件大小，SFTP 额外校验远端与本地大小一致，FTP 在服务端支持 `SIZE` 时校验远端与本地大小一致，SCP 校验发送 / 接收字节数与声明大小一致，TFTP 校验块接收与本地写入大小一致；实际大小与预期不一致时目标标记为 `incomplete`（前端显示「文件不完整」）并记录实际与预期字节数，作业按成功 / 不完整汇总为相应状态。
- 中转文件清理：由「定时任务」中的「传输文件清理」任务执行，用户可自行配置 cron 表达式与保留天数（默认 3 天）。清理时删除已完成（含成功、部分成功、文件不完整、失败、取消）且超过保留天数的服务端作业目录中的中转文件，并清空记录中的本地路径，清理后详情页显示“文件已清理”，不再提供下载按钮。系统不会自动创建该任务；没有对应任务或任务未启用时，后端不会执行任何清理。
- 没有“任务”概念：创建后直接展示协议、远程路径、文件、并发数与每台设备的实时进度。
- 每个「设备 × 文件」独立记录已传输字节、文件大小和瞬时速率，而不是单一总进度条。
- 传输记录展示创建人；文件传输属于网络自动化模块，仅管理员可访问。

### 8. 定时任务

定时任务（模型 `ScheduledTask`，数据表 `scheduled_tasks` / `scheduled_task_targets` / `scheduled_task_runs`）支持 cron 表达式，类型为：

- `backup`：定时备份（按已选目标设备）
- `inspect`：定时巡检，可选择多个采集模板
- `save`：定时保存设备配置
- `transfer_cleanup`：传输文件清理，按 cron 周期删除超过保留天数（默认 3 天，可配置）的已完成上传 / 下载中转文件；不面向设备，无需选择目标设备
- `discover`：设备自动发现，配置扫描目标（单个 IP、CIDR 网段、IP 范围或主机名，支持换行 / 逗号分隔，不限制目标数量，网段按窗口惰性展开）、协议与端口（SSH 默认 22 / Telnet 默认 23 使用登录账号、密码与可选特权密码；SNMP 默认 161 使用团体名，字段 `discover_community`，加密保存且接口不回显）、以及并发数（字段 `discover_concurrency`，默认 32，内置上限 64；填写超过 64 时前后端都会自动按 64 保存和执行）。所有协议都必须选择设备区域（`discover_region`）与设备类型（`discover_device_type`），且必须属于环境变量配置的可选范围。SSH / Telnet 扫描成功后直接加入设备管理，设备管理登录协议、端口、账号、密码与特权密码沿用扫描字段；SNMP 需在任务中额外填写设备管理登录协议（`discover_login_protocol`，SSH / Telnet，默认 SSH）、端口（`discover_login_port`，默认 22）、登录账号（`discover_login_username`，必填）、登录密码（`discover_login_password`，必填，加密保存且接口不回显）与可选特权密码（`discover_login_enable_password`，加密保存且接口不回显）。协议还支持 `snmp+cli`（界面显示「SNMP + CLI」）：按 SNMP → SSH → Telnet 顺序逐级回退，任一级成功即停止；SNMP 阶段使用团体名（`discover_community`）和 SNMP 端口（沿用 `discover_port`，`snmp+cli` 下默认 161），SSH / Telnet 阶段共用同一套登录账号 / 密码 / 可选特权密码（`discover_username` / `discover_password` / `discover_enable_password`），相应的 SSH / Telnet 端口分别为 `discover_ssh_port`（默认 22）与 `discover_telnet_port`（默认 23），既用于对应阶段扫描，也作为命中后写入设备管理的登录端口。SNMP 报错、超时、无可用信息或返回信息但无法识别厂商均视为 SNMP 阶段失败并继续回退。设备加入设备管理时按实际成功通道保存登录方式：SNMP 命中与 SSH 命中均为 `ssh` + `discover_ssh_port`；Telnet 命中为 `telnet` + `discover_telnet_port`；`snmp+cli` 不再使用任务单独选择的 `discover_login_protocol` / `discover_login_port`（界面不展示该组字段，旧任务残留值执行时忽略）；三级全部失败时运行记录汇总三级失败原因。执行前仅按 IP 比对设备管理（`devices`），已存在的 IP 直接跳过、不再探测，主机名不参与比对；其余目标按并发数同时探测，SSH 通过 paramiko 交互式 shell、Telnet 通过原生 socket Telnet 会话登录，登录后根据 banner / 版本回显自动识别厂商（banner 无法识别时依次探测 `display version` / `show version`）；每次执行 SSH / Telnet（含 `snmp+cli` 在 SNMP 阶段失败后每次回退 SSH / Telnet 前）先通过原生 ICMP 原始套接字发送 3 个 ICMP Echo 包探测连通性（无法创建原始套接字时回退系统 `ping`），任一响应才继续后续端口探测与登录，3 个包均不通直接失败并返回 `<host> IP不通`、不再执行后续 SSH / Telnet，纯 SNMP 阶段不做 ping 检查；SNMP 读取 MIB-II 基础信息并遍历 ENTITY-MIB 实体表，识别厂商并获取设备名称、设备厂商、设备型号（型号优先取 chassis 实体）；不面向已登记设备，无需选择目标设备。扫描成功后直接把设备写入设备管理（`source=discovery`），识别不到厂商的设备记为加入失败；设备名称与已有设备重名时自动追加 `-重名` 后缀（如 `SW-01` → `SW-01-重名`，仍冲突递增 `-重名2`、`-重名3`…），不因重名丢弃设备；所有扫描失败与加入失败原因全部写入任务运行记录消息，不再截断条数

定时任务统一使用 cron 表达式配置执行周期，不再提供「执行周期」预设下拉及其相关逻辑；数据库中仅保存 cron 表达式字段，无独立周期字段。

所有类型的定时任务（备份 / 巡检 / 保存 / 传输文件清理 / 自动发现）均由调度检查创建运行记录后派发到后台执行（Celery 或本地线程），调度本身不等待耗时任务完成，也不会因为某个长时间任务阻塞其他到期任务；运行记录状态支持 `queued`（排队中）、`running`（执行中）、`success`、`partial`、`failed`，页面「立即执行」同样走后台派发并返回排队记录，通过自动刷新或运行记录查看最终结果。到期检查会原子推进 `next_run_at` / `last_run_at` 后再派发，避免 Celery beat 并发检查重复触发同一任务。

Celery 模式下由 beat 每分钟扫描一次；eager 开发模式使用进程内本地调度线程定时检查，也可手动调用接口或在 Celery 模式下使用。定时任务页面支持创建、编辑、启停、立即执行和查看运行记录。传输文件清理不会默认创建，只有用户新建并启用对应定时任务后才会执行；没有该任务时后端不做任何中转文件清理。

### 9. 业务工单

业务工单是 NetAuto 内的独立业务模块，复用 NetAuto 的登录、用户、角色、系统设置、系统日志与数据库，但使用独立的业务台账，不复用自动化 `devices` 表。

**数据与页面**

- 台账：`network_devices`（业务设备）与 `dhcp_servers`（DHCP 服务器），密码沿用 NetAuto 的 Fernet 加密，接口只返回 `has_password` / `has_enable_password`。
- 网络设备支持 SSH / Telnet 协议（字段 `protocol`，端口字段沿用 `ssh_port`），切换协议时前端自动填入默认端口 22 / 23；登录账号、登录密码、特权密码均为可选项，配置特权密码后下发前会先执行 `enable`。
- 模板：`command_templates`，`device_type` 表示命令类型（`deploy` 下发 / `undo` 撤销），`business_type` 表示申请类型。
- 工单：MAC 白名单、IP-MAC 绑定、国际网权限三张表，共用同一套审批 / 下发 / 撤销流程。
- 页面：仪表盘展示业务工单统计与待办；`业务工单` 菜单位于 `网络自动化` 之上，包含设备清单、工单申请、工单审批与命令模板（设备清单位于工单申请之上）。
- 工单申请：MAC 白名单 / IP-MAC 绑定 / 国际网权限合并为一个页面的三个标签页，标签页与 URL 查询参数 `tab` 同步，刷新或从仪表盘跳转后仍停留在对应工单类型；查询 / 重置 / 刷新 / 新增所在的操作区固定在标签页上方，切换标签时随当前类型同步。
- 页面交互：各菜单列表页统一使用页头筛选区（查询 / 重置）与右上角操作区（刷新，新建按钮位于最右侧），标签页使用 `page-tabs`，样式与网络自动化页面保持一致。
- 显示样式：设备清单、工单申请、工单审批及仪表盘待办中的「业务类型」统一使用与「楼栋/位置」一致的灰色小标签样式展示，命令模板的「申请类型」也采用相同标签样式。
- 标签页数量：设备清单的「网络设备清单 / DHCP服务器清单」标签后显示清单总数；工单申请的「MAC白名单 / IP-MAC绑定 / 国际网权限」标签后显示当前账号可见的工单总数；两者均不受筛选条件影响。设备管理页副标题显示「当前设备数量 N 台」，统计设备管理下的全部设备。

**权限（NetAuto RBAC）**

- `admin`（管理员）：拥有全部权限，可访问仪表盘、业务工单全部菜单、网络自动化、用户管理与系统管理。
- `approver`（审批用户）：登录后只能进入「业务工单 → 工单审批」，看不到仪表盘、工单申请、设备清单、命令模板、网络自动化、用户管理与系统管理；按系统设置中配置的模块审批人名单审批，名单为空时该角色可审批全部模块，`admin` 始终可审批。
- `viewer`（普通用户）：登录后只能进入「业务工单 → 工单申请」，只能看到并编辑自己的工单，不能审批、下发或删除。
- 前后端权限一致：上述菜单范围同时由前端路由守卫和后端接口角色校验保证，越权访问接口返回 403。

**流程与下发**

- 开启审批：提交 → `pending` → 审批通过 `approved` / 驳回 `rejected`；驳回后申请人或管理员可编辑并重新提交。
- 关闭审批：提交直接进入 `approved`。
- 下发前确认开启：管理员在 `approved` / `failed` 状态点击下发，先弹窗预览命令再确认；关闭时审批通过后自动下发（提交即自动下发的场景同样返回执行结果，失败会明确提示）。
- 目标匹配：MAC 白名单 / 国际网按「楼栋位置 + 业务类型」匹配网络设备；IP-MAC 绑定按「园区 + 业务类型」匹配 DHCP 服务器，并按 IP 与网段解析 Scope ID。
- 命令匹配：模板的 `business_type` + `device_type` + `model`（设备品牌型号 / DHCP 服务器型号）三者同时匹配；MAC 按模板 `mac_format` 转换后渲染 `{MAC}`。
- 网络设备统一通过 Netmiko 按 `protocol` 选择 SSH 或 Telnet 执行，并按设备清单「品牌型号」解析实际厂商（华为 / H3C / 思科 IOS / 思科 NX-OS / 锐捷 / 中兴 / Juniper）选择对应 Netmiko `device_type`；无法识别品牌型号厂商时返回明确失败原因，不再使用 paramiko 或原生 socket。配置了特权密码时，登录成功后先进入 enable 模式再执行命令。
- 删除 `deployed` 工单时尽力下发对应的 `undo` 命令；空下发结果强制标记为 `failed`，避免假成功。
- 导入导出：设备 / DHCP 台账支持 Excel 导入导出；设备导入导出列包含「协议 / 端口 / 登录账号 / 登录密码 / 特权密码」，账号与密码可为空，端口留空时按协议默认 22 / 23；三类工单在工单申请页对应标签下由管理员按当前状态 / 关键词导出 Excel（不受系统设置开关限制，始终可用）。
- 审计：台账、模板、工单提交 / 审批 / 驳回 / 下发 / 撤销 / 导入导出统一写入系统日志（`network.*`），可在系统日志页查看系统日志，并在「业务日志」标签页查看业务下发记录。

### 10. 设备区域 / 设备类型与导入导出

- 设备新增必填的「设备区域」「设备类型」下拉字段，选项分别来自环境变量 `DEVICE_REGIONS` / `DEVICE_TYPES`（英文逗号分隔），接口 `GET /api/automation/devices/options` 提供给前端；旧设备升级后这两个字段默认空串，编辑保存时必须重新选择。
- 设备列表展示设备区域 / 设备类型，并支持按区域、类型筛选；筛选条件同时作用于列表、设备 ID 查询与导出。
- 导入模板和导入文件包含「设备区域」「设备类型」必填列，导入时逐行校验非空且必须属于环境变量配置的可选范围；原有 Excel / CSV 导入仍支持。
- 导出去掉 CSV，提供两种模式（`GET /api/automation/devices/export?mode=merge|region`）：
  - 合并导出：生成 `设备清单.xlsx`（单个 sheet），包含设备区域 / 设备类型列。
  - 分区域导出：按设备区域生成多个 `{区域}.xlsx`，每个 Excel 内按设备类型拆分 sheet，统一打包为 `设备清单_分区域.zip`。
- 旧设备如果尚未补选区域或类型，分区域导出时归入「未分类」；新建设备与导入设备均强制校验，正常不会出现该情况。
- 设备管理列表支持勾选多台设备执行批量操作：
  - 批量编辑：弹窗中可设置设备区域、设备类型、账号、密码、特权密码，其中区域 / 类型 / 账号 / 密码 / 特权密码均留空项保持不变，至少填写一项；后端校验区域与类型必须属于环境变量配置范围，账号非空时统一覆盖，密码与特权密码非空时重新加密写入；系统日志仅记录账号与密码是否变更，不写入明文或密文。
  - 批量删除：二次确认后批量删除所选设备。
- 定时任务自动发现加入的设备通过 `source=discovery` 标记来源（旧数据按描述前缀自动识别），编辑时设备名称与型号均可修改，后端不再限制型号修改，其他字段同样可正常修改。

### 11. 设备自动发现

- 自动发现仅通过「定时任务」中的「设备自动发现」类型配置和执行，设备管理页不再提供自动发现标签页，也不再有手动批量加入弹窗。
- 扫描目标不限数量，CIDR 网段与 IP 范围按配置的并发数 N（默认 32，最大 64）并探测，最多保留 2N 个待处理任务的滑动窗口惰性展开，不会预先生成完整 IP 列表，填写超大网段时扫描耗时相应增加。
- 扫描前仅按 IP 比对设备管理（`devices`）中的管理地址；目标 IP 已存在时直接跳过不探测，主机名不参与比对，任务结果消息中会显示跳过的数量。
- 扫描支持 SSH（paramiko 交互式 shell，登录后根据 banner / 版本回显自动识别厂商，配置特权密码时先进入 enable 模式）、Telnet（原生 socket Telnet 会话，复用同一套厂商识别与命令探测逻辑；banner 无法识别厂商时依次探测 `display version` / `show version`）与 SNMP v2c（标准库实现 GET / GETNEXT / GETBULK，不新增依赖；通过通用设备名称 OID（SNMPv2-MIB::sysName.0，`1.3.6.1.2.1.1.5.0`）获取设备名称，同时读取 sysDescr / sysObjectID，并遍历 ENTITY-MIB entPhysicalTable（entPhysicalClass / entPhysicalModelName / entPhysicalDescr / entPhysicalName / entPhysicalContainedIn）按实体索引合并，优先选择 entPhysicalClass=3（chassis）实体获取设备型号并过滤 N/A、unknown 等占位值，chassis 实体型号为空时支持从各厂商实体描述与 sysDescr 首行解析完整型号（覆盖华为（含 YunShan OS / CloudEngine）、H3C、思科 IOS / NX-OS、锐捷、中兴、Juniper，如 Cisco WS-C4500X-16、华为 S5735-L48T4X-A2、CloudEngine S8700-6）；型号回退顺序为 chassis 实体型号 → sysDescr / 实体描述解析 → 背板/容器/堆叠实体型号 → 旧版索引 1 的 entPhysicalModelName；遍历优先使用 GETBULK，设备返回错误状态（如不支持 GETBULK）时回退 GETNEXT，ENTITY-MIB 遍历失败或超时不影响基础信息发现；按 sysDescr / 主实体描述关键字或 sysObjectID 企业编号识别厂商；自动发现仅获取设备名称、设备厂商、设备型号，不再采集序列号；批量 GET 遇到设备返回错误状态（如 genErr）时自动降级为逐个 OID 查询并忽略不支持的可选 OID，避免 ENTITY-MIB 缺失导致整批失败）；支持厂商与设备管理内置驱动一致（华为 VRP、华三 Comware、思科 IOS / NX-OS、锐捷 RGOS、中兴 ZXROS、Juniper Junos）。
- SSH / Telnet 自动发现（含 `snmp+cli` 在 SNMP 阶段失败后每次回退 SSH / Telnet 前）每次建立连接前先通过原生 ICMP 原始套接字发送 3 个 ICMP Echo 包探测 IP 连通性（无法创建原始套接字时回退系统 `ping`，避免低完整性进程调用 `ping` 子进程被系统拒绝而误报不通），任一包有响应才执行后续端口探测与登录；3 个包均无响应时直接失败并返回 `<host> IP不通`，不再执行 SSH / Telnet 连接。纯 SNMP 阶段不执行该 ping 检查；Docker 后端镜像已安装 `iputils-ping` 作为回退，非 Docker 部署需保证系统 `PATH` 中可执行 `ping` 命令。
- SSH / Telnet 型号发现增强：识别厂商后主动发送关闭分页与设置终端宽度命令（华为 `screen-length 0 temporary` / `screen-width 512`，华三 `screen-length disable` / `screen-width 512`，思科 / 锐捷 `terminal length 0` / `terminal width 512`，中兴 `terminal length 0`，Juniper `set cli screen-length 0` / `set cli screen-width 512`），设备不支持的命令报错忽略；SSH 交互式 shell 使用 vt100 与 512 宽终端，读取回显时清理 ANSI 转义与终端控制字符，按登录后实际提示符精确匹配命令结束（宽松提示符仅作兜底），分页提示覆盖 `---- More ----`、`<--- More --->`、`--More--`、`---(more)---`、`---(more N%)---`、`Press any key` 等并按累计回显自动翻页。型号采集改为厂商命令链，前一条命令解析不到型号时继续执行后续命令，命中型号即停止：华为 / 华三 `display version` → `display device` → `display device manuinfo`；思科 IOS / NX-OS `show version` → `show inventory` → `show module`；锐捷 `show version` → `show version slots` → `show inventory`；中兴 `show version` → `show card` → `show inventory`；Juniper `show version` → `show chassis hardware`。型号解析使用登录 banner 与全部命令回显做多来源候选打分：显式字段（`DEVICE_NAME`、`Board Type`、`System description`、`Device Type`、`Model`、`PID`、`Model Number`、`Chassis` 等）优先，其次厂商硬件行，再次通用整行，版本串中的系列名仅作兜底；`show inventory` 优先取机框 PID 避免光模块 / 电源干扰，过滤 N/A、unknown 等占位值，同来源优先更长的完整型号；兼容锐捷不带 `RG-` 前缀的型号（如 `System description : S5750C-28GT4XS-H`）、括号描述中的带空格型号（如 `System description : Ruijie Full ... (S2952G-E V3) By Ruijie Networks`、`Slot 0 : S2952G-E V3`、`show version slots` 模块表），以及华为 `AirEngine` / `NetEngine` / `CloudEngine`、华三 `MSR` / `SecPath` 等中间带空格的型号。
- SNMP + CLI 混合发现（`discover_protocol='snmp+cli'`，界面选项「SNMP + CLI」）：每个目标优先尝试 SNMP v2c，SNMP 报错、超时、无可用信息或返回信息但无法识别厂商时回退到 SSH，SSH 也失败后再回退到 Telnet；任一级成功即停止后续尝试，返回实际成功的通道。SNMP 使用 `discover_port`（该模式下默认 161）与团体名 `discover_community`（加密保存且接口不回显）；SSH / Telnet 使用 `discover_ssh_port`（默认 22）/ `discover_telnet_port`（默认 23），并共用同一套 `discover_username` / `discover_password` / 可选 `discover_enable_password`。设备加入设备管理时按实际成功通道决定登录方式：SNMP 命中与 SSH 命中均保存为 `ssh` + `discover_ssh_port`，Telnet 命中保存为 `telnet` + `discover_telnet_port`，分别沿用 SSH / Telnet 单协议的凭据写入逻辑；登录账号、密码、特权密码三级共用同一套。`snmp+cli` 不单独选择登录协议 / 登录端口（与 SSH / Telnet 端口重复），表单中仅保留 SNMP 端口（`discover_port`，默认 161）、SSH 端口（`discover_ssh_port`，默认 22）、Telnet 端口（`discover_telnet_port`，默认 23）与团体名；「登录账号 / 登录密码 / 特权密码」一行对 SSH、Telnet、SNMP + CLI 均显示（仅纯 SNMP 使用下方专属的设备管理登录凭据）。旧任务中残留的 `discover_login_protocol` / `discover_login_port` 在 `snmp+cli` 下执行时不再读取。三级全部失败时该目标记为失败，运行记录消息中包含 SNMP、SSH、Telnet 三级的失败原因；并发数、跳过已存在 IP、厂商校验、重名后缀等规则与其他协议一致。
- 扫描成功后直接把设备写入设备管理：厂商、名称、型号取自发现结果；设备区域、设备类型取自任务配置（必填且必须在环境变量可选范围内）；SSH / Telnet 发现到的登录协议、端口、账号、密码与特权密码直接沿用，SNMP 发现到的设备使用任务中填写的设备管理登录协议、端口、账号、密码与可选特权密码（密码加密保存），SNMP + CLI 发现到的设备按实际成功通道保存登录协议与端口（见上条）。识别不到厂商或厂商不受支持的设备记为加入失败，不写入设备管理。
- 自动发现写入的新设备名称会去掉末尾的 `.test` 域名后缀（不区分大小写，仅影响新发现设备，不回溯修改设备管理已有记录，设备名称为空时仍回退管理地址）；设备名称与已有设备重名时自动追加 `-重名` 后缀（如 `SW-01` → `SW-01-重名`，仍冲突递增 `-重名2`、`-重名3`…，不超过设备名称长度上限），不因重名丢弃设备；同一任务一次运行内多台设备重名同样按该规则处理。
- 扫描结果不再保存到独立的自动发现结果表；扫描失败与加入失败（无法识别厂商、设备保存失败等）原因全部写入任务运行记录消息，不再只保留前 5 条。旧库升级时（首次启动检测到旧的 `discovered_devices` 表）会一次性清空旧版 `kind='discover'` 定时任务及其运行记录 / 目标设备并删除旧结果表，全新库不会触发；升级后新建的自动发现任务不受影响。「设备自动发现」任务保存时要求填写设备区域与设备类型；SNMP 任务保存时要求填写设备管理登录协议、端口（1-65535）、账号与密码（编辑时密码留空保持原值）；SNMP + CLI 混合任务保存时要求填写团体名（编辑时留空保持原值）、自动发现登录账号与登录密码（编辑时密码 / 特权密码留空保持原值），混合模式下的 SSH / Telnet 端口（同时作为命中后的设备管理登录端口，SNMP 命中按 `ssh` + SSH 端口加入）均为 1-65535 的整数；旧库升级时 `scheduled_tasks` 自动新增 `discover_ssh_port`（默认 22）与 `discover_telnet_port`（默认 23）两列。

### 12. 前端路由与标签页

- 网络自动化：`/automation/devices`、`/automation/templates`、`/automation/batch-deploy`、`/automation/transfers`、`/automation/collectors`、`/automation/config-check`、`/automation/scheduled-tasks`。
- 用户管理：`/users/local`（本地用户）、`/users/sync`（同步用户及 AD 域配置）；旧地址 `/system/users` 自动跳转到 `/users/local`。
- 系统管理：`/system/settings`、`/system/logs`。
- 业务工单：保持 `/network/apply`、`/network/approval`、`/network/devices`、`/network/templates`。
- 带标签页的页面使用 `?tab=` 记录当前标签，刷新、分享链接或浏览器前进 / 后退后仍停留在同一标签：`/automation/collectors?tab=tasks|templates`、`/automation/config-check?tab=runs|rules`、`/system/settings?tab=<分组键>`、`/system/logs?tab=audit|business`（旧 `?tab=deploy` 自动兼容）、`/network/apply?tab=mac_whitelist|ip_binding|international`、`/network/approval?tab=<模块>`、`/network/devices?tab=device|dhcp`。
- 列表页统一为页头 / 筛选 / 分页固定，仅表格或日志内容区域滚动；各菜单页头搜索框 / 筛选框统一收敛为 150px（系统日志 240px），筛选与操作按钮间距统一为 4px 并消除 Element Plus 相邻按钮默认左边距叠加，页头操作按钮支持自动换行，避免设备管理等多筛选 / 多按钮页面挤压溢出；所有表格左右外边框固定贴齐容器，仅中间列分隔线可拖动调整（最后一列右侧外边框不可拖动），拖拽时同步调整相邻列使表格总宽度始终等于容器宽度，避免出现水平滚动或右侧留白；过宽时按最小列宽收缩；列宽按精确像素保存在浏览器 `localStorage`（键前缀 `netauto.table_column_widths.`），刷新或重新进入页面后按精确宽度恢复，业务日志等标签页中的隐藏表格在切换到该标签后自动恢复并重新铺满容器；分页大小同样保存在 `netauto.page_size.`；管理员调整好当前浏览器布局后访问隐藏地址 `/ui-save`（不在菜单显示，仅管理员可访问，旧的布局保存路由跳转已移除），页面会自动把当前浏览器全部列宽与分页大小写入数据目录下的 `ui_layout_defaults.json` 文件（默认 `backend/data`，项目启动时加载）作为全局默认值，版本号更新后所有用户刷新或切换页面都会强制覆盖本地记录并应用新默认值；系统日志页顶部搜索框、业务日志的告警级别筛选（全部级别 / 仅错误 / 仅信息，位于搜索框后、「查询」按钮前）与查询 / 重置放在刷新同行，由「系统日志」和「业务日志」两个标签页共用，关键词分别匹配系统日志的操作 / 用户 / 对象类型 / 详情 / IP 与业务日志的时间 / 级别 / 模块 / 操作人 / 设备 / 状态 / 命令 / 信息。业务日志表格参考系统日志风格，共 8 列：时间、级别、模块、操作人、设备、状态、命令、信息；操作人显示用户名，设备显示管理 IP 与端口（DHCP 服务器显示 IP），按页分页浏览，不再按行数截取。
- 命令模板列表的模板内容单行省略显示（悬停查看完整内容），新增 / 编辑弹窗短字段两列布局、模板内容整行显示 12 行。
- 早期的扁平地址（如 `/devices`、`/system-logs`）保留重定向，查询参数一并保留，历史书签不会失效。
- 登录后的默认入口按角色区分：管理员进入仪表盘 `/`，审批用户进入 `/network/approval`，普通用户进入 `/network/apply`；路由守卫会把越权访问重定向回当前角色的入口。

---

## 八、主要 API

API 按菜单分组为多层路径：网络自动化为 `/api/automation/*`，用户管理为 `/api/users/*`，系统管理为 `/api/system/*`，业务工单为 `/api/network/*`；认证与仪表盘保持 `/api/auth/*`、`/api/dashboard/*`。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/auth/login` | OAuth2 密码模式登录 |
| GET | `/api/auth/me` | 当前用户 |
| PUT | `/api/auth/profile` | 修改姓名 / 邮箱 |
| POST | `/api/auth/change-password` | 修改密码并返回新 Token |
| GET/POST | `/api/automation/devices` | 设备列表（支持 `q` / `vendor` / `region` / `device_type` 筛选）/ 新建 |
| POST | `/api/automation/devices/batch-update` | 批量修改设备区域 / 设备类型（只修改提交的非空字段） |
| POST | `/api/automation/devices/batch-delete` | 批量删除设备 |
| GET | `/api/automation/devices/options` | 获取环境变量配置的设备区域 / 设备类型选项 |
| GET | `/api/automation/devices/ids` | 按筛选条件获取设备 ID 列表 |
| GET | `/api/automation/devices/export` | 导出设备（`mode=merge` 合并导出 `设备清单.xlsx` / `mode=region` 分区域打包导出 zip；管理员包含明文设备密码） |
| GET | `/api/automation/devices/import-template` | 下载设备导入模板（含设备区域 / 设备类型必填列） |
| POST | `/api/automation/devices/import` | 导入设备（Excel / CSV，校验设备区域 / 设备类型必填且属于可选范围） |
| POST | `/api/automation/devices/danger-check` | 检查命令中的高危操作 |
| POST | `/api/automation/devices/{id}/exec` | 手工执行命令（不保存配置；某条命令返回设备报错或超时时立即终止后续命令并返回失败详情，保留已执行命令回显） |
| GET | `/api/automation/devices/{id}/config` | 读取当前配置 |
| POST | `/api/automation/devices/{id}/backup` | 立即手动备份 |
| GET/POST | `/api/automation/templates` | 配置生成模板列表 / 新建 |
| PUT | `/api/automation/templates/{id}` | 更新模板信息与当前模板内容 |
| POST | `/api/automation/templates/{id}/render` | 渲染预览 |
| POST | `/api/automation/batch-deploy` | 创建并立即执行批量下发 |
| POST | `/api/automation/batch-deploy/check` | 检查配置内容中的高危命令 |
| GET | `/api/automation/batch-deploy` | 批量下发记录 |
| GET | `/api/automation/batch-deploy/{id}` | 记录详情 + 逐设备结果 |
| PUT | `/api/automation/batch-deploy/{id}` | 编辑并重新执行 |
| DELETE | `/api/automation/batch-deploy/{id}` | 删除非执行中的下发记录 |
| GET | `/api/automation/batch-deploy/{id}/targets/{target_id}/log` | 下载单设备下发日志 |
| GET/POST | `/api/automation/transfers` | 文件传输列表（支持 `q` / `status` 查询）/ 创建（multipart 上传） |
| GET/PUT/DELETE | `/api/automation/transfers/{id}` | 传输详情 + 每台设备进度 / 编辑并重新执行（未重新选文件沿用原上传文件）/ 删除记录并清理作业目录 |
| GET | `/api/automation/transfers/{id}/targets/{target_id}/download` | 下载已下载到服务端的文件 |
| GET/POST | `/api/automation/scheduled-tasks` | 定时任务列表 / 新建 |
| PUT/DELETE | `/api/automation/scheduled-tasks/{id}` | 更新 / 删除定时任务 |
| POST | `/api/automation/scheduled-tasks/{id}/run` | 立即执行定时任务 |
| GET | `/api/automation/scheduled-tasks/{id}/runs` | 定时任务运行记录 |
| GET/POST | `/api/automation/collectors` | 采集模板列表 / 新建（含多厂商变体） |
| PUT/DELETE | `/api/automation/collectors/{id}` | 更新 / 删除采集模板（保留历史采集结果） |
| POST | `/api/automation/collectors/validate-textfsm` | 校验 TextFSM 模板语法（采集模板保存前调用） |
| POST | `/api/automation/collectors/extract-textfsm-headers` | 解析 TextFSM 模板并返回表头字段列表 |
| GET/PUT | `/api/automation/collectors/header-mapping` | 读取所有采集模板的 TextFSM 表头字段与中文映射 / 保存全局中英映射并同步到各厂商变体 |
| GET | `/api/automation/collectors/vendors` | 支持的厂商列表 |
| POST | `/api/automation/collectors/tasks` | 创建并立即执行信息采集 |
| GET | `/api/automation/collectors/tasks` | 采集记录列表 |
| GET | `/api/automation/collectors/tasks/{id}` | 采集详情 + 运行结果 |
| PUT/DELETE | `/api/automation/collectors/tasks/{id}` | 编辑并重新执行 / 删除采集记录及关联结果 |
| GET | `/api/automation/collectors/tasks/{id}/export` | 导出采集结果 Excel（.xlsx） |
| GET | `/api/automation/collectors/runs` | 全部采集运行记录 |
| GET | `/api/automation/collectors/{id}/runs` | 单个采集模板的运行记录 |
| GET | `/api/automation/collectors/{id}/runs/{run_id}/log` | 下载单次采集日志 |
| GET/POST | `/api/automation/config-check/rules` | 配置检查规则列表 / 新建 |
| GET/PUT/DELETE | `/api/automation/config-check/rules/{id}` | 查看 / 更新（整体替换步骤）/ 删除规则 |
| POST | `/api/automation/config-check/runs` | 创建并立即执行配置检查 |
| GET | `/api/automation/config-check/runs` | 检查记录列表（支持状态 / 关键词） |
| GET/PUT/DELETE | `/api/automation/config-check/runs/{id}` | 检查详情（含逐设备明细）/ 编辑并重新执行 / 删除记录 |
| GET | `/api/automation/backups` | 备份列表 |
| GET | `/api/automation/backups/diff` | 任意两份备份的结构化 diff |
| GET | `/api/automation/backups/{id}/download` | 下载单份配置 |
| GET | `/api/system/settings/public` | 前端公共设置 |
| GET/PUT | `/api/system/settings` | 系统设置（管理员）；保存 `file_server.*` 配置后立即应用 FTP/TFTP 服务，响应附带 `file_server` 最新运行状态 |
| GET | `/api/system/settings/file-server/status` | 获取内嵌 FTP/TFTP 服务运行状态（管理员） |
| GET/PUT | `/api/system/settings/layout-defaults` | 读取全局默认布局（登录用户）/ 保存全局默认布局（管理员，文件存储于 `backend/data/ui_layout_defaults.json`） |
| GET | `/api/system/settings/system-info` | 系统信息（管理员） |
| GET | `/api/system/log-files/info` | 日志目录与轮转配置（管理员） |
| GET/POST | `/api/users/local` | 本地用户列表（支持 `q` 查询）/ 新建本地用户（管理员） |
| PUT/DELETE | `/api/users/local/{id}` | 更新（角色、启用状态、重置密码等）/ 删除本地用户（管理员，仅限本地账号） |
| GET | `/api/users/sync` | 同步用户列表（支持 `q` 查询，管理员） |
| GET/PUT | `/api/users/sync/config` | 读取 / 保存 AD 域（LDAP）同步配置（管理员）；绑定密码加密保存且不回显明文；含多选同步范围 `sync_ous` / `sync_groups` / `sync_users` |
| GET | `/api/users/sync/browse` | 只读浏览 AD 目录的 OU / 容器 / 组 / 用户明细（管理员，`dn` 为空时浏览 Base DN，限制在 Base DN 范围内），供可视化树选择同步范围 |
| POST | `/api/users/sync/run` | 立即执行 AD 域同步（管理员），按同步范围取并集并返回新增 / 更新 / 停用 / 删除范围外 / 跳过同名本地账号统计 |
| POST | `/api/users/sync/batch-update` | 批量修改平台同步用户的角色 / 启用状态（管理员，仅平台记录，不修改 AD 域） |
| POST | `/api/users/sync/batch-delete` | 批量删除平台同步用户的本地记录（管理员，仅平台记录，不删除或修改 AD 域账号） |
| GET | `/api/dashboard/summary` | 仪表盘统计 |
| GET | `/api/system/logs` | 系统日志（支持 `q` 统一搜索操作 / 用户 / 对象类型 / 详情 / 客户端 IP，空格分隔多个关键词时需全部命中，保留 `action` / `username` 兼容参数） |
| GET/POST | `/api/network/devices` | 网络设备台账（管理员） |
| PUT/DELETE | `/api/network/devices/{id}` | 更新 / 删除网络设备 |
| GET | `/api/network/devices/locations` | 设备楼栋 / 位置标签 |
| GET | `/api/network/devices/business-types` | 设备业务类型去重 |
| GET/POST | `/api/network/dhcp-servers` | DHCP 服务器台账（管理员） |
| PUT/DELETE | `/api/network/dhcp-servers/{id}` | 更新 / 删除 DHCP 服务器 |
| GET | `/api/network/dhcp-servers/campuses` | DHCP 服务器所属园区 |
| GET | `/api/network/dhcp-servers/business-types` | DHCP 业务类型去重 |
| GET/POST | `/api/network/command-templates` | 命令模板（支持 `q` 查询，管理员） |
| PUT/DELETE | `/api/network/command-templates/{id}` | 更新 / 删除命令模板 |
| GET/POST | `/api/network/mac-whitelist` | MAC 白名单工单列表 / 提交 |
| GET/POST | `/api/network/ip-binding` | IP-MAC 绑定工单列表 / 提交（提交时自动解析 Scope） |
| POST | `/api/network/ip-binding/resolve-scope` | 试解析 IP 对应的 DHCP 服务器与 Scope ID |
| GET/POST | `/api/network/international` | 国际网权限工单列表 / 提交 |
| GET | `/api/network/{module}/pending-approval` | 待审批工单 |
| POST | `/api/network/{module}/{id}/approve` | 审批通过 / 驳回 |
| GET | `/api/network/{module}/deploy-preview/{id}` | 下发预览（管理员） |
| POST | `/api/network/{module}/deploy/{id}` | 确认下发（管理员） |
| POST | `/api/network/{module}/retry/{id}` | 重试下发失败工单 |
| PUT/DELETE | `/api/network/{module}/{id}` | 编辑被驳回工单 / 删除工单 |
| POST | `/api/network/{module}/batch-delete` | 批量删除工单 |
| GET | `/api/network/stats` | 业务工单统计 |
| GET | `/api/network/my-requests` | 我的工单申请 |
| GET | `/api/network/pending-tasks` | 待办（审批 / 下发） |
| GET | `/api/network/business-logs` | 读取（支持 `q` 搜索、`level` 级别筛选、`page` / `page_size` 分页，管理员） |
| POST | `/api/network/import/{kind}` | 导入台账（设备 / DHCP，Excel / CSV） |
| GET | `/api/network/export/{kind}` | 导出台账或工单（Excel，支持状态 / 关键词筛选） |

完整 OpenAPI 见 `/api/docs`。

---

## 九、安全与可靠性

- 设备密码使用 **Fernet 对称加密** 存储，每台设备独立保存账号、密码和特权密码；生产必须固定独立的 `CREDENTIAL_KEY`，否则更换 `SECRET_KEY` 后旧密码无法解密。
- 密码使用 PBKDF2-SHA256 哈希存储，JWT 默认有效期 12 小时。
- 修改密码 / 管理员重置密码后递增 `token_version`，旧 JWT 立即失效。
- 模板渲染运行在 Jinja2 沙箱中，禁止任意代码执行。
- 批量下发可按任务开启下发前自动备份 + 失败尽力回滚 + 设备级互斥锁 + 并发上限。
- **高危命令检查**：后端提供危险命令扫描接口，前端在下发和执行前二次确认；确认后允许继续。
- 设备、模板、系统设置、配置下载等敏感操作写系统日志。
- 执行记录（批量下发、信息采集、文件传输、备份、调度运行）仅管理员可查看，列表与详情统一展示创建人。
- 生产环境启动前强制检查默认密钥、CORS 和 Mock 开关。
- 部署到生产前请修改：`SECRET_KEY`、`CREDENTIAL_KEY`、`POSTGRES_PASSWORD`，并限制 CORS。

---

## 十、面向 500~5000 台设备的部署建议

1. **PostgreSQL + 多 Celery worker**：按机房 / 厂商拆队列，worker 并发按设备性能调优。
2. **Redis 设备锁**保证跨 worker 互斥。
3. **连接与超时**：通过系统设置控制总并发和超时，批量任务使用滚动批次。
4. **大对象存储**：备份记录（用于配置对比）可改存 MinIO / 对象存储；采集原始输出已落文件，数据库只存索引与结构化结果。
5. **可观测性**：任务 / 设备指标接入 Prometheus，日志集中采集。
6. **高可用**：API 与 worker 无状态化，数据库主从，Redis Sentinel / Cluster。
7. **权限细化**：设备级数据权限、审批流。
8. **数据库迁移**：当前使用 `create_all` 自动建表，生产建议引入 Alembic。

---

## 十一、已知限制与路线图

已完成：

- 设备资产、设备级账号密码加密、多厂商 SSH / Telnet 驱动
- 设备自动发现：定时任务按 IP / 网段 / 范围通过 SSH / Telnet / SNMP v2c 扫描，SNMP + CLI 混合模式按 SNMP → SSH → Telnet 逐级回退，扫描成功后直接把设备加入设备管理
- 设备 Excel / CSV 导入、合并导出 / 分区域导出（管理员导出明文密码，账号密码直接写入设备记录）
- 模板内容自动识别变量、渲染预览、复制渲染结果、直接更新当前内容
- 批量下发填写配置内容后执行（创建即执行、并发 / 设备命令报错即停 / 备份 / 日志；列表操作详情 / 编辑 / 删除，编辑保存后重新执行）
- 文件传输：FTP / SCP / SFTP / TFTP 上传下载，通过「新建传输」按钮弹窗填写参数，浏览器选择文件，按设备与文件展示实时进度和速率；列表操作详情 / 编辑 / 删除，编辑保存后重新执行（上传未重选文件沿用原文件），传输完成后校验文件大小并展示可读失败原因；可在「定时任务」中创建「传输文件清理」任务，配置 cron 表达式与保留天数（默认 3 天）定时清理服务端上传 / 下载中转文件
- 信息采集：选择模板与设备后直接执行；一个模板可按厂商维护多套“命令 + TextFSM”；「中英映射表」按 TextFSM 模板表头字段自动生成并填写中文名称（不显示表头行、英文表头右对齐、列宽可拖拽并持久化）；列表操作详情 / 编辑 / 删除并额外保留 Excel，编辑保存后重新执行，结果仅导出 Excel
- 配置检查：规则支持整份配置与配置块两种类型，配置块按起止条件（包含 / 正则）提取（块内容含起止行）并逐块按分支判断检查：每个分支由一条判断条件（仅用于判断块内是否存在某段配置）和多条检查项组成，块内命中任意一个分支即视为正常，可定位具体接口未通过分支及缺失配置；整份配置的步骤与配置块分支检查项均支持用序号表达式自定义「且 / 或 / 非」组合（如 1 and (2 or 3)，留空默认全部且），每项可选「包含 / 正则」，配置可实时抓取或取最近备份，保存执行历史与逐块 / 逐分支 / 逐项命中明细
- 配置对比任意两份备份的差异，并排差异视图，设备管理提供“配置比对”入口
- 系统设置中心（运行期配置 + 公共设置）
- 日志文件化：应用日志按时间 / 大小轮转，下发 / 采集 / 系统日志按日期目录保存，所有类型统一按保留文件数自动清理
- 账号中心（修改资料 / 修改密码 / 强制改密 / 旧 Token 失效）
- 分组侧边菜单（宽度 180px，同一时间只展开一个一级菜单；浏览器宽度 ≤ 768px 时自动隐藏，通过页头菜单按钮以浮层展开）、仪表盘与业务工单 / 网络自动化 / 用户管理 / 系统管理二级菜单；用户管理含本地用户与 AD 域同步用户
- 批量下发通过「新建下发」按钮弹窗填写参数，页面直接展示下发记录，支持批量选择目标设备，设备模糊搜索与批量选择
- 信息采集通过「新建采集」按钮弹窗填写参数，页面直接展示采集记录，支持多选设备与模板
- 定时任务：自动备份 / 自动巡检 / 自动保存 / 传输文件清理 / 设备自动发现，自动巡检可多选采集模板，支持多设备目标、定时执行与运行记录
- 执行记录统一展示并记录创建人：批量下发、信息采集、文件传输、备份与调度运行记录仅管理员可查看
- 高危命令检查开关、提交前二次确认
- 业务工单：独立网络设备 / DHCP 台账、命令模板、MAC 白名单 / IP-MAC 绑定 / 国际网权限三类工单（合并为工单申请页的三个标签页），按模块配置审批与下发确认、SSH / Telnet / PowerShell 下发、删除已生效工单自动撤销、台账 / 工单导出、业务日志
- 系统日志、RBAC、仪表盘
- 前后端分离开发与 Docker Compose（Nginx + API + Worker + Beat）

待完善：

- 批量下发补充标签目标选择与 SSE 实时日志
- 文件传输目录级上传
- 基于厂商 `configure replace` / candidate config 的精确 diff 与原子回滚
- NETCONF / RESTCONF / SNMP 驱动
- CSV / Excel 批量变量与按设备差异化变量
- 合规检查、配置漂移告警
- Alembic 迁移、对象存储、Prometheus 指标
- 配置内容脱敏查看 / 下载权限细分

---

## 十二、开发约定

- 所有接口以 `/api` 为前缀，错误统一返回 `{ "detail": "..." }`。
- 新增业务逻辑优先放 `app/services`，路由层只做参数校验与权限控制。
- 新增厂商驱动后，把元数据补进 `VENDORS` 与 README 的厂商表。
