@echo off
setlocal enabledelayedexpansion
title PES ID API - Auto Update

:: =========================================================
::  PES ID API (api-leonardpes) - Auto Update (ZIP)
::  repo: https://github.com/leokungYT/api-leonardpes   branch: main
:: =========================================================
::  Usage:
::    Double-click UPDATE.bat in the project root folder
::    UPDATE.bat force = force update even if commit matches
::
::  NOTE:
::    Never use nested multi-line if (...) blocks in cmd.exe.
::    Use goto :label instead. Never overwrite UPDATE.bat while running.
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
echo [INFO] Project: %CD%
echo.

:: ---- 1 - kill processes holding files open ----
echo [1/6] Stopping running Python processes...
tasklist /FI "IMAGENAME eq python.exe" 2>nul | findstr /I "python.exe" >nul
if !ERRORLEVEL! NEQ 0 goto :kill_pythonw
echo        Stopping python.exe...
taskkill /F /IM python.exe >nul 2>&1

:kill_pythonw
taskkill /F /IM pythonw.exe >nul 2>&1
taskkill /F /IM py.exe >nul 2>&1
timeout /t 2 /nobreak >nul 2>&1
echo.

:: ---- 2 - current version check ----
set "OLD_STAMP=(unknown)"
if exist "%STAMP_FILE%" for /f "usebackq delims=" %%s in ("%STAMP_FILE%") do set "OLD_STAMP=%%s"
echo [2/6] Current version: !OLD_STAMP!
echo.

:: ---- 2b - check remote commit SHA ----
echo        Checking remote commit...
set "REMOTE_SHA="
curl -s -H "User-Agent: pes-api-updater" --connect-timeout 8 --max-time 15 "%REPO_API%" -o "%TEMP%\pes_sha.json" >nul 2>&1
if not exist "%TEMP%\pes_sha.json" goto :sha_unknown
for /f "tokens=2 delims=:," %%a in ('findstr /C:"\"sha\"" "%TEMP%\pes_sha.json"') do if not defined REMOTE_SHA (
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
if defined REMOTE_SHA echo        New commit found: !REMOTE_SHA!
echo.
goto :do_backup

:up_to_date
echo.
echo ============================================
echo    Already up to date
echo ============================================
echo    commit: !REMOTE_SHA!
echo    (Run "UPDATE.bat force" to re-apply anyway)
echo.
pause
exit /b 0

:do_backup

:: ---- 3 - backup hand-edited files ----
echo [3/6] Backing up key files...
set "BACKUP="
for /f "delims=" %%t in ('powershell -NoProfile -Command "Get-Date -Format yyyyMMdd_HHmmss" 2^>nul') do set "BACKUP=backup_%%t"
if not defined BACKUP set "BACKUP=backup_latest"
if exist "%BACKUP%" rd /s /q "%BACKUP%" >nul 2>&1
mkdir "%BACKUP%" >nul 2>&1
if exist "run_api.bat" copy /Y "run_api.bat" "%BACKUP%\" >nul 2>&1
if exist "create_ids.bat" copy /Y "create_ids.bat" "%BACKUP%\" >nul 2>&1
if exist "install.bat" copy /Y "install.bat" "%BACKUP%\" >nul 2>&1
if exist "pes_api\protocol.json" (mkdir "%BACKUP%\pes_api" >nul 2>&1 & copy /Y "pes_api\protocol.json" "%BACKUP%\pes_api\" >nul 2>&1)
if exist "pes_api\web\index.html" (mkdir "%BACKUP%\pes_api\web" >nul 2>&1 & copy /Y "pes_api\web\index.html" "%BACKUP%\pes_api\web\" >nul 2>&1)
if exist "pes_api\server.py" (if not exist "%BACKUP%\pes_api" mkdir "%BACKUP%\pes_api" >nul 2>&1)
if exist "pes_api\server.py" copy /Y "pes_api\server.py" "%BACKUP%\pes_api\" >nul 2>&1
if exist "pes_api\flows\reroll_runner.py" (mkdir "%BACKUP%\pes_api\flows" >nul 2>&1 & copy /Y "pes_api\flows\reroll_runner.py" "%BACKUP%\pes_api\flows\" >nul 2>&1)
if exist "pes_api\flows\dat_vault.py" (if not exist "%BACKUP%\pes_api\flows" mkdir "%BACKUP%\pes_api\flows" >nul 2>&1)
if exist "pes_api\flows\dat_vault.py" copy /Y "pes_api\flows\dat_vault.py" "%BACKUP%\pes_api\flows\" >nul 2>&1
echo        ^> %BACKUP%
echo.

:: ---- 4 - download ZIP ----
echo [4/6] Downloading latest release ZIP...
if exist "%ZIP_NAME%" del /q "%ZIP_NAME%" >nul 2>&1

nslookup codeload.github.com >nul 2>&1
if !ERRORLEVEL! EQU 0 goto :dns_ok
echo        [DNS] codeload.github.com not responding - flushing DNS...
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
echo        Downloaded ^(!DL_SIZE! bytes^)
goto :dl_done

:dl_ps
echo        curl failed - trying PowerShell...
powershell -NoProfile -Command "[Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12; try { Invoke-WebRequest -Uri '%REPO_ZIP%' -OutFile '%ZIP_NAME%' -UseBasicParsing -TimeoutSec 90; exit 0 } catch { exit 1 }" >nul 2>&1
if !ERRORLEVEL! NEQ 0 goto :dl_failed
if not exist "%ZIP_NAME%" goto :dl_failed
for %%A in ("%ZIP_NAME%") do set "DL_SIZE=%%~zA"
if !DL_SIZE! LSS 10000 goto :dl_failed
set "DL_OK=1"
echo        Downloaded ^(PowerShell - !DL_SIZE! bytes^)

:dl_done

:: ---- 5 - extract ----
echo [5/6] Extracting archive...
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
echo [6/6] Updating project files...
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
        "failed_manifest.json" "failed_events.jsonl" "*.dat" ^
        "UPDATE.bat" ".update_stamp" >nul 2>&1
set "RC=!ERRORLEVEL!"

if !RC! GEQ 8 goto :copy_partial
echo        Files updated successfully.

:: ---- repair CRLF on .bat / .cmd ----
powershell -NoProfile -Command "$ErrorActionPreference='SilentlyContinue'; Get-ChildItem '%CD%' -Recurse -Include *.bat,*.cmd | Where-Object { $_.FullName -notmatch '\\(\.git|backup_|_update_unpack)\\' } | ForEach-Object { try { $b=[IO.File]::ReadAllBytes($_.FullName); $need=$false; for($i=0;$i -lt $b.Length;$i++){ if($b[$i] -eq 10 -and ($i -eq 0 -or $b[$i-1] -ne 13)){ $need=$true; break } }; if($need){ $o=New-Object System.Collections.Generic.List[byte]; for($i=0;$i -lt $b.Length;$i++){ if($b[$i] -eq 10 -and ($i -eq 0 -or $b[$i-1] -ne 13)){ $o.Add(13) }; $o.Add($b[$i]) }; [IO.File]::WriteAllBytes($_.FullName,$o.ToArray()) } } catch {} }" >nul 2>&1

:: ---- stamp + cleanup ----
if defined REMOTE_SHA (
    echo !REMOTE_SHA!  ^|  Updated %DATE% %TIME% ^(ZIP^) > "%STAMP_FILE%"
) else (
    echo unknown  ^|  Updated %DATE% %TIME% ^(ZIP^) > "%STAMP_FILE%"
)
del /q "%ZIP_NAME%" >nul 2>&1
rd /s /q "%EXTRACT_DIR%" >nul 2>&1
call :prune_backups

echo.
echo ============================================
echo    Update Complete
echo ============================================
echo    Backup folder: %BACKUP%
echo    (Custom protocol.json backup: %BACKUP%\pes_api\protocol.json)
echo.
echo    If new packages were added: run install.bat
echo    Start Dashboard:            double-click run_api.bat
echo    If browser shows old UI:    press Ctrl+F5
echo.
pause
exit /b 0

:: ---------------------------------------------------------
:not_project
echo [ERROR] pes_api\server.py not found in this folder.
echo.
echo   Place UPDATE.bat in the project root containing run_api.bat and pes_api\
echo.
pause
exit /b 1

:dl_failed
echo.
echo ============================================
echo   [ERROR] Download Failed
echo ============================================
echo   1. Check network / DNS - try: ipconfig /flushdns
echo   2. Disable VPN and retry
echo   3. Verify REPO_OWNER / REPO_NAME / REPO_BRANCH at top of UPDATE.bat
echo.
if exist "%ZIP_NAME%" del /q "%ZIP_NAME%" >nul 2>&1
if exist "%BACKUP%" rd /s /q "%BACKUP%" >nul 2>&1
pause
exit /b 1

:extract_failed
echo.
echo [ERROR] Extraction failed - ZIP may be corrupt or invalid layout.
echo.
if exist "%ZIP_NAME%" del /q "%ZIP_NAME%" >nul 2>&1
if exist "%EXTRACT_DIR%" rd /s /q "%EXTRACT_DIR%" >nul 2>&1
if exist "%BACKUP%" rd /s /q "%BACKUP%" >nul 2>&1
pause
exit /b 1

:copy_partial
echo.
echo ============================================
echo   [ERROR] Partial Copy ^(robocopy !RC!^)
echo ============================================
echo   Some files could not be overwritten (likely locked by a running process).
echo   Close all bot/panel windows and run UPDATE.bat again.
echo.
echo   Backup saved at: %BACKUP%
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
