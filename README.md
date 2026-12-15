# NetAuto 网络自动化平台

面向网络设备的 Web 自动化平台：**设备资产管理 + 配置生成 + 批量下发 + 文件传输 + 信息采集 + 配置检查 + 配置对比 + 自动任务 + 业务工单（MAC 白名单 / IP-MAC 绑定 / 国际网权限）+ 系统日志 / RBAC**。

当前采用 **前后端分离** 架构：

- 后端 FastAPI 只提供 `/api` 接口，不再托管前端静态文件。
- 开发环境由 Vite 提供页面和热更新。
- 生产环境由独立 Nginx 容器托管构建产物，并反向代理 `/api` 到后端。

平台不再自动生成演示数据，也不再内置“一键演示”流程。首次启动只创建初始管理员，默认密码会强制首次登录修改。Mock 驱动默认关闭，仅用于测试。

---

## 一、功能概览

| 模块 | 能力 |
| --- | --- |
| 设备资产 | 单台设备独立账号 / 密码 / 特权密码（Fernet 加密），SSH / Telnet 协议切换自动填入默认端口 22 / 23，按厂商与状态筛选，连通性测试，在线状态记录，标签与站点，Excel / CSV 导入导出 |
| 配置生成 | Jinja2 模板内容，自动识别变量（按首次出现顺序），渲染预览，复制渲染结果，生成并保存配置，保存时直接更新当前内容 |
| 批量下发 | 读取配置生成中已保存的配置 / 原始配置，单台 / 批量目标设备，设备模糊搜索与批量选择，创建即执行，下发前自动备份，差异预览，并发控制，失败即停，逐设备日志，取消 / 重试，高危命令提交前二次确认 |
| 文件传输 | 支持 FTP / SCP / SFTP / TFTP 上传与下载；浏览器选择本地文件，按「设备 × 文件」展示实时进度、文件大小与速率；切换协议自动填入默认端口（FTP 21 / SCP、SFTP 22 / TFTP 69），端口可自定义，可配置并发数 |
| 信息采集 | 选择采集模板与目标设备后直接执行；一个模板可按厂商维护不同命令 + TextFSM，采集时自动匹配设备厂商；结果支持导出 Excel / CSV |
| 配置检查 | 自定义检查规则，按步骤串联核对设备配置是否存在；步骤内检查项支持「且 / 或」，每项可选「包含」或「正则」；配置可实时抓取或取最近备份，读取失败自动回退到另一来源并标注回退原因，保存执行历史与逐项命中明细 |
| 配置对比 | 手动 / 下发前 / 定时备份，SHA256 变更标记，任意两份备份对比，Beyond Compare 风格并排差异，单份下载 |
| 自动任务 | 自动备份、自动巡检（可多选采集模板）、自动保存（厂商保存命令），支持多设备目标，定时执行、手动执行和运行记录 |
| 系统设置 | 设备超时、任务并发、备份保留、密码策略、日志轮转等运行期配置，保存后无需重启 |
| 日志管理 | 应用日志、下发日志、采集日志、系统日志写入 `logs/` 文件目录，按时间或大小轮转，所有日志类型统一按「保留历史文件数」自动清理 |
| 账号中心 | 个人资料、自助修改密码、管理员重置后强制改密、旧 JWT 自动失效 |
| 业务工单 | 独立的网络设备 / DHCP 服务器台账、命令模板、MAC 白名单 / IP-MAC 绑定 / 国际网权限三类工单（工单申请页三个标签页）；支持按模块开关审批与下发确认、SSH / Telnet / PowerShell 下发、删除已生效工单自动撤销、台账 Excel 导入与工单导出、下发预览与下发日志 |
| 平台能力 | 分组侧边菜单、JWT 登录、RBAC（管理员 / 审批用户 / 普通用户）、仪表盘、系统日志、Docker Compose 部署 |
**内置厂商驱动**：华为 VRP、华三 Comware、思科 IOS / NX-OS、锐捷 RGOS、中兴 ZXROS、Juniper Junos、Fortinet FortiOS、Palo Alto PAN-OS。Mock 模拟驱动默认关闭。

---

## 二、技术栈

- 后端：Python 3.11+（Docker 使用 3.12）+ FastAPI + SQLAlchemy 2.0 + Pydantic v2
- 设备交互：Netmiko（SSH / Telnet），驱动层可扩展 NETCONF / SNMP / RESTCONF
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
├── logs/                        # 应用 / 下发 / 采集日志（自动创建，不入库）
├── .env.example                 # 唯一的配置样例，复制为根目录 .env
├── docker-compose.yml
├── start_windows.bat            # Windows 开发启动
├── start_linux.sh               # Linux / macOS 开发启动
└── README.md
```

> 合并前的 `network-mgmt-platform/` 目录已归档，仅作历史参考，不再维护或部署；其业务能力已全部整合进本项目的 `network/*` 模块。详见该目录下的 `ARCHIVED.md`。

---

## 四、快速开始

### 方式 0：一键开发启动（推荐）

项目根目录提供两个开发脚本：

- `start_windows.bat`：Windows
- `start_linux.sh`：Linux / macOS

脚本会：

1. 检查 Python 3.11+ 和 Node.js / npm。
2. 创建 `.venv` 并安装后端依赖。
3. 如果根目录 `.env` 不存在，从 `.env.example` 复制一份。
4. 安装前端依赖。
5. 预置关键环境变量 `SECRET_KEY`、`CREDENTIAL_KEY`、`ADMIN_USERNAME`、`ADMIN_PASSWORD`（仅当外部未设置时生效，值可在脚本顶部修改）。
6. 同时启动后端 `uvicorn --reload` 和前端 `vite`。

不会生成任何演示数据。

> 启动脚本中的 `SECRET_KEY` / `CREDENTIAL_KEY` 优先于 `.env`，修改或轮换后已登录令牌会失效，已加密保存的设备密码将无法解密，请同步修改并妥善保管。`ADMIN_PASSWORD` 仅在管理员账号首次创建时生效，已有账号请使用下方的密码重置脚本。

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

1. 复制并填写生产环境变量：

```bash
cp .env.example .env
```

至少填写：

- `SECRET_KEY`：至少 32 位随机字符串
- `CREDENTIAL_KEY`：Fernet 密钥
- `ADMIN_PASSWORD`：首次管理员密码
- `POSTGRES_PASSWORD`：数据库密码（可留空，Compose 默认使用 `netauto`；生产环境建议填写强密码覆盖）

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

首次使用 `ADMIN_USERNAME / ADMIN_PASSWORD` 登录，系统会强制修改密码。

> `APP_ENV=production` 时，后端会检查 `SECRET_KEY`、`CREDENTIAL_KEY`、`ADMIN_PASSWORD`、CORS 和 Mock 开关。检测到默认值或不安全配置会直接拒绝启动。
>
> `POSTGRES_PASSWORD` 不填时 `docker-compose.yml` 内置默认值 `netauto`，也可以在根目录 `.env` 中填写强密码覆盖；它只在数据库数据目录首次初始化时生效，`./data/postgres` 已有数据时修改环境变量不会自动改数据库密码。
>
> `api`、`worker`、`beat` 通过 `env_file` 读取根目录 `.env`，因此超时、日志轮转、访问令牌有效期等未在 Compose 中显式覆盖的配置同样生效；Compose 的 `environment` 优先级更高，数据库 / Redis / 生产环境等关键项仍由 `docker-compose.yml` 控制。
>
> `api`、`worker`、`beat` 共用同一个后端镜像，并共享宿主机 `./data/app` 与 `./logs` 目录（容器内 `/app/data`、`/app/logs`）；日志不会写入数据库。备份时请同时备份 `./data`（PostgreSQL / Redis / 应用数据）和 `./logs`。Celery Beat 的调度状态文件保存在 `./data/app/celerybeat-schedule`，容器重建后不会丢失进度。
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
uvicorn app.main:app --reload --port 8000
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
- 根据 `ADMIN_USERNAME / ADMIN_PASSWORD` 重新创建初始管理员。
- 不会生成任何演示业务数据。

如需同时清理 `logs/` 日志目录：

```bash
python -m scripts.reset_database --yes --clear-logs
```

执行前请确认不需要保留现有数据。

### 重置管理员密码（保留数据）

忘记管理员密码或需要强制重置时：

```bash
cd backend
# Windows
..\.venv\Scripts\python.exe -m scripts.reset_admin_password
# Linux / macOS
../.venv/bin/python -m scripts.reset_admin_password

# 使用根目录 .env 中的 ADMIN_USERNAME / ADMIN_PASSWORD；也可临时指定新密码：
# ..\.venv\Scripts\python.exe -m scripts.reset_admin_password --password Huawei@123
```

该脚本只重置管理员密码并取消“首次登录强制改密”，不会删除任何业务数据；重置后该账号已签发的旧 Token 立即失效。

### 关于 Mock 驱动

Mock 驱动仅用于本地测试和冒烟测试，默认关闭：

```env
ENABLE_MOCK_DRIVER=false
```

需要测试时在根目录 `.env` 中临时改为 `true`，重启后端即可在设备厂商列表中看到 Mock。生产环境开启会被启动校验拒绝。

---

## 五、系统设置

系统设置保存在数据库 `system_settings` 表，环境变量提供默认值。修改后约 3 秒内生效，无需重启服务。

| 分组 | 配置项 | 说明 |
| --- | --- | --- |
| 设备连接 | 连接超时 | SSH / Telnet 建立连接超时 |
| 设备连接 | 命令超时 | 单条命令读取超时 |
| 设备连接 | 配置超时 | 读取 / 下发 / 保存完整配置超时 |
| 设备连接 | 最大设备并发 | 批量任务共享的连接并发上限 |
| 设备连接 | 兼容旧设备 SSH 算法 | 为 paramiko 补回 SHA-1 系列 KEX 和 ssh-rsa，兼容只支持旧算法的老固件设备 |
| 任务执行 | 默认并发数 | 批量下发时默认填入的并发数 |
| 任务执行 | 默认失败即停 | 批量下发时默认值 |
| 任务执行 | 下发前自动备份 | 实际下发前是否自动备份 |
| 页面刷新 | 批量下发轮询间隔 | 前端自动刷新间隔 |
| 页面刷新 | 信息采集轮询间隔 | 采集运行记录刷新间隔 |
| 页面刷新 | 仪表盘刷新间隔 | 仪表盘统计刷新间隔 |
| 日志轮转 | 轮转方式 | `time` 按时间 / `size` 按大小 |
| 日志轮转 | 时间轮转周期 | `midnight`、`H`、`D` 等 |
| 日志轮转 | 单文件大小上限 | 按大小轮转时使用，默认 10 MB |
| 日志轮转 | 保留历史文件数 | 所有类型日志统一保留的最近文件数量 |
| 备份保留 | 备份保留天数 | 0 表示不按天数清理 |
| 备份保留 | 每台设备保留份数 | 0 表示不按份数清理 |
| 安全 | 密码最小长度 | 修改密码和创建用户时使用 |
| 安全 | 新用户首次登录强制改密 | 新建用户后是否要求改密 |
| 业务工单 | MAC白名单需要审批 | 开启后提交进入待审批；关闭后直接进入待下发 |
| 业务工单 | IP-MAC绑定需要审批 | 开启后提交进入待审批；关闭后直接进入待下发 |
| 业务工单 | 国际网权限需要审批 | 默认开启；开启后提交进入待审批 |
| 业务工单 | 各模块下发前确认 | 开启时管理员下发前先预览命令；关闭时审批通过后自动下发 |
| 业务工单 | 各模块审批人 | 逗号分隔的用户名列表；留空表示 `approver` 角色可审批；`admin` 始终可审批 |
| 业务工单 | DHCP PowerShell 超时 | DHCP 保留命令通过 PowerShell 执行的最长等待时间 |

说明：

- `SECRET_KEY`、`CREDENTIAL_KEY`、`DATABASE_URL` 等启动级配置仍由 `.env` 管理，页面不提供修改。
- 设置页面还提供“系统信息”面板：版本、运行环境、任务模式、数据库类型、时区、设备数、备份数、Mock 开关、日志目录。
- `GET /api/system/settings/public` 返回前端需要的轮询间隔、密码策略和任务默认值；`GET/PUT /api/system/settings` 仅管理员可用。

### 日志文件与轮转

日志不再写入数据库，统一放在项目根目录 `LOG_DIR`（默认 `./logs`，Docker 中为 `/app/logs`）：

```text
logs/
├── app.log                                  # 应用运行日志，按时间或大小轮转
├── tasks/
│   └── 2026-12-11/
│       └── task_12/
│           └── target_34.log                # 单设备下发执行日志
└── collectors/
    └── 2026-12-11/
        └── collector_5/
            └── run_88.log                   # 单次采集原始输出
```

- 应用日志由 `TimedRotatingFileHandler` / `RotatingFileHandler` 负责轮转，参数可在系统设置“日志轮转”中修改，保存后立即重建 Handler。
- 下发、采集和系统日志按日期目录保存，数据库只存 `log_path`，前端详情页按需读取文件内容。
- 单设备下发日志、单次采集日志均可直接下载。
- 所有类型日志（应用日志、下发、采集、系统日志）统一按「保留历史日志文件数」清理：启动时清理一次，运行期间每小时检查一次，Celery Beat 也会投递 `logs.cleanup` 任务。
- Docker Compose 为 `api`、`worker`、`beat` 共享宿主机 `./logs` 目录（容器内 `/app/logs`），保证日志写入与页面下载一致。

---

## 六、账号与安全

- 右上角头像菜单提供“账号设置”，可修改姓名、邮箱和密码。
- 修改密码后 `token_version` 递增，其他设备上的旧 JWT 立即失效。
- 管理员新建用户或重置密码后，用户下次登录会被要求修改密码（可在系统设置中关闭新用户强制改密）。
- 初始管理员密码来自 `ADMIN_PASSWORD`；生产环境或使用默认密码时会强制首次登录修改。
- 密码使用 PBKDF2-SHA256（260,000 次迭代）哈希存储。
- 设备密码使用 Fernet 对称加密存储，接口不回传密码。
- 配置下载仅管理员可用，并写入系统日志。
- 生产环境启动前会校验默认密钥、默认管理员密码、通配符 CORS 和 Mock 开关。

---

## 七、核心设计

### 1. 设备驱动层

`app/drivers/registry.py` 维护厂商元数据（Netmiko 类型、默认端口、show 命令、保存命令、是否进入配置模式、提交命令），上层业务只依赖统一的 `BaseDriver`：

```text
connect / disconnect
send_command / send_config / save_config / get_config / restore_config
```

新增厂商通常只需要：

1. 在 `VENDORS` 中加一条元数据；
2. 如命令 / 配置模式特殊，在 `NetmikoDriver` 中补充处理；
3. 如果 Netmiko 不支持，实现新的 `BaseDriver` 子类并在 `create_driver` 中分发。

**旧设备 SSH 兼容**：paramiko 4 / 5 默认移除了 SHA-1 系列密钥交换和 `ssh-rsa` 主机密钥，连接老固件的华为、华三、锐捷、中兴设备时会报 `Incompatible ssh peer (no acceptable kex algorithm)`。`app/drivers/ssh_compat.py` 会把 `diffie-hellman-group14-sha1`、`diffie-hellman-group-exchange-sha1`、`diffie-hellman-group1-sha1` 以及 `ssh-rsa` 重新注册到 paramiko 并追加到偏好列表末尾（新算法仍然优先），由系统设置「设备连接 → 兼容旧设备 SSH 算法」控制，对应环境变量 `SSH_LEGACY_ALGORITHMS`（默认 `true`）。

该兼容层不只是 Netmiko 驱动使用：业务工单下发（`app/services/network/executor.py`）和文件传输（`app/services/transfer_service.py`）是直接用 paramiko 建连的，也会在每次连接前调用 `ensure_legacy_ssh_algorithms()` 按当前系统设置补回旧算法；API 进程启动时也会按环境变量预置一次。开关只在建立连接时生效，关闭后需重启后端进程才会彻底失效。

### 2. 配置生成

模板 = Jinja2 文本。保存后使用 Jinja2 AST 自动识别模板变量，渲染时按变量名直接填写；列表变量用英文逗号分隔。模板使用 `SandboxedEnvironment` + `StrictUndefined`，避免未定义变量静默产出错误配置。

渲染预览中的变量默认每行 4 个，变量名较长时自动减少列数。点击「生成配置」会把当前渲染结果保存为该模板最新的配置，批量下发直接读取这份结果；模板内容再次修改后，旧的已生成配置会自动清空，需要重新生成。

除已生成配置外，批量下发仍支持直接提交原始配置（`raw_config`）。

### 3. 批量下发引擎

每台设备是一个独立的 `BatchDeployTarget`，创建记录后立即执行：

```text
创建 → 连接 → 读取现网配置 → 读取已生成配置 / 原始配置 → 差异预览
     → 下发前备份（可按设置关闭） → 下发 → 保存配置 → 记录日志
     → 失败时尽力回滚到备份
```

- **创建即执行**：页面通过「新建下发」按钮打开弹窗填写参数，不再把表单平铺在列表上方；创建后立即开始下发，不保留“保存任务 + 手动开始”的中间态。
- **并发**：按记录设置的并发数执行，并受全局最大设备并发限制。
- **失败即停**：`stop_on_error=true` 时，后续未开始的目标会被跳过。
- **设备锁**：Celery 模式使用 Redis，eager 模式使用进程内锁。
- **系统日志**：创建 / 编辑 / 取消 / 重试、手工执行命令、备份、模板变更等都会写系统日志。

### 4. 信息采集

信息采集页面通过「新建采集」按钮打开弹窗填写参数，页面直接展示采集记录，不再有独立的任务创建 / 开始步骤：

- 选择采集模板与目标设备后立即执行，系统按「模板 × 设备」生成 `CollectorRun`。
- 一个采集模板可以按厂商维护多套“命令 + TextFSM”，采集时按设备厂商自动匹配；不匹配的设备会被跳过。
- TextFSM 模板留空时保存原始文本。
- 采集结果支持导出为 Excel（`.xlsx`）或 CSV。
- 采集模板可按厂商分别配置命令与 TextFSM：选择厂商并填写内容即添加该厂商，切换到其他厂商可继续添加；未填写内容的厂商不会保存，清空内容即移除该厂商。

自动巡检任务支持同时选择多个采集模板。

### 5. 配置检查

配置检查按自定义规则对一批设备做配置基线核对，菜单位于 `网络自动化 → 配置检查`，页面分为「检查记录」和「检查规则」两个标签页。

**规则结构**

- 规则由多个步骤组成，步骤按顺序执行：前一步全部满足后才会继续检查下一步，某一步不通过即停止（即“先检查 A/B/C，存在后再检查 a/b/c”的链式逻辑）。
- 每个步骤内可添加多条检查项，并由用户选择组合关系：`且`（全部存在才通过）/ `或`（任一存在即通过）。
- 每条检查项可单独选择匹配方式：`包含`（按配置原文包含匹配，区分大小写）/ `正则`（多行正则匹配）。
- 保存时校验：至少一个步骤、每步至少一条检查项、正则表达式必须合法。

**配置来源**

- 实时抓取：通过 SSH 读取设备当前运行配置（准确，但受设备可达性与耗时影响）。
- 最近备份：使用设备最近一次备份内容（速度快，但可能不是最新配置）。
- 自动回退：实时抓取失败且存在备份时回退到最近备份；无备份时回退到实时抓取；两种方式都不可用才标记为异常。发生回退时结果会标注实际来源、回退原因与提示（列表消息与详情展开均可看到）。

**执行与结果**

- 选择规则、配置来源与目标设备后立即执行，后台逐台检查并实时更新进度。
- 记录每台设备的通过 / 未通过 / 异常状态，以及每个步骤、每条检查项的命中或缺失明细；未通过的步骤会直接给出缺失内容预览。
- 检查记录长期保存，列表先关键词后状态，支持查询 / 重置、查看详情、删除已完成记录；规则删除后历史记录保留（记录中的 `rule_id` 置空）。
- 规则支持新建、编辑（整体替换步骤）和删除，规则列表支持按名称 / 描述关键词过滤并提供查询 / 重置；执行、规则变更与删除均写入系统日志（`config_check.*`）。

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
- 切换协议时自动填入默认端口（FTP 21 / SCP、SFTP 22 / TFTP 69），端口可再手动调整；留空时后端按协议默认端口执行。
- 上传文件由浏览器选择，后端接收后保存到作业目录；下载文件保存到服务端作业目录，可从页面下载。
- 没有“任务”概念：创建后直接展示协议、远程路径、文件、并发数与每台设备的实时进度。
- 每个「设备 × 文件」独立记录已传输字节、文件大小和瞬时速率，而不是单一总进度条。
- 传输记录展示创建人；文件传输属于网络自动化模块，仅管理员可访问。

### 8. 定时任务

`Schedule` 支持 cron 表达式，类型为：

- `backup`：定时备份（按已选目标设备）
- `inspect`：定时巡检，可选择多个采集模板
- `save`：定时保存设备配置

Celery 模式下由 beat 每分钟扫描一次；eager 开发模式不会启动 beat，需要手动调用接口或在 Celery 模式下使用。自动任务页面支持创建、编辑、启停、立即执行和查看运行记录。

### 9. 业务工单（合并自 network-mgmt-platform）

业务工单是 NetAuto 内的独立业务模块，复用 NetAuto 的登录、用户、角色、系统设置、系统日志与数据库，但使用独立的业务台账，不复用自动化 `devices` 表。

**数据与页面**

- 台账：`network_devices`（业务设备）与 `dhcp_servers`（DHCP 服务器），密码沿用 NetAuto 的 Fernet 加密，接口只返回 `has_password` / `has_enable_password`。
- 网络设备支持 SSH / Telnet 协议（字段 `protocol`，端口字段沿用 `ssh_port`），切换协议时前端自动填入默认端口 22 / 23；登录账号、登录密码、特权密码均为可选项，配置特权密码后下发前会先执行 `enable`。
- 模板：`command_templates`，`device_type` 表示命令类型（`deploy` 下发 / `undo` 撤销），`business_type` 表示申请类型。
- 工单：MAC 白名单、IP-MAC 绑定、国际网权限三张表，共用同一套审批 / 下发 / 撤销流程。
- 页面：仪表盘展示业务工单统计与待办；`业务工单` 菜单位于 `网络自动化` 之上，包含设备清单、工单申请、工单审批与命令模板（设备清单位于工单申请之上）。
- 工单申请：MAC 白名单 / IP-MAC 绑定 / 国际网权限合并为一个页面的三个标签页，标签页与 URL 查询参数 `tab` 同步，刷新或从仪表盘跳转后仍停留在对应工单类型；查询 / 重置 / 刷新 / 新增所在的操作区固定在标签页上方，切换标签时随当前类型同步。
- 页面交互：各菜单列表页统一使用页头筛选区（查询 / 重置）与右上角操作区（刷新，新建按钮位于最右侧），标签页使用 `page-tabs`，样式与网络自动化页面保持一致。
- 标签页数量：设备清单的「网络设备清单 / DHCP服务器清单」标签后显示清单总数；工单申请的「MAC白名单 / IP-MAC绑定 / 国际网权限」标签后显示当前账号可见的工单总数；两者均不受筛选条件影响。设备管理页副标题显示「当前设备数量 N 台」，统计设备管理下的全部设备。

**权限（NetAuto RBAC）**

- `admin`（管理员）：拥有全部权限，可访问仪表盘、业务工单全部菜单、网络自动化与系统管理。
- `approver`（审批用户）：登录后只能进入「业务工单 → 工单审批」，看不到仪表盘、工单申请、设备清单、命令模板、网络自动化与系统管理；按系统设置中配置的模块审批人名单审批，名单为空时该角色可审批全部模块，`admin` 始终可审批。
- `viewer`（普通用户）：登录后只能进入「业务工单 → 工单申请」，只能看到并编辑自己的工单，不能审批、下发或删除。
- 前后端权限一致：上述菜单范围同时由前端路由守卫和后端接口角色校验保证，越权访问接口返回 403。

**流程与下发**

- 开启审批：提交 → `pending` → 审批通过 `approved` / 驳回 `rejected`；驳回后申请人或管理员可编辑并重新提交。
- 关闭审批：提交直接进入 `approved`。
- 下发前确认开启：管理员在 `approved` / `failed` 状态点击下发，先弹窗预览命令再确认；关闭时审批通过后自动下发（提交即自动下发的场景同样返回执行结果，失败会明确提示）。
- 目标匹配：MAC 白名单 / 国际网按「楼栋位置 + 业务类型」匹配网络设备；IP-MAC 绑定按「园区 + 业务类型」匹配 DHCP 服务器，并按 IP 与网段解析 Scope ID。
- 命令匹配：模板的 `business_type` + `device_type` + `model`（设备品牌型号 / DHCP 服务器型号）三者同时匹配；MAC 按模板 `mac_format` 转换后渲染 `{MAC}`。
- 网络设备按 `protocol` 选择 SSH（paramiko）或 Telnet（原生 socket）执行；配置了特权密码时，登录成功后先进入 enable 模式再执行命令。
- 删除 `deployed` 工单时尽力下发对应的 `undo` 命令；空下发结果强制标记为 `failed`，避免假成功。
- 导入导出：设备 / DHCP 台账支持 Excel 导入导出；设备导入导出列包含「协议 / 端口 / 登录账号 / 登录密码 / 特权密码」，账号与密码可为空，端口留空时按协议默认 22 / 23；三类工单在工单申请页对应标签下由管理员按当前状态 / 关键词导出 Excel（不受系统设置开关限制，始终可用）。
- 审计：台账、模板、工单提交 / 审批 / 驳回 / 下发 / 撤销 / 导入导出统一写入系统日志（`network.*`），并可在系统日志页查看业务下发日志。

### 10. 前端路由与标签页

- 网络自动化：`/automation/devices`、`/automation/templates`、`/automation/batch-deploy`、`/automation/transfers`、`/automation/collectors`、`/automation/config-check`、`/automation/schedules`。
- 系统管理：`/system/users`、`/system/settings`、`/system/logs`。
- 业务工单：保持 `/network/apply`、`/network/approval`、`/network/devices`、`/network/templates`。
- 带标签页的页面使用 `?tab=` 记录当前标签，刷新、分享链接或浏览器前进 / 后退后仍停留在同一标签：`/automation/collectors?tab=tasks|templates`、`/automation/config-check?tab=runs|rules`、`/system/settings?tab=<分组键>`、`/system/logs?tab=audit|deploy`、`/network/apply?tab=mac_whitelist|ip_binding|international`、`/network/approval?tab=<模块>`、`/network/devices?tab=device|dhcp`。
- 早期的扁平地址（如 `/devices`、`/system-logs`）保留重定向，查询参数一并保留，历史书签不会失效。
- 登录后的默认入口按角色区分：管理员进入仪表盘 `/`，审批用户进入 `/network/approval`，普通用户进入 `/network/apply`；路由守卫会把越权访问重定向回当前角色的入口。

---

## 八、主要 API

API 按菜单分组为多层路径：网络自动化为 `/api/automation/*`，系统管理为 `/api/system/*`，业务工单为 `/api/network/*`；认证与仪表盘保持 `/api/auth/*`、`/api/dashboard/*`。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/auth/login` | OAuth2 密码模式登录 |
| GET | `/api/auth/me` | 当前用户 |
| PUT | `/api/auth/profile` | 修改姓名 / 邮箱 |
| POST | `/api/auth/change-password` | 修改密码并返回新 Token |
| GET/POST | `/api/automation/devices` | 设备列表 / 新建 |
| GET | `/api/automation/devices/ids` | 按筛选条件获取设备 ID 列表 |
| GET | `/api/automation/devices/export` | 导出设备（管理员包含明文设备密码） |
| GET | `/api/automation/devices/import-template` | 下载设备导入模板 |
| POST | `/api/automation/devices/import` | 导入设备（Excel / CSV） |
| POST | `/api/automation/devices/danger-check` | 检查命令中的高危操作 |
| POST | `/api/automation/devices/{id}/test` | 连通性测试 |
| POST | `/api/automation/devices/{id}/exec` | 手工执行命令 |
| GET | `/api/automation/devices/{id}/config` | 读取当前配置 |
| POST | `/api/automation/devices/{id}/backup` | 立即手动备份 |
| GET/POST | `/api/automation/templates` | 配置生成模板列表 / 新建 |
| PUT | `/api/automation/templates/{id}` | 更新模板信息与当前模板内容 |
| POST | `/api/automation/templates/{id}/render` | 渲染预览 |
| POST | `/api/automation/templates/{id}/generate` | 生成并保存该模板的最新配置 |
| POST | `/api/automation/batch-deploy` | 创建并立即执行批量下发 |
| POST | `/api/automation/batch-deploy/preview` | 下发前渲染预览 |
| POST | `/api/automation/batch-deploy/check` | 检查渲染结果中的高危命令 |
| GET | `/api/automation/batch-deploy` | 批量下发记录 |
| GET | `/api/automation/batch-deploy/{id}` | 记录详情 + 逐设备结果 |
| PUT | `/api/automation/batch-deploy/{id}` | 编辑并重新执行 |
| GET | `/api/automation/batch-deploy/{id}/targets/{target_id}/log` | 下载单设备下发日志 |
| POST | `/api/automation/batch-deploy/{id}/cancel` | 取消批量下发 |
| POST | `/api/automation/batch-deploy/{id}/retry` | 重试失败 / 跳过设备 |
| GET/POST | `/api/automation/transfers` | 文件传输列表（支持 `q` / `status` 查询）/ 创建（multipart 上传） |
| GET | `/api/automation/transfers/{id}` | 传输详情 + 每台设备进度 |
| POST | `/api/automation/transfers/{id}/cancel` | 取消传输 |
| GET | `/api/automation/transfers/{id}/targets/{target_id}/download` | 下载已下载到服务端的文件 |
| GET/POST | `/api/automation/schedules` | 自动任务列表 / 新建 |
| PUT/DELETE | `/api/automation/schedules/{id}` | 更新 / 删除自动任务 |
| POST | `/api/automation/schedules/{id}/run` | 立即执行自动任务 |
| GET | `/api/automation/schedules/{id}/runs` | 自动任务运行记录 |
| GET/POST | `/api/automation/collectors` | 采集模板列表 / 新建（含多厂商变体） |
| PUT/DELETE | `/api/automation/collectors/{id}` | 更新 / 删除采集模板 |
| GET | `/api/automation/collectors/vendors` | 支持的厂商列表 |
| POST | `/api/automation/collectors/tasks` | 创建并立即执行信息采集 |
| GET | `/api/automation/collectors/tasks` | 采集记录列表 |
| GET | `/api/automation/collectors/tasks/{id}` | 采集详情 + 运行结果 |
| PUT | `/api/automation/collectors/tasks/{id}` | 编辑并重新执行 |
| POST | `/api/automation/collectors/tasks/{id}/retry` | 重试失败 / 跳过设备 |
| POST | `/api/automation/collectors/tasks/{id}/cancel` | 取消采集 |
| GET | `/api/automation/collectors/tasks/{id}/export?format=xlsx` | 导出采集结果 Excel / CSV |
| GET | `/api/automation/collectors/runs` | 全部采集运行记录 |
| GET | `/api/automation/collectors/{id}/runs` | 单个采集模板的运行记录 |
| GET | `/api/automation/collectors/{id}/runs/{run_id}/log` | 下载单次采集日志 |
| GET/POST | `/api/automation/config-check/rules` | 配置检查规则列表 / 新建 |
| GET/PUT/DELETE | `/api/automation/config-check/rules/{id}` | 查看 / 更新（整体替换步骤）/ 删除规则 |
| POST | `/api/automation/config-check/runs` | 创建并立即执行配置检查 |
| GET | `/api/automation/config-check/runs` | 检查记录列表（支持状态 / 关键词） |
| GET/DELETE | `/api/automation/config-check/runs/{id}` | 检查详情（含逐设备明细）/ 删除记录 |
| GET | `/api/automation/backups` | 备份列表 |
| GET | `/api/automation/backups/diff` | 任意两份备份的结构化 diff |
| GET | `/api/automation/backups/{id}/download` | 下载单份配置 |
| GET | `/api/system/settings/public` | 前端公共设置 |
| GET/PUT | `/api/system/settings` | 系统设置（管理员） |
| GET | `/api/system/settings/system-info` | 系统信息（管理员） |
| GET | `/api/system/log-files/info` | 日志目录与轮转配置（管理员） |
| GET/POST | `/api/system/users` | 用户列表（支持 `q` 查询）/ 新建（管理员） |
| GET | `/api/dashboard/summary` | 仪表盘统计 |
| GET | `/api/system/logs` | 系统日志 |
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
| GET/DELETE | `/api/network/deploy-logs` | 读取 / 清理业务下发日志（管理员） |
| POST | `/api/network/import/{kind}` | 导入台账（设备 / DHCP，Excel / CSV） |
| GET | `/api/network/export/{kind}` | 导出台账或工单（Excel，支持状态 / 关键词筛选） |

完整 OpenAPI 见 `/api/docs`。

---

## 九、安全与可靠性

- 设备密码使用 **Fernet 对称加密** 存储，每台设备独立保存账号、密码和特权密码；生产必须固定独立的 `CREDENTIAL_KEY`，否则更换 `SECRET_KEY` 后旧密码无法解密。
- 密码使用 PBKDF2-SHA256 哈希存储，JWT 默认有效期 12 小时。
- 修改密码 / 管理员重置密码后递增 `token_version`，旧 JWT 立即失效。
- 模板渲染运行在 Jinja2 沙箱中，禁止任意代码执行。
- 下发前自动备份 + 失败尽力回滚 + 设备级互斥锁 + 并发上限。
- **高危命令检查**：后端提供危险命令扫描接口，前端在下发和执行前二次确认；确认后允许继续。
- 设备、模板、系统设置、配置下载等敏感操作写系统日志。
- 执行记录（批量下发、信息采集、文件传输、备份、调度运行）仅管理员可查看，列表与详情统一展示创建人。
- 生产环境启动前强制检查默认密钥、默认管理员密码、CORS 和 Mock 开关。
- 部署到生产前请修改：`SECRET_KEY`、`CREDENTIAL_KEY`、`ADMIN_PASSWORD`、`POSTGRES_PASSWORD`，并限制 CORS。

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
- 设备 Excel / CSV 导入导出（管理员导出明文密码，账号密码直接写入设备记录）
- 模板内容自动识别变量、渲染预览、复制渲染结果、生成配置、直接更新当前内容
- 批量下发读取已生成配置或原始配置（创建即执行、并发 / 失败即停 / 备份 / 日志 / 取消 / 重试）
- 文件传输：FTP / SCP / SFTP / TFTP 上传下载，通过「新建传输」按钮弹窗填写参数，浏览器选择文件，按设备与文件展示实时进度和速率
- 信息采集：选择模板与设备后直接执行；一个模板可按厂商维护多套“命令 + TextFSM”；结果可导出 Excel / CSV
- 配置检查：规则按步骤串联检查设备配置是否存在，步骤内支持「且 / 或」，每项可选「包含 / 正则」，配置可实时抓取或取最近备份，保存执行历史与逐项命中明细
- 配置对比任意两份备份的差异，并排差异视图，设备管理提供“配置比对”入口
- 系统设置中心（运行期配置 + 公共设置）
- 日志文件化：应用日志按时间 / 大小轮转，下发 / 采集 / 系统日志按日期目录保存，所有类型统一按保留文件数自动清理
- 账号中心（修改资料 / 修改密码 / 强制改密 / 旧 Token 失效）
- 分组侧边菜单（同一时间只展开一个一级菜单）、仪表盘与业务工单 / 网络自动化 / 系统管理二级菜单
- 批量下发通过「新建下发」按钮弹窗填写参数，页面直接展示下发记录，支持批量选择目标设备，设备模糊搜索与批量选择
- 信息采集通过「新建采集」按钮弹窗填写参数，页面直接展示采集记录，支持多选设备与模板
- 自动任务：自动备份 / 自动巡检 / 自动保存，自动巡检可多选采集模板，支持多设备目标、定时执行与运行记录
- 执行记录统一展示并记录创建人：批量下发、信息采集、文件传输、备份与调度运行记录仅管理员可查看
- 高危命令检查开关、提交前二次确认
- 业务工单：独立网络设备 / DHCP 台账、命令模板、MAC 白名单 / IP-MAC 绑定 / 国际网权限三类工单（合并为工单申请页的三个标签页），按模块配置审批与下发确认、SSH / Telnet / PowerShell 下发、删除已生效工单自动撤销、台账 / 工单导出、业务下发日志
- 系统日志、RBAC、仪表盘
- 前后端分离开发与 Docker Compose（Nginx + API + Worker + Beat）

待完善：

- 批量下发补充标签目标选择与 SSE 实时日志
- 文件传输断点续传与目录级上传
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
- 前端 API 调用集中在 `frontend/src/api/index.ts`。
- 运行期设置通过 `app/services/settings_service.py` 读取，不要直接依赖模块级 `settings` 处理可配置项。
- 日志统一通过 `app/core/log_setup.py` 写入文件，不要把执行日志写入数据库字段。
- 菜单分组在 `frontend/src/layouts/MainLayout.vue` 的 `menuGroups` 中维护。
- 数据库结构变更时同步修改 `app/models` 和 `scripts/reset_database.py` 的说明；生产环境建议引入 Alembic。

## License

内部项目，可按需修改使用。
