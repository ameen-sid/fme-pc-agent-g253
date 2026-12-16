@echo off
setlocal EnableExtensions EnableDelayedExpansion

set "PYTHON_EXE="
set "APP_DIR=%~dp0"
if "%APP_DIR:~-1%"=="\" set "APP_DIR=%APP_DIR:~0,-1%"
set "SERVICE_NAME=G253_Agent"
set "ENTRY_SCRIPT=machine_status_agent.py"
set "VENV_DIR=%APP_DIR%\venv"
set "VENV_PYTHON=%VENV_DIR%\Scripts\python.exe"

net session >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Administrator privileges are required.
    echo Right-click install_service.bat and choose "Run as administrator".
    pause
    exit /b 1
)

set "BASE_PYTHON="
if exist "%VENV_PYTHON%" (
    set "PYTHON_EXE=%VENV_PYTHON%"
    goto :python_ready
)
if not "%PYTHON_EXE%"=="" set "BASE_PYTHON=%PYTHON_EXE%"
if "%BASE_PYTHON%"=="" (
    for /f "delims=" %%P in ('where python 2^>nul') do (
        echo %%P | findstr /i "WindowsApps" >nul
        if errorlevel 1 (
            if "!BASE_PYTHON!"=="" set "BASE_PYTHON=%%P"
        )
    )
)
if "%BASE_PYTHON%"=="" (
    for /f "delims=" %%P in ('py -3 -c "import sys; print(sys.executable)" 2^>nul') do (
        if "!BASE_PYTHON!"=="" set "BASE_PYTHON=%%P"
    )
)
if "%BASE_PYTHON%"=="" (
    echo [ERROR] Python was not found in PATH.
    pause
    exit /b 1
)

echo Creating virtual environment in "%VENV_DIR%"...
"%BASE_PYTHON%" -m venv "%VENV_DIR%"
if errorlevel 1 (
    set "PYTHON_EXE=%BASE_PYTHON%"
) else (
    set "PYTHON_EXE=%VENV_PYTHON%"
)

:python_ready
echo Using Python: "%PYTHON_EXE%"

if exist "%APP_DIR%\requirements.txt" (
    for /f "usebackq tokens=* delims=" %%L in ("%APP_DIR%\requirements.txt") do (
        set "LINE=%%L"
        if not "!LINE!"=="" if not "!LINE:~0,1!"=="#" (
            "%PYTHON_EXE%" -m pip install --no-input -r "%APP_DIR%\requirements.txt"
            goto :deps_done
        )
    )
)
:deps_done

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

if not exist "%APP_DIR%\logs" mkdir "%APP_DIR%\logs"
if not exist "%APP_DIR%\data" mkdir "%APP_DIR%\data"

sc query "%SERVICE_NAME%" >nul 2>&1
if not errorlevel 1 (
    "%NSSM_EXE%" stop "%SERVICE_NAME%" >nul 2>&1
    "%NSSM_EXE%" remove "%SERVICE_NAME%" confirm
    timeout /t 2 /nobreak >nul
)

"%NSSM_EXE%" install "%SERVICE_NAME%" "%PYTHON_EXE%" "-u %ENTRY_SCRIPT%"
if errorlevel 1 (
    echo [ERROR] nssm install failed.
    pause
    exit /b 1
)

"%NSSM_EXE%" set "%SERVICE_NAME%" AppDirectory "%APP_DIR%"
"%NSSM_EXE%" set "%SERVICE_NAME%" Start SERVICE_AUTO_START
"%NSSM_EXE%" set "%SERVICE_NAME%" AppStdout "%APP_DIR%\logs\service_out.log"
"%NSSM_EXE%" set "%SERVICE_NAME%" AppStderr "%APP_DIR%\logs\service_err.log"
"%NSSM_EXE%" set "%SERVICE_NAME%" AppRotateFiles 1
"%NSSM_EXE%" set "%SERVICE_NAME%" AppRotateBytes 1048576
"%NSSM_EXE%" set "%SERVICE_NAME%" AppExit Default Restart
"%NSSM_EXE%" set "%SERVICE_NAME%" AppRestartDelay 5000
"%NSSM_EXE%" set "%SERVICE_NAME%" AppStopMethodConsole 10000

sc failure "%SERVICE_NAME%" reset= 86400 actions= restart/5000/restart/5000/restart/5000

"%NSSM_EXE%" start "%SERVICE_NAME%"
timeout /t 2 /nobreak >nul
"%NSSM_EXE%" status "%SERVICE_NAME%"
pause
