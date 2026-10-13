#!/usr/bin/env bash
# Обновление с GitHub + рестарт сервиса.
#   sudo bash deploy/update.sh
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SERVICE_NAME="${SERVICE_NAME:-br-bot}"
APP_USER="${APP_USER:-botuser}"

echo "=== update in $ROOT ==="

cd "$ROOT"
if [[ -d .git ]]; then
  # Сохраняем локальный .env / БД
  if [[ "$(id -u)" -eq 0 ]]; then
    sudo -u "$APP_USER" git pull --ff-only
  else
    git pull --ff-only
  fi
else
  echo "Нет .git — пропускаю git pull (код обновляйте вручную)"
fi

if [[ "$(id -u)" -eq 0 ]]; then
  sudo -u "$APP_USER" bash -lc "
    cd '$ROOT'
    . .venv/bin/activate
    pip install -r requirements.txt
    python deploy/preflight.py
  "
  systemctl restart "$SERVICE_NAME"
  systemctl --no-pager --full status "$SERVICE_NAME" || true
else
  # без root — только зависимости и проверка
  # shellcheck disable=SC1091
  source .venv/bin/activate
  pip install -r requirements.txt
  python deploy/preflight.py
  echo "Перезапуск сервиса: sudo systemctl restart $SERVICE_NAME"
fi

echo "=== update done ==="
