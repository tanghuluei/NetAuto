@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

rem ============================================================
rem NetAuto development launcher (Windows)
rem Backend: FastAPI API only. Frontend: Vite dev server.
rem Change ports with BACKEND_PORT / FRONTEND_PORT.
rem ============================================================

rem ---------- 0. Key environment variables ----------
rem Only applied when not already set; values here take precedence over .env.
rem Keep them in sync with the root .env when launching by other means.
rem SECRET_KEY / CREDENTIAL_KEY: rotating them makes already encrypted
rem device passwords undecryptable; ADMIN_PASSWORD only takes effect when
rem the admin account is first created (see scripts\reset_admin_password.py).
if not defined SECRET_KEY set "SECRET_KEY=cm4R7tuB4gc61Yn-EUPz4aBRDshpwQamenZK7Sb-p7Sikuywog8Lj4YAy8omyxXA"
if not defined CREDENTIAL_KEY set "CREDENTIAL_KEY=cJ59xlkRSyQN-TF4zzx7hhbUXuob_IkBydjkLld-Vsc="
if not defined ADMIN_USERNAME set "ADMIN_USERNAME=admin"
if not defined ADMIN_PASSWORD set "ADMIN_PASSWORD=Huawei@123"
if not defined BACKEND_PORT set "BACKEND_PORT=8000"
if not defined FRONTEND_PORT set "FRONTEND_PORT=5173"

echo ========================================
echo   NetAuto network automation platform
echo ========================================

rem ---------- 1. Check Python ----------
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
    echo [ERROR] Python not found. Install Python 3.11 or newer.
    pause
    exit /b 1
)

%PY_CMD% %PY_ARGS% -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>nul
if errorlevel 1 (
    echo [ERROR] Python 3.11 or newer is required.
    pause
    exit /b 1
)
echo [OK] Python version check passed

rem ---------- 2. Create virtualenv and install backend deps ----------
if not exist ".venv\Scripts\python.exe" (
    echo [1/4] Creating virtualenv .venv
    %PY_CMD% %PY_ARGS% -m venv .venv
    if errorlevel 1 (
        echo [ERROR] Failed to create virtualenv.
        pause
        exit /b 1
    )
)

set "VENV_PY=%CD%\.venv\Scripts\python.exe"

if not exist ".venv\.requirements.stamp" (
    echo [2/4] Installing backend dependencies...
    "%VENV_PY%" -m pip install -r backend\requirements.txt
    if errorlevel 1 (
        echo [ERROR] Failed to install backend dependencies.
        pause
        exit /b 1
    )
    type nul > ".venv\.requirements.stamp"
) else (
    echo [2/4] Backend dependencies already installed
)

rem ---------- 3. Prepare root .env ----------
if not exist ".env" (
    if exist ".env.example" (
        copy /Y ".env.example" ".env" >nul
        echo [INFO] Created .env from .env.example
        echo        Please set SECRET_KEY, CREDENTIAL_KEY and ADMIN_PASSWORD.
    ) else (
        echo [WARN] Root .env not found. Create one from .env.example.
    )
)

rem ---------- 4. Install frontend deps ----------
where npm >nul 2>nul
if errorlevel 1 (
    echo [ERROR] npm not found. Install Node.js 20 or newer.
    pause
    exit /b 1
)

if not exist "frontend\node_modules" (
    echo [3/4] Installing frontend dependencies...
    pushd frontend
    call npm install --no-audit --no-fund
    if errorlevel 1 (
        popd
        echo [ERROR] npm install failed.
        pause
        exit /b 1
    )
    popd
) else (
    echo [3/4] Frontend dependencies already installed
)

rem ---------- 5. Start backend and frontend ----------
echo [4/4] Starting backend and frontend...
set "VITE_PORT=%FRONTEND_PORT%"
set "VITE_API_PROXY=http://localhost:%BACKEND_PORT%"

start "NetAuto API" /D "%~dp0backend" cmd /k ""%VENV_PY%" -m uvicorn app.main:app --reload --host 0.0.0.0 --port %BACKEND_PORT%"
start "NetAuto Web" /D "%~dp0frontend" cmd /k "npm run dev"

echo.
echo Frontend: http://localhost:%FRONTEND_PORT%
echo API docs: http://localhost:%BACKEND_PORT%/api/docs
echo Admin password: ADMIN_PASSWORD in start.bat / .env (first creation only).
echo Reset admin password: cd backend, then run ..\.venv\Scripts\python.exe -m scripts.reset_admin_password
echo Close the opened windows to stop the services.
echo.
pause
endlocal
