@echo off
title Phone Bridge - Uzaktan Cihaz & Canli Ses Sunucusu (Port 5055)
cd /d "%~dp0"

:start
echo.
echo [*] Phone Bridge baslatiliyor...
if exist "venv\Scripts\python.exe" (
    "venv\Scripts\python.exe" bridge_server.py
) else if exist "..\venv\Scripts\python.exe" (
    "..\venv\Scripts\python.exe" bridge_server.py
) else (
    python bridge_server.py
)

if "%ERRORLEVEL%"=="42" (
    echo [*] Yeniden baslatma istendi, 1 saniye icinde aciliyor...
    timeout /t 1 /nobreak >nul
    goto :start
)

pause
