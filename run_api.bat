@echo off
setlocal enabledelayedexpansion
chcp 65001 >nul 2>&1
title PES ID API Web Dashboard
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
!PY_CMD! -c "import uvicorn, fastapi" >nul 2>&1
if !ERRORLEVEL! NEQ 0 goto :missing_deps

start "" http://127.0.0.1:8000/
!PY_CMD! -m pes_api serve --host 127.0.0.1 --port 8000
pause
exit /b 0

:missing_deps
echo [WARN] ยังไม่ได้ติดตั้งแพ็กเกจ (uvicorn / fastapi) - กำลังเรียก install.bat ให้อัตโนมัติ...
echo.
if exist "%~dp0install.bat" call "%~dp0install.bat" --no-pause
!PY_CMD! -c "import uvicorn, fastapi" >nul 2>&1
if !ERRORLEVEL! NEQ 0 goto :deps_still_missing
start "" http://127.0.0.1:8000/
!PY_CMD! -m pes_api serve --host 127.0.0.1 --port 8000
pause
exit /b 0

:deps_still_missing
echo.
echo [ERROR] กรุณารัน install.bat ให้สำเร็จก่อนเปิด run_api.bat
pause
exit /b 1

:no_py
echo [ERROR] ไม่พบ Python ในเครื่อง กรุณาติดตั้ง Python 3.10+ แล้วรัน install.bat
pause
exit /b 1
