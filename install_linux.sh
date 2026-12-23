#!/usr/bin/env bash
set -e

cd "$(dirname "$0")"

echo "========================================================"
echo "  Phone Bridge — Linux Sunucu Kurulumu"
echo "========================================================"

if ! command -v python3 >/dev/null 2>&1; then
  echo "[HATA] python3 bulunamadi! Once python3 yukleyin (sudo apt install -y python3 python3-venv)."
  exit 1
fi

if [ ! -d "venv" ]; then
  echo "[1/4] Python sanal ortami (venv) olusturuluyor..."
  python3 -m venv venv
fi

echo "[2/4] Python paketleri yukleniyor (Flask, PyAV, Pillow)..."
./venv/bin/pip install --upgrade pip -q
./venv/bin/pip install flask av pillow
# sounddevice opsiyonel (sunucuda PortAudio varsa kurulur, yoksa kurulumu bozmaz)
./venv/bin/pip install sounddevice -q 2>/dev/null || echo "[BILGI] sounddevice atlandi (USB ses ve VOICE_CALL icin gerekli degil)."

mkdir -p tools

if ! command -v adb >/dev/null 2>&1 && [ ! -x "tools/platform-tools/adb" ]; then
  echo "[3/4] Linux Android ADB (platform-tools) indiriliyor..."
  curl -fsSL -o tools/platform-tools.zip "https://dl.google.com/android/repository/platform-tools-latest-linux.zip"
  python3 -c "import zipfile; zipfile.ZipFile('tools/platform-tools.zip').extractall('tools')"
  rm -f tools/platform-tools.zip
  chmod +x tools/platform-tools/adb
else
  echo "[3/4] ADB hazir: $(command -v adb || echo ./tools/platform-tools/adb)"
fi

if [ ! -f "tools/scrcpy-server" ]; then
  echo "[4/4] scrcpy-server v3.1 indiriliyor..."
  curl -fsSL -o tools/scrcpy-server "https://github.com/Genymobile/scrcpy/releases/download/v3.1/scrcpy-server-v3.1"
fi

if [ ! -f "tools/scrcpy-server-v5.2" ]; then
  echo "[4/4] scrcpy-server v5.2 (VOICE_CALL destekli) indiriliyor..."
  curl -fsSL -o tools/scrcpy-server-v5.2 "https://github.com/Genymobile/scrcpy/releases/download/v5.2/scrcpy-server-v5.2"
fi

chmod +x start_linux.sh install_linux.sh

echo ""
echo "========================================================"
echo "  Kurulum Tamamlandi!"
echo "  Baslatmak icin:  ./start_linux.sh"
echo "  7/24 servis icin README.md'deki systemd adimina bakin."
echo "========================================================"
