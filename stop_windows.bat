@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

rem ============================================================
rem NetAuto 停止脚本（Windows）
rem 向后台独立隐藏控制台运行的看门狗发送停止请求，由看门狗优雅停止
rem API、文件服务器、RADIUS、Celery 与前端并退出，数据库与 Redis 不受管理。
rem ============================================================

rem 读取根目录 .env 中的 LOG_DIR 等变量，保证与启动脚本定位同一状态目录
if exist ".env" (
    for /f "usebackq eol=# tokens=1,* delims==" %%A in (".env") do (
        if not "%%A"=="" if not defined %%A set "%%A=%%B"
    )
)

set "VENV_PY=%CD%\.venv\Scripts\python.exe"
if not exist "%VENV_PY%" (
    echo [错误] 未找到虚拟环境 .venv，请先运行 start_windows.bat。
    pause
    exit /b 1
)

pushd "%~dp0backend"
"%VENV_PY%" -m app.watchdog stop
set "STOP_EXIT=%ERRORLEVEL%"
popd
if not "%STOP_EXIT%"=="0" (
    echo.
    echo [提示] 停止看门狗失败（退出码=%STOP_EXIT%），请查看 logs\backend.log\watchdog\watchdog.log。
    pause
)
endlocal & exit /b %STOP_EXIT%
