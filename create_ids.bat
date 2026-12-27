@echo off
setlocal enabledelayedexpansion
chcp 65001 >nul 2>&1
title PES Headless ID Creator
cd /d "%~dp0"

set "PY_CMD=py"
py -c "import sys" >nul 2>&1
if !ERRORLEVEL! NEQ 0 set "PY_CMD=python"

set /p COUNT="How many IDs to create [default 10]: "
if "%COUNT%"=="" set COUNT=10
!PY_CMD! -m pes_api create-id --count %COUNT% --mode http --proxy-file "C:\Users\leoku\Downloads\Webshare 100 proxies.txt" --sync-input
pause
