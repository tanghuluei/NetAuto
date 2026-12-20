@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

rem ============================================================
rem NetAuto 开发启动脚本（Windows）
rem 后端：FastAPI，仅提供 API；前端：Vite 开发服务器。
rem 可通过 BACKEND_PORT / FRONTEND_PORT 修改端口。
rem ============================================================

rem ---------- 0. 读取根目录 .env 环境变量 ----------
rem 启动时先读取根目录 .env 并导出到当前进程环境；外部已设置的变量优先，不覆盖。
if exist ".env" (
    for /f "usebackq eol=# tokens=1,* delims==" %%A in (".env") do (
        if not "%%A"=="" if not defined %%A set "%%A=%%B"
    )
)
rem 以下默认值仅在外部未设置且 .env 未配置时生效。
rem SECRET_KEY / CREDENTIAL_KEY：轮换后已加密保存的设备密码将无法解密；
rem 初始管理员固定为 admin，初始密码由 INITIAL_ADMIN_PASSWORD 决定（开发默认 admin123，生产必须显式配置），重置密码见 scripts\reset_admin_password.py。
if not defined SECRET_KEY set "SECRET_KEY=cm4R7tuB4gc61Yn-EUPz4aBRDshpwQamenZK7Sb-p7Sikuywog8Lj4YAy8omyxXA"
if not defined CREDENTIAL_KEY set "CREDENTIAL_KEY=cJ59xlkRSyQN-TF4zzx7hhbUXuob_IkBydjkLld-Vsc="
if not defined BACKEND_PORT set "BACKEND_PORT=8000"
if not defined VITE_PORT if defined FRONTEND_PORT set "VITE_PORT=%FRONTEND_PORT%"
if not defined VITE_PORT set "VITE_PORT=5173"
if not defined FRONTEND_PORT set "FRONTEND_PORT=%VITE_PORT%"
if not defined VITE_API_PROXY set "VITE_API_PROXY=http://localhost:%BACKEND_PORT%"

echo ========================================
echo   NetAuto 网络自动化平台
echo ========================================

rem ---------- 1. 检查 Python ----------
set "PY_CMD=python"
set "PY_ARGS="

where py >nul 2>nul
if not errorlevel 1 (
    py -3 --version >nul 2>nul
    if not errorlevel 1 (
        set "PY_CMD=py"
        set "PY_ARGS=-3"
    )
)

%PY_CMD% %PY_ARGS% --version >nul 2>nul
if errorlevel 1 (
    echo [错误] 未找到 Python，请先安装 Python 3.11 或更高版本。
    pause
    exit /b 1
)

%PY_CMD% %PY_ARGS% -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>nul
if errorlevel 1 (
    echo [错误] Python 版本过低，需要 3.11 或更高版本。
    pause
    exit /b 1
)
echo [检查] Python 版本正常

rem ---------- 2. 创建虚拟环境并安装后端依赖 ----------
if not exist ".venv\Scripts\python.exe" (
    echo [1/4] 正在创建虚拟环境 .venv
    %PY_CMD% %PY_ARGS% -m venv .venv
    if errorlevel 1 (
        echo [错误] 虚拟环境创建失败。
        pause
        exit /b 1
    )
)

set "VENV_PY=%CD%\.venv\Scripts\python.exe"

rem 与 Linux 启动脚本一致：requirements.txt 有更新（如新增 ldap3）时自动重装依赖
set "NEED_INSTALL=0"
if not exist ".venv\.requirements.stamp" (
    set "NEED_INSTALL=1"
) else (
    "%VENV_PY%" -c "import pathlib, sys; req = pathlib.Path('backend/requirements.txt'); stamp = pathlib.Path('.venv/.requirements.stamp'); sys.exit(0 if req.stat().st_mtime > stamp.stat().st_mtime else 1)"
    if not errorlevel 1 set "NEED_INSTALL=1"
)
if "%NEED_INSTALL%"=="1" (
    echo [2/4] 正在安装后端依赖...
    "%VENV_PY%" -m pip install -r backend\requirements.txt
    if errorlevel 1 (
        echo [错误] 后端依赖安装失败。
        pause
        exit /b 1
    )
    type nul > ".venv\.requirements.stamp"
) else (
    echo [2/4] 后端依赖已安装，跳过
)

rem ---------- 3. 准备根目录 .env ----------
if not exist ".env" (
    if exist ".env.example" (
        copy /Y ".env.example" ".env" >nul
        echo [提示] 已从 .env.example 创建根目录 .env
        echo        请按需修改 SECRET_KEY、CREDENTIAL_KEY。
    ) else (
        echo [警告] 未找到根目录 .env，请参考 .env.example 创建。
    )
)

rem ---------- 4. 安装前端依赖 ----------
where npm >nul 2>nul
if errorlevel 1 (
    echo [错误] 未找到 npm，请先安装 Node.js 20 或更高版本。
    pause
    exit /b 1
)

if not exist "frontend\node_modules" (
    echo [3/4] 正在安装前端依赖...
    pushd frontend
    call npm install --no-audit --no-fund
    if errorlevel 1 (
        popd
        echo [错误] 前端依赖安装失败。
        pause
        exit /b 1
    )
    popd
) else (
    echo [3/4] 前端依赖已安装，跳过
)

rem ---------- 5. 启动后端与前端 ----------
echo [4/4] 正在启动后端与前端...

start "NetAuto 后端" /D "%~dp0backend" cmd /k ""%VENV_PY%" -m uvicorn app.main:app --reload --reload-dir app --host 0.0.0.0 --port %BACKEND_PORT% --timeout-graceful-shutdown 5"

rem 等待后端完成建表 / 数据库迁移（最多 30 秒），避免独立服务器进程与 API 同时初始化数据库
set "BACKEND_WAIT=0"
:wait_backend_health
"%VENV_PY%" -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:%BACKEND_PORT%/health', timeout=1)" >nul 2>nul
if not errorlevel 1 goto backend_ready
set /a BACKEND_WAIT+=1
if %BACKEND_WAIT% GEQ 30 goto backend_health_timeout
timeout /t 1 /nobreak >nul
goto wait_backend_health
:backend_health_timeout
echo [警告] 后端健康检查超时，仍继续启动独立服务器进程，请检查后端窗口日志。
:backend_ready

rem 独立服务器进程：FTP/TFTP 文件服务器与 RADIUS 服务，各自独立进程并自动同步页面配置
start "NetAuto 文件服务器" /D "%~dp0backend" cmd /k ""%VENV_PY%" -m app.servers.file_server"
start "NetAuto RADIUS 服务" /D "%~dp0backend" cmd /k ""%VENV_PY%" -m app.servers.radius_server"
rem TASK_MODE=celery 时同时启动 Worker 与 Beat，避免仅启动 API 导致任务全部回退本地线程
if /I "%TASK_MODE%"=="celery" (
    echo 任务模式 TASK_MODE=celery: 正在同时启动 Celery Worker 与 Beat...
    start "NetAuto Worker" /D "%~dp0backend" cmd /k ""%VENV_PY%" -m celery -A app.workers.celery_app.celery_app worker --pool=threads --concurrency=4 -l info"
    start "NetAuto Beat" /D "%~dp0backend" cmd /k ""%VENV_PY%" -m celery -A app.workers.celery_app.celery_app beat -l info --schedule data\celerybeat-schedule"
)
start "NetAuto 前端" /D "%~dp0frontend" cmd /k "npm run dev"

echo.
echo 前端地址: http://localhost:%VITE_PORT%
echo API 文档: http://localhost:%BACKEND_PORT%/api/docs
echo 独立服务器: 文件服务器（FTP/TFTP）与 RADIUS 服务已在独立窗口启动。
echo 初始管理员: admin / %INITIAL_ADMIN_PASSWORD%（未配置时开发环境默认 admin123，首次登录强制改密）。
echo 重置管理员密码: 进入 backend 目录后执行 ..\.venv\Scripts\python.exe -m scripts.reset_admin_password --password ^<新密码^>
echo 关闭弹出的命令行窗口即可停止对应服务（含独立 RADIUS / 文件服务器进程）。
echo.
endlocal
