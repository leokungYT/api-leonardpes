@echo off
setlocal enabledelayedexpansion
title PES ID API - Installer

:: =========================================================
::  PES ID API (api-leonardpes) - Full Dependency Installer
:: =========================================================
::  Usage:
::    Double-click install.bat in the project folder
::    install.bat upgrade     = upgrade all packages
::    install.bat --no-pause  = run without pause at exit
:: =========================================================

cd /d "%~dp0"

echo.
echo ============================================
echo    PES ID API - Pip Dependency Installer
echo ============================================
echo.

:: ---- 0 - verify project folder ----
if not exist "%~dp0requirements.txt" goto :missing_req
if not exist "%~dp0pes_api\server.py" goto :missing_req
echo [INFO] Folder: %CD%

:: ---- 1 - detect Python (prefer py launcher to match run_api.bat) ----
set "PY_CMD="
where py >nul 2>&1
if !ERRORLEVEL! NEQ 0 goto :try_python
py -c "import sys; print(sys.executable)" >nul 2>&1
if !ERRORLEVEL! NEQ 0 goto :try_python
set "PY_CMD=py"
goto :python_found

:try_python
where python >nul 2>&1
if !ERRORLEVEL! NEQ 0 goto :no_python
python -c "import sys; print(sys.executable)" >nul 2>&1
if !ERRORLEVEL! NEQ 0 goto :no_python
set "PY_CMD=python"

:python_found
echo [1/4] Python found:
!PY_CMD! -c "import sys; print('       ' + sys.executable + ' (' + sys.version.split()[0] + ')')"
if !ERRORLEVEL! NEQ 0 goto :no_python
echo.

set "PIP_OPT="
if /I "%~1"=="upgrade" set "PIP_OPT=--upgrade"

:: ---- 2 - ensure and upgrade pip ----
echo [2/4] Checking and updating pip...
!PY_CMD! -m ensurepip --upgrade >nul 2>&1
!PY_CMD! -m pip install --upgrade pip >nul 2>&1
if !ERRORLEVEL! NEQ 0 !PY_CMD! -m pip install --user --upgrade pip >nul 2>&1
echo.

:: ---- 3 - install packages (requirements.txt -> core fallback -> --user fallback) ----
echo [3/4] Installing packages from requirements.txt...
!PY_CMD! -m pip install !PIP_OPT! -r "%~dp0requirements.txt"
if !ERRORLEVEL! EQU 0 goto :install_extra

echo.
echo [WARN] Batch install failed - retrying core packages individually...
set "CORE_PKGS=fastapi uvicorn requests[socks] PySocks msgpack zstandard cryptography pydantic"
!PY_CMD! -m pip install !PIP_OPT! !CORE_PKGS!
if !ERRORLEVEL! EQU 0 goto :try_mitm_opt

echo [WARN] Retrying core packages with --user (no Admin required)...
!PY_CMD! -m pip install --user !PIP_OPT! !CORE_PKGS!
if !ERRORLEVEL! NEQ 0 goto :install_failed

:try_mitm_opt
echo.
echo        Installing optional package: mitmproxy...
!PY_CMD! -m pip install !PIP_OPT! mitmproxy >nul 2>&1
if !ERRORLEVEL! NEQ 0 !PY_CMD! -m pip install --user !PIP_OPT! mitmproxy >nul 2>&1
if !ERRORLEVEL! NEQ 0 echo [WARN] mitmproxy failed (HTTP/ADB/Vault still work; only capture is disabled)

:install_extra
echo.
echo        Installing optional package: capstone...
!PY_CMD! -m pip install !PIP_OPT! capstone >nul 2>&1
if !ERRORLEVEL! NEQ 0 !PY_CMD! -m pip install --user !PIP_OPT! capstone >nul 2>&1
if !ERRORLEVEL! NEQ 0 echo [WARN] capstone skipped (not required for main app)
echo.

:: ---- 4 - verify imports & prepare runtime folders ----
echo [4/4] Verifying imports and runtime folders...
if not exist "%~dp0accounts" mkdir "%~dp0accounts" >nul 2>&1
if not exist "%~dp0accounts_failed" mkdir "%~dp0accounts_failed" >nul 2>&1
if not exist "%~dp0accounts_inbox" mkdir "%~dp0accounts_inbox" >nul 2>&1
if not exist "%~dp0bin" mkdir "%~dp0bin" >nul 2>&1

!PY_CMD! -c "import fastapi, uvicorn, requests, socks, msgpack, zstandard, cryptography, pydantic, pes_api.server; print('       [OK] All core imports succeeded!')"
if !ERRORLEVEL! NEQ 0 goto :verify_failed

echo.
echo ============================================
echo    Installation Complete
echo ============================================
echo    Start Dashboard: double-click run_api.bat
echo    CLI Creator:     double-click create_ids.bat
echo.
if /I "%~1"=="--no-pause" exit /b 0
pause
exit /b 0

:: ---------------------------------------------------------
:missing_req
echo [ERROR] requirements.txt or pes_api\server.py not found in this folder.
echo         Place install.bat in the project root directory.
echo.
if /I "%~1"=="--no-pause" exit /b 1
pause
exit /b 1

:no_python
echo [ERROR] Python not found (Python 3.10+ required).
echo.
echo   Download from: https://www.python.org/downloads/
echo   * Check "Add python.exe to PATH" and "py launcher" during setup.
echo.
if /I "%~1"=="--no-pause" exit /b 1
pause
exit /b 1

:install_failed
echo.
echo ============================================
echo   [ERROR] Failed to install core packages
echo ============================================
echo   1. Check your internet connection / disable VPN temporarily
echo   2. Make sure Python 3.10 - 3.12 (64-bit) is installed with PATH enabled
echo   3. Try running Command Prompt as Administrator and launch install.bat
echo.
if /I "%~1"=="--no-pause" exit /b 1
pause
exit /b 1

:verify_failed
echo.
echo [ERROR] Install finished but one or more imports failed.
echo         If multiple Python versions exist, run: %PY_CMD% -m pip install -r requirements.txt
echo.
if /I "%~1"=="--no-pause" exit /b 1
pause
exit /b 1
