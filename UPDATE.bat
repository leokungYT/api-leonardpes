@echo off
setlocal enabledelayedexpansion
chcp 65001 >nul 2>&1

:: =========================================================
::  PES ID API (api-leonardpes) - Auto Update (ZIP)
::  repo: https://github.com/leokungYT/api-leonardpes   branch: main
:: =========================================================
::  วิธีใช้: ดับเบิลคลิก UPDATE.bat ในโฟลเดอร์โปรเจกต์ (ที่มี run_api.bat และ pes_api\)
::          หรือรัน "UPDATE.bat force" เพื่อบังคับอัปเดตซ้ำ
::
::  วิธีทำงาน: โหลด ZIP ของ branch main -> แตก -> robocopy ทับ
::    - ไม่ต้องมี git ไม่ต้อง clone ไม่ต้อง login
::    - ไฟล์บัญชี (.dat), failed, inbox, proxy และข้อมูลที่จับมาไม่ถูกเขียนทับ
::
::  NOTE สำหรับคนแก้ไฟล์นี้:
::    ห้ามเขียน if (...) ที่มีหลายบรรทัดซ้อนกัน cmd.exe จะกินบรรทัด
::    ถัดไปหายไปเงียบ ๆ - ใช้ goto กับ label แทน
::    ห้ามเขียนทับ UPDATE.bat เองระหว่างรัน - ดู SKIP ที่ robocopy
:: =========================================================

set "REPO_OWNER=leokungYT"
set "REPO_NAME=api-leonardpes"
set "REPO_BRANCH=main"
set "REPO_ZIP=https://github.com/%REPO_OWNER%/%REPO_NAME%/archive/refs/heads/%REPO_BRANCH%.zip"
set "REPO_API=https://api.github.com/repos/%REPO_OWNER%/%REPO_NAME%/commits/%REPO_BRANCH%"
set "ZIP_NAME=_update_pkg.zip"
set "EXTRACT_DIR=_update_unpack"
set "STAMP_FILE=.update_stamp"

cd /d "%~dp0"

echo.
echo ============================================
echo    PES ID API Auto Update (ZIP)
echo    %REPO_OWNER%/%REPO_NAME% @ %REPO_BRANCH%
echo ============================================
echo.

:: ---- 0 - must be the project folder ----
if not exist "%~dp0pes_api\server.py" goto :not_project
echo [INFO] โปรเจกต์: %CD%
echo.

:: ---- 1 - kill whatever holds the files open ----
echo [1/6] ปิดโปรเซสที่อาจล็อกไฟล์...
tasklist /FI "IMAGENAME eq python.exe" 2>nul | findstr /I "python.exe" >nul
if !ERRORLEVEL! NEQ 0 goto :kill_pythonw
echo        พบ python.exe - ปิด...
taskkill /F /IM python.exe >nul 2>&1

:kill_pythonw
taskkill /F /IM pythonw.exe >nul 2>&1
taskkill /F /IM py.exe >nul 2>&1
timeout /t 2 /nobreak >nul 2>&1
echo.

:: ---- 2 - current version, for the "anything new?" check ----
set "OLD_STAMP=(ไม่ทราบ)"
if exist "%STAMP_FILE%" for /f "usebackq delims=" %%s in ("%STAMP_FILE%") do set "OLD_STAMP=%%s"
echo [2/6] เวอร์ชันปัจจุบัน: !OLD_STAMP!
echo.

:: ---- 2b - check latest commit SHA ----
echo        เช็คว่ามีของใหม่ไหม...
set "REMOTE_SHA="
curl -s -H "User-Agent: pes-api-updater" --connect-timeout 8 --max-time 15 "%REPO_API%" -o "%TEMP%\pes_sha.json" >nul 2>&1
if not exist "%TEMP%\pes_sha.json" goto :sha_unknown
for /f "tokens=2 delims=:" %%a in ('findstr /C:"\"sha\"" "%TEMP%\pes_sha.json"') do if not defined REMOTE_SHA (
    set "_t=%%a"
    set "_t=!_t: =!"
    set "_t=!_t:"=!"
    set "_t=!_t:,=!"
    set "REMOTE_SHA=!_t!"
)
del "%TEMP%\pes_sha.json" >nul 2>&1

:sha_unknown
if /I "%~1"=="force" goto :need_update
if not defined REMOTE_SHA goto :need_update
if not exist "%STAMP_FILE%" goto :need_update
findstr /C:"!REMOTE_SHA!" "%STAMP_FILE%" >nul 2>&1
if !ERRORLEVEL! EQU 0 goto :up_to_date

:need_update
if defined REMOTE_SHA echo        พบของใหม่: !REMOTE_SHA!
echo.
goto :do_backup

:up_to_date
echo.
echo ============================================
echo    ไม่มีอะไรใหม่ - เป็นเวอร์ชันล่าสุดอยู่แล้ว
echo ============================================
echo    commit: !REMOTE_SHA!
echo    (ถ้าต้องการบังคับอัปเดตซ้ำ: UPDATE.bat force)
echo.
pause
exit /b 0

:do_backup

:: ---- 3 - back up files people hand-edit ----
echo [3/6] สำรองไฟล์สำคัญ...
set "BACKUP="
for /f "delims=" %%t in ('powershell -NoProfile -Command "Get-Date -Format yyyyMMdd_HHmmss" 2^>nul') do set "BACKUP=backup_%%t"
if not defined BACKUP set "BACKUP=backup_latest"
if exist "%BACKUP%" rd /s /q "%BACKUP%" >nul 2>&1
mkdir "%BACKUP%" >nul 2>&1
if exist "run_api.bat" copy /Y "run_api.bat" "%BACKUP%\" >nul 2>&1
if exist "create_ids.bat" copy /Y "create_ids.bat" "%BACKUP%\" >nul 2>&1
if exist "pes_api\protocol.json" (mkdir "%BACKUP%\pes_api" >nul 2>&1 & copy /Y "pes_api\protocol.json" "%BACKUP%\pes_api\" >nul 2>&1)
if exist "pes_api\web\index.html" (mkdir "%BACKUP%\pes_api\web" >nul 2>&1 & copy /Y "pes_api\web\index.html" "%BACKUP%\pes_api\web\" >nul 2>&1)
if exist "pes_api\server.py" (if not exist "%BACKUP%\pes_api" mkdir "%BACKUP%\pes_api" >nul 2>&1)
if exist "pes_api\server.py" copy /Y "pes_api\server.py" "%BACKUP%\pes_api\" >nul 2>&1
if exist "pes_api\flows\reroll_runner.py" (mkdir "%BACKUP%\pes_api\flows" >nul 2>&1 & copy /Y "pes_api\flows\reroll_runner.py" "%BACKUP%\pes_api\flows\" >nul 2>&1)
if exist "pes_api\flows\dat_vault.py" (if not exist "%BACKUP%\pes_api\flows" mkdir "%BACKUP%\pes_api\flows" >nul 2>&1)
if exist "pes_api\flows\dat_vault.py" copy /Y "pes_api\flows\dat_vault.py" "%BACKUP%\pes_api\flows\" >nul 2>&1
echo        ^> %BACKUP%
echo.

:: ---- 4 - download ----
echo [4/6] ดาวน์โหลดเวอร์ชันล่าสุด...
if exist "%ZIP_NAME%" del /q "%ZIP_NAME%" >nul 2>&1

nslookup codeload.github.com >nul 2>&1
if !ERRORLEVEL! EQU 0 goto :dns_ok
echo        [DNS] codeload.github.com ไม่ตอบ - flush แล้วลองใหม่
ipconfig /flushdns >nul 2>&1
timeout /t 2 /nobreak >nul 2>&1

:dns_ok
set "DL_OK=0"
curl -k -L --retry 2 --retry-delay 3 --connect-timeout 15 -s "%REPO_ZIP%" -o "%ZIP_NAME%" >nul 2>&1
if !ERRORLEVEL! NEQ 0 goto :dl_ps
if not exist "%ZIP_NAME%" goto :dl_ps
for %%A in ("%ZIP_NAME%") do set "DL_SIZE=%%~zA"
if !DL_SIZE! LSS 10000 goto :dl_ps
set "DL_OK=1"
echo        ดาวน์โหลดแล้ว ^(!DL_SIZE! bytes^)
goto :dl_done

:dl_ps
echo        curl ไม่สำเร็จ - ลอง PowerShell...
powershell -NoProfile -Command "[Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12; try { Invoke-WebRequest -Uri '%REPO_ZIP%' -OutFile '%ZIP_NAME%' -UseBasicParsing -TimeoutSec 90; exit 0 } catch { exit 1 }" >nul 2>&1
if !ERRORLEVEL! NEQ 0 goto :dl_failed
if not exist "%ZIP_NAME%" goto :dl_failed
for %%A in ("%ZIP_NAME%") do set "DL_SIZE=%%~zA"
if !DL_SIZE! LSS 10000 goto :dl_failed
set "DL_OK=1"
echo        ดาวน์โหลดแล้ว ^(PowerShell - !DL_SIZE! bytes^)

:dl_done

:: ---- 5 - extract ----
echo [5/6] แตกไฟล์...
if exist "%EXTRACT_DIR%" rd /s /q "%EXTRACT_DIR%" >nul 2>&1
powershell -NoProfile -Command "Expand-Archive -Path '%ZIP_NAME%' -DestinationPath '%EXTRACT_DIR%' -Force" >nul 2>&1
if not exist "%EXTRACT_DIR%" goto :extract_failed

set "SRC="
for /d %%d in ("%EXTRACT_DIR%\*") do set "SRC=%%d"
if not defined SRC goto :extract_failed
if not exist "%SRC%\pes_api\server.py" goto :extract_failed
echo        ^> %SRC%
echo.

:: ---- 6 - copy over ----
:: Never replace UPDATE.bat itself or local account/proxy/capture directories.
echo [6/6] เขียนทับไฟล์...
robocopy "%SRC%" "%CD%" /E /IS /NJH /NJS /NP /R:2 /W:1 ^
    /XD ".git" "%BACKUP%" "%EXTRACT_DIR%" ^
        "accounts" "accounts_failed" "accounts_inbox" ^
        "pes_api\_captures" "pes_api\_artifacts" "pes_api\_certs" ^
        "%SRC%\accounts" "%SRC%\accounts_failed" "%SRC%\accounts_inbox" ^
        "%SRC%\pes_api\_captures" "%SRC%\pes_api\_artifacts" "%SRC%\pes_api\_certs" ^
        "bin\certs" "bin\process" "bin\frida" ^
        "inputID" "outputID" ^
        "_tmp" "__pycache__" ".venv" "venv" ^
    /XF "proxy.txt" "proxy.ini" "proxy_runtime.json" ^
        "settings.json" "session.json" "LinkURL.ini" "ui_state.json" ^
        "failed_manifest.json" "*.dat" ^
        "UPDATE.bat" ".update_stamp" >nul 2>&1
set "RC=!ERRORLEVEL!"

:: robocopy: 0-7 = success (8+ = some files failed)
if !RC! GEQ 8 goto :copy_partial
echo        เขียนทับเรียบร้อย

:: ---- repair line endings: GitHub zips can be LF-only and LF .bat will not run ----
powershell -NoProfile -Command "$ErrorActionPreference='SilentlyContinue'; Get-ChildItem '%CD%' -Recurse -Include *.bat,*.cmd | Where-Object { $_.FullName -notmatch '\\(\.git|backup_|_update_unpack)\\' } | ForEach-Object { try { $b=[IO.File]::ReadAllBytes($_.FullName); $need=$false; for($i=0;$i -lt $b.Length;$i++){ if($b[$i] -eq 10 -and ($i -eq 0 -or $b[$i-1] -ne 13)){ $need=$true; break } }; if($need){ $o=New-Object System.Collections.Generic.List[byte]; for($i=0;$i -lt $b.Length;$i++){ if($b[$i] -eq 10 -and ($i -eq 0 -or $b[$i-1] -ne 13)){ $o.Add(13) }; $o.Add($b[$i]) }; [IO.File]::WriteAllBytes($_.FullName,$o.ToArray()) } } catch {} }" >nul 2>&1

:: ---- stamp + cleanup ----
if defined REMOTE_SHA (
    echo !REMOTE_SHA!  ^|  อัปเดต %DATE% %TIME% ^(ZIP^) > "%STAMP_FILE%"
) else (
    echo unknown  ^|  อัปเดต %DATE% %TIME% ^(ZIP^) > "%STAMP_FILE%"
)
del /q "%ZIP_NAME%" >nul 2>&1
rd /s /q "%EXTRACT_DIR%" >nul 2>&1
call :prune_backups

echo.
echo ============================================
echo    อัปเดตสำเร็จ
echo ============================================
echo    สำรองไฟล์เดิมไว้ที่: %BACKUP%
echo    (ถ้าเคยแก้ Client Version / App Hash เอง ดูคืนได้จาก %BACKUP%\pes_api\protocol.json)
echo.
echo    เริ่มใช้งาน: ดับเบิลคลิก run_api.bat
echo    ถ้าเบราว์เซอร์โชว์หน้าเก่า: กด Ctrl+F5
echo.
pause
exit /b 0

:: ---------------------------------------------------------
:not_project
echo [ERROR] ไม่พบ pes_api\server.py ในโฟลเดอร์นี้
echo.
echo   วาง UPDATE.bat ไว้ในโฟลเดอร์โปรเจกต์ที่มี run_api.bat และ pes_api\
echo.
pause
exit /b 1

:dl_failed
echo.
echo ============================================
echo   [ERROR] ดาวน์โหลดไม่สำเร็จ
echo ============================================
echo   1. เน็ตหลุด / DNS พัง - ipconfig /flushdns แล้วรันใหม่
echo   2. VPN ค้าง - ปิด VPN แล้วลองใหม่
echo   3. repo ถูกตั้งเป็น private หรือเปลี่ยนชื่อ/branch - ตรวจ REPO_OWNER / REPO_NAME / REPO_BRANCH ด้านบนของ UPDATE.bat
echo.
if exist "%ZIP_NAME%" del /q "%ZIP_NAME%" >nul 2>&1
if exist "%BACKUP%" rd /s /q "%BACKUP%" >nul 2>&1
pause
exit /b 1

:extract_failed
echo.
echo [ERROR] แตกไฟล์ไม่สำเร็จ - ZIP อาจเสีย หรือโครงสร้างโฟลเดอร์ไม่ตรง
echo.
if exist "%ZIP_NAME%" del /q "%ZIP_NAME%" >nul 2>&1
if exist "%EXTRACT_DIR%" rd /s /q "%EXTRACT_DIR%" >nul 2>&1
if exist "%BACKUP%" rd /s /q "%BACKUP%" >nul 2>&1
pause
exit /b 1

:copy_partial
echo.
echo ============================================
echo   [ERROR] เขียนทับไม่ครบ ^(robocopy !RC!^)
echo ============================================
echo   มีไฟล์ที่ก๊อปไม่ได้ ส่วนใหญ่เพราะยังเปิดโปรแกรมอยู่
echo   ปิดหน้าต่างบอท/panel ทุกตัว แล้วรันไฟล์นี้ใหม่
echo.
echo   สำรองของเดิมไว้ที่: %BACKUP%
echo.
pause
exit /b 1

:: keep the 3 newest backups
:prune_backups
set "N=0"
for /f "delims=" %%d in ('dir /b /ad /o-n "backup_*" 2^>nul') do (
    set /a N+=1
    if !N! GTR 3 rd /s /q "%%d" >nul 2>&1
)
exit /b 0
