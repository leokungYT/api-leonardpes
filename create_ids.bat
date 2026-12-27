@echo off
setlocal enabledelayedexpansion
title PES Headless ID Creator
cd /d "%~dp0"

set "PY_CMD="
py -c "import sys" >nul 2>&1
if !ERRORLEVEL! NEQ 0 goto :try_python
set "PY_CMD=py"
goto :py_ready

:try_python
python -c "import sys" >nul 2>&1
if !ERRORLEVEL! NEQ 0 goto :no_py
set "PY_CMD=python"

:py_ready
set /p COUNT="How many IDs to create [default 10]: "
if "%COUNT%"=="" set COUNT=10
!PY_CMD! -m pes_api create-id --count %COUNT% --mode http --proxy-file "C:\Users\leoku\Downloads\Webshare 100 proxies.txt" --sync-input
pause
exit /b 0

:no_py
echo [ERROR] Python not found. Install Python 3.10+ and run install.bat.
pause
exit /b 1
