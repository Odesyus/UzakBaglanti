#!/usr/bin/env bash
cd "$(dirname "$0")"

export PORT="${PORT:-5055}"
export PB_RELOAD="0"

while true; do
  echo "[*] Phone Bridge baslatiliyor (Port ${PORT})..."
  ./venv/bin/python bridge_server.py
  EC=$?
  if [ "$EC" -eq 42 ]; then
    echo "[*] Yeniden baslatma istendi, 1 saniye icinde aciliyor..."
    sleep 1
  else
    exit "$EC"
  fi
done
