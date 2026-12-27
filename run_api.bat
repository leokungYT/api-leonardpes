@echo off
title PES ID API Web Dashboard
cd /d "%~dp0"
start "" http://127.0.0.1:8000/
py -m pes_api serve --host 127.0.0.1 --port 8000
pause
