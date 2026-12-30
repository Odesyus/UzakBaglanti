#!/usr/bin/env bash
cd "$(dirname "$0")"

export PORT="${PORT:-8080}"
export PB_RELOAD="0"
AUTO_UPDATE="${AUTO_UPDATE:-1}"
CHECK_INTERVAL="${CHECK_INTERVAL:-60}"

APP_PID=""
trap 'if [ -n "$APP_PID" ]; then kill "$APP_PID" 2>/dev/null || true; fi; exit 0' INT TERM

while true; do
  echo "[*] Phone Bridge baslatiliyor (Port ${PORT}) | Oto-Guncelleme: ${AUTO_UPDATE} (${CHECK_INTERVAL}s)..."
  ./venv/bin/python bridge_server.py &
  APP_PID=$!

  while kill -0 "$APP_PID" 2>/dev/null; do
    sleep "$CHECK_INTERVAL" &
    SLEEP_PID=$!
    wait "$SLEEP_PID" 2>/dev/null || true
    kill -0 "$APP_PID" 2>/dev/null || break

    if [ "$AUTO_UPDATE" = "1" ] && [ -d ".git" ]; then
      if git -c http.sslVerify=false fetch -q origin main 2>/dev/null; then
        LOCAL_REV=$(git rev-parse HEAD 2>/dev/null || echo "")
        REMOTE_REV=$(git rev-parse origin/main 2>/dev/null || echo "")
        if [ -n "$LOCAL_REV" ] && [ -n "$REMOTE_REV" ] && [ "$LOCAL_REV" != "$REMOTE_REV" ]; then
          echo "[AUTO-UPDATE] Yeni GitHub guncellemesi bulundu (${LOCAL_REV:0:7} -> ${REMOTE_REV:0:7}). Cekiliyor..."
          git -c http.sslVerify=false pull --ff-only origin main || git reset --hard origin/main
          chmod +x start_linux.sh install_linux.sh 2>/dev/null || true
          echo "[AUTO-UPDATE] Phone Bridge guncel kodla yeniden baslatiliyor..."
          kill "$APP_PID" 2>/dev/null || true
          wait "$APP_PID" 2>/dev/null || true
          exec bash "$0"
        fi
      fi
    fi
  done

  wait "$APP_PID"
  EC=$?
  if [ "$EC" -eq 42 ]; then
    echo "[*] Yeniden baslatma istendi, 1 saniye icinde aciliyor..."
    sleep 1
  else
    echo "[*] Phone Bridge durdu (kod: $EC). 3 sn sonra yeniden baslatiliyor..."
    sleep 3
  fi
done
