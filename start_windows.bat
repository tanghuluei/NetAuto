@echo off
chcp 936 >nul
setlocal
cd /d "%~dp0"
rem 注意：本脚本使用 GBK（CP936）编码与 CRLF 行尾，避免 cmd 解析中文时错行；读取 UTF-8 .env 时临时切换代码页。

rem ============================================================ 
rem NetAuto 开发启动脚本（Windows）
rem 后端：FastAPI，仅提供 API；前端：Vite 开发服务器。
rem 可通过 BACKEND_PORT / FRONTEND_PORT 修改端口。
rem ============================================================

rem ---------- 0. 读取根目录 .env 环境变量 ----------
rem 启动时先读取根目录 .env 并导出到当前进程环境；外部已设置的变量优先，不覆盖。
chcp 65001 >nul
if exist ".env" (
    for /f "usebackq eol=# tokens=1,* delims==" %%A in (".env") do (
        if not "%%A"=="" if not defined %%A set "%%A=%%B"
    )
)
chcp 936 >nul
rem 以下默认值仅在外部未设置且 .env 未配置时生效。
rem SECRET_KEY / CREDENTIAL_KEY：轮换后已加密保存的设备密码将无法解密；
rem 初始管理员账号为 admin，初始口令随机生成并仅在首次创建时输出一次，首次登录强制改密，重置密码见 scripts\reset_admin_password.py。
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

echo ---------- 1. 检查 Python ----------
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

echo ---------- 2. 创建虚拟环境并安装后端依赖 ----------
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

echo ---------- 3. 准备根目录 .env ----------
if not exist ".env" (
    if exist ".env.example" (
        copy /Y ".env.example" ".env" >nul
        echo [提示] 已从 .env.example 创建根目录 .env
        echo        请按需修改 SECRET_KEY、CREDENTIAL_KEY。
    ) else (
        echo [警告] 未找到根目录 .env，请参考 .env.example 创建。
    )
)

echo ---------- 4. 安装前端依赖 ----------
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

echo ---------- 5. 通过看门狗启动整套本地业务 ----------
echo 本地模式：看门狗在后台独立隐藏控制台运行，先以单进程拉起 API 并一次性等待 /health 就绪，再拉起文件服务器、RADIUS、Celery（可选）与前端；
echo 看门狗与每个服务各自使用独立隐藏控制台，各服务互不干扰；运行期不做健康探测，只按进程退出逐服务自动拉起
echo （每服务 1 小时最多 2 次，满额等待窗口释放后继续重试；进程退出确认后与拉起失败按指数退避，稳定运行 10 分钟重置退避层级、满 24 小时清空窗口计数）；
echo 主循环卡死由应用内自愈超时主动退出（退出码 75）后由看门狗拉起；API 代码变更由看门狗防抖后重启；关闭本窗口不会停止服务。
echo [4/4] 正在启动本地服务看门狗...
echo.
echo 前端地址: http://localhost:%VITE_PORT%
echo API 文档: http://localhost:%BACKEND_PORT%/api/docs
echo 初始管理员: admin（初始口令随机生成，仅首次创建时在启动日志输出一次，首次登录强制改密）。
echo 重置管理员密码: 进入 backend 目录后执行 ..\.venv\Scripts\python.exe -m scripts.reset_admin_password --password ^<新密码^>
echo 停止全部业务：运行 stop_windows.bat，或在 backend 目录执行 ..\.venv\Scripts\python.exe -m app.watchdog stop
echo 单个服务进程退出时看门狗自动拉起该服务（每服务 1 小时最多 2 次，满额等待窗口释放自动重试；稳定运行 24 小时清空窗口计数）。
echo 进程退出确认后与拉起失败按指数退避重试；详情请查看 logs\backend.log\watchdog\watchdog.log。
echo.

pushd "%~dp0backend"
"%VENV_PY%" -m app.watchdog start
set "WATCHDOG_EXIT=%ERRORLEVEL%"
popd
if not "%WATCHDOG_EXIT%"=="0" (
    echo.
    echo [提示] 看门狗启动失败（退出码=%WATCHDOG_EXIT%）。请查看 logs\backend.log\watchdog\watchdog.log 与对应服务日志后重新运行本脚本。
)
echo.
pause
endlocal & exit /b %WATCHDOG_EXIT%