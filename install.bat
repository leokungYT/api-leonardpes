@echo off
setlocal enabledelayedexpansion
chcp 65001 >nul 2>&1
title PES ID API - Installer

:: =========================================================
::  PES ID API (api-leonardpes) - Full Dependency Installer
:: =========================================================
::  วิธีใช้: ดับเบิลคลิก install.bat ในโฟลเดอร์โปรเจกต์
::          "install.bat upgrade"     = อัปเดตแพ็กเกจทั้งหมดเป็นเวอร์ชันล่าสุด
::          "install.bat --no-pause"  = รันแบบไม่ต้องรอหยุดท้ายไฟล์
:: =========================================================

cd /d "%~dp0"

echo.
echo ============================================
echo    PES ID API - ติดตั้งแพ็กเกจทั้งหมด (pip)
echo ============================================
echo.

:: ---- 0 - verify project folder ----
if not exist "%~dp0requirements.txt" goto :missing_req
if not exist "%~dp0pes_api\server.py" goto :missing_req
echo [INFO] โฟลเดอร์: %CD%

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
echo [1/4] พบ Python:
!PY_CMD! -c "import sys; print('       ' + sys.executable + ' (' + sys.version.split()[0] + ')')"
if !ERRORLEVEL! NEQ 0 goto :no_python
echo.

set "PIP_OPT="
if /I "%~1"=="upgrade" set "PIP_OPT=--upgrade"

:: ---- 2 - ensure pip and upgrade pip ----
echo [2/4] ตรวจสอบและอัปเดต pip...
!PY_CMD! -m ensurepip --upgrade >nul 2>&1
!PY_CMD! -m pip install --upgrade pip >nul 2>&1
if !ERRORLEVEL! NEQ 0 !PY_CMD! -m pip install --user --upgrade pip >nul 2>&1
echo.

:: ---- 3 - install packages (requirements.txt -> core fallback -> --user fallback) ----
echo [3/4] ติดตั้งแพ็กเกจหลักจาก requirements.txt...
!PY_CMD! -m pip install !PIP_OPT! -r "%~dp0requirements.txt"
if !ERRORLEVEL! EQU 0 goto :install_extra

echo.
echo [WARN] ติดตั้งแบบรวมไม่สำเร็จ - ลองติดตั้งแพ็กเกจหลักทีละส่วน (ไม่รวมตัวเสริม)...
set "CORE_PKGS=fastapi uvicorn requests[socks] PySocks msgpack zstandard cryptography pydantic"
!PY_CMD! -m pip install !PIP_OPT! !CORE_PKGS!
if !ERRORLEVEL! EQU 0 goto :try_mitm_opt

echo [WARN] ลองติดตั้งด้วยโหมด --user (สำหรับเครื่องที่ไม่มีสิทธิ์ Admin)...
!PY_CMD! -m pip install --user !PIP_OPT! !CORE_PKGS!
if !ERRORLEVEL! NEQ 0 goto :install_failed

:try_mitm_opt
echo.
echo        ลองติดตั้งแพ็กเกจเสริม (mitmproxy)...
!PY_CMD! -m pip install !PIP_OPT! mitmproxy >nul 2>&1
if !ERRORLEVEL! NEQ 0 !PY_CMD! -m pip install --user !PIP_OPT! mitmproxy >nul 2>&1
if !ERRORLEVEL! NEQ 0 echo [WARN] mitmproxy ติดตั้งไม่สำเร็จ (ใช้งาน HTTP/ADB/Vault ได้ปกติ ยกเว้นคำสั่ง capture)

:install_extra
echo.
echo        ติดตั้งแพ็กเกจเสริม (capstone สำหรับ disasm_so)...
!PY_CMD! -m pip install !PIP_OPT! capstone >nul 2>&1
if !ERRORLEVEL! NEQ 0 !PY_CMD! -m pip install --user !PIP_OPT! capstone >nul 2>&1
if !ERRORLEVEL! NEQ 0 echo [WARN] capstone ติดตั้งไม่สำเร็จ (ไม่กระทบการใช้งานหลัก)
echo.

:: ---- 4 - verify imports & prepare runtime folders ----
echo [4/4] ตรวจสอบการ import และเตรียมโฟลเดอร์...
if not exist "%~dp0accounts" mkdir "%~dp0accounts" >nul 2>&1
if not exist "%~dp0accounts_failed" mkdir "%~dp0accounts_failed" >nul 2>&1
if not exist "%~dp0accounts_inbox" mkdir "%~dp0accounts_inbox" >nul 2>&1
if not exist "%~dp0bin" mkdir "%~dp0bin" >nul 2>&1

!PY_CMD! -c "import fastapi, uvicorn, requests, socks, msgpack, zstandard, cryptography, pydantic, pes_api.server; print('       [OK] Import ผ่านครบทุกตัว!')"
if !ERRORLEVEL! NEQ 0 goto :verify_failed

echo.
echo ============================================
echo    ติดตั้งสำเร็จครบทุกอย่างแล้ว
echo ============================================
echo    เริ่มใช้งาน Dashboard: ดับเบิลคลิก run_api.bat
echo    สร้างไอดีผ่าน CLI:      ดับเบิลคลิก create_ids.bat
echo.
if /I "%~1"=="--no-pause" exit /b 0
pause
exit /b 0

:: ---------------------------------------------------------
:missing_req
echo [ERROR] ไม่พบ requirements.txt หรือ pes_api\server.py ในโฟลเดอร์นี้
echo         กรุณาวาง install.bat ไว้ในโฟลเดอร์หลักของโปรเจกต์
echo.
if /I "%~1"=="--no-pause" exit /b 1
pause
exit /b 1

:no_python
echo [ERROR] ไม่พบ Python ในเครื่อง (ต้องติดตั้ง Python 3.10+ ก่อน)
echo.
echo   ดาวน์โหลดได้ที่: https://www.python.org/downloads/
echo   * ตอนติดตั้งอย่าลืมติ๊ก "Add python.exe to PATH" และ "py launcher"
echo.
if /I "%~1"=="--no-pause" exit /b 1
pause
exit /b 1

:install_failed
echo.
echo ============================================
echo   [ERROR] ติดตั้งแพ็กเกจหลักไม่สำเร็จ
echo ============================================
echo   แนวทางแก้ไข:
echo   1. ตรวจสอบการเชื่อมต่ออินเทอร์เน็ต / ปิด VPN ชั่วคราว
echo   2. ตรวจสอบว่าติดตั้ง Python 3.10 - 3.12 (64-bit) และเปิด Add to PATH แล้ว
echo   3. ลองรัน cmd เป็น Administrator แล้วเปิด install.bat ใหม่
echo.
if /I "%~1"=="--no-pause" exit /b 1
pause
exit /b 1

:verify_failed
echo.
echo [ERROR] ติดตั้งเสร็จแล้วแต่ import บางโมดูลไม่ผ่าน
echo         หากในเครื่องมี Python หลายเวอร์ชัน ลองรัน: %PY_CMD% -m pip install -r requirements.txt
echo.
if /I "%~1"=="--no-pause" exit /b 1
pause
exit /b 1
