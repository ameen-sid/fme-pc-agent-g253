@echo off
setlocal EnableExtensions EnableDelayedExpansion

set "APP_DIR=%~dp0"
if "%APP_DIR:~-1%"=="\" set "APP_DIR=%APP_DIR:~0,-1%"
set "SERVICE_NAME=G253_Agent"

net session >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Administrator privileges are required.
    pause
    exit /b 1
)

set "NSSM_EXE="
if exist "%APP_DIR%\nssm.exe" (
    set "NSSM_EXE=%APP_DIR%\nssm.exe"
) else (
    for /f "delims=" %%N in ('where nssm 2^>nul') do (
        if "!NSSM_EXE!"=="" set "NSSM_EXE=%%N"
    )
)
if "%NSSM_EXE%"=="" (
    echo [ERROR] nssm.exe was not found in PATH or in "%APP_DIR%".
    pause
    exit /b 1
)

"%NSSM_EXE%" stop "%SERVICE_NAME%"
"%NSSM_EXE%" remove "%SERVICE_NAME%" confirm
pause
