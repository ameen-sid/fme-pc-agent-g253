@echo off
setlocal EnableExtensions EnableDelayedExpansion

set "APP_DIR=%~dp0"
if "%APP_DIR:~-1%"=="\" set "APP_DIR=%APP_DIR:~0,-1%"
set "SERVICE_NAME=G253_Agent"

echo === Service Status ===
set "NSSM_EXE="
if exist "%APP_DIR%\nssm.exe" (
    set "NSSM_EXE=%APP_DIR%\nssm.exe"
) else (
    for /f "delims=" %%N in ('where nssm 2^>nul') do (
        if "!NSSM_EXE!"=="" set "NSSM_EXE=%%N"
    )
)
if not "%NSSM_EXE%"=="" (
    "%NSSM_EXE%" status "%SERVICE_NAME%"
) else (
    sc query "%SERVICE_NAME%"
)

echo.
echo === Last 20 Lines of logs\agent.log ===
if exist "%APP_DIR%\logs\agent.log" (
    powershell -NoProfile -Command "Get-Content -Path '%APP_DIR%\logs\agent.log' -Tail 20"
) else (
    echo (logs\agent.log not found yet)
)

echo.
echo === data\heartbeat.txt ===
if exist "%APP_DIR%\data\heartbeat.txt" (
    type "%APP_DIR%\data\heartbeat.txt"
) else (
    echo (data\heartbeat.txt not found yet)
)
pause
