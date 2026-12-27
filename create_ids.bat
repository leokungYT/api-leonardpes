@echo off
title PES Headless ID Creator
cd /d "%~dp0"
set /p COUNT="How many IDs to create [default 10]: "
if "%COUNT%"=="" set COUNT=10
py -m pes_api create-id --count %COUNT% --mode http --proxy-file "C:\Users\leoku\Downloads\Webshare 100 proxies.txt" --sync-input
pause
