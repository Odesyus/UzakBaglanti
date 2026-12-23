@echo off
title Phone Bridge - Otomatik Kurulum
cd /d "%~dp0"

echo ========================================================
echo   Phone Bridge - Ilk Kurulum Baslatiliyor
echo ========================================================
echo.

where python >nul 2>nul
if errorlevel 1 (
    echo [HATA] Python bulunamadi! Lutfen once Python 3.10+ yukleyin.
    pause
    exit /b 1
)

if not exist "venv\Scripts\python.exe" (
    echo [1/4] Python sanal ortami (venv) olusturuluyor...
    python -m venv venv
)

echo [2/4] Python paketleri yukleniyor (Flask, PyAV, Pillow, sounddevice)...
"venv\Scripts\python.exe" -m pip install --upgrade pip --quiet
"venv\Scripts\python.exe" -m pip install -r requirements.txt

if not exist "tools" mkdir tools

if not exist "tools\platform-tools\adb.exe" (
    echo [3/4] Android ADB (platform-tools) indiriliyor...
    curl.exe -L --ssl-no-revoke -o "tools\platform-tools.zip" "https://dl.google.com/android/repository/platform-tools-latest-windows.zip"
    powershell -NoProfile -Command "Expand-Archive -Path 'tools\platform-tools.zip' -DestinationPath 'tools' -Force"
    del /q "tools\platform-tools.zip" 2>nul
)

if not exist "tools\scrcpy-server" (
    echo [4/4] scrcpy-server v3.1 indiriliyor...
    curl.exe -L --ssl-no-revoke -o "tools\scrcpy-server" "https://github.com/Genymobile/scrcpy/releases/download/v3.1/scrcpy-server-v3.1"
)

if not exist "tools\scrcpy-server-v5.2" (
    echo [4/4] scrcpy-server v5.2 (VOICE_CALL ses destekli) indiriliyor...
    curl.exe -L --ssl-no-revoke -o "tools\scrcpy-server-v5.2" "https://github.com/Genymobile/scrcpy/releases/download/v5.2/scrcpy-server-v5.2"
)

echo.
echo ========================================================
echo   Kurulum Tamamlandi!
echo   Simdi Baslat_PhoneBridge.bat dosyasina cift tiklayin.
echo ========================================================
pause
