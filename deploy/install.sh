#!/usr/bin/env bash
# Установка бота на Ubuntu/Debian VPS одной командой (из корня клонированного репо):
#   sudo bash deploy/install.sh
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
APP_USER="${APP_USER:-botuser}"
SERVICE_NAME="${SERVICE_NAME:-br-bot}"
# Канонический путь на VPS. Можно переопределить: APP_DIR=/opt/bot sudo -E bash deploy/install.sh
APP_DIR="${APP_DIR:-/home/${APP_USER}/black-russia-bot}"

echo "=== install: source=$ROOT → target=$APP_DIR (user=$APP_USER) ==="

if [[ "$(id -u)" -ne 0 ]]; then
  echo "Запустите от root: sudo bash deploy/install.sh"
  exit 1
fi

export DEBIAN_FRONTEND=noninteractive
apt-get update -y
apt-get install -y python3 python3-venv python3-pip git ca-certificates rsync

# Пользователь под бота
if ! id "$APP_USER" &>/dev/null; then
  adduser --disabled-password --gecos "" "$APP_USER"
fi

# Код: если запускаем НЕ из целевой папки — копируем/rsync
mkdir -p "$(dirname "$APP_DIR")"
if [[ "$ROOT" != "$APP_DIR" ]]; then
  # .git копируем специально — иначе deploy/update.sh не сможет делать git pull
  rsync -a --delete \
    --exclude '.venv' \
    --exclude '__pycache__' \
    --exclude '*.db' \
    --exclude '*.db-shm' \
    --exclude '*.db-wal' \
    --exclude '.env' \
    "$ROOT"/ "$APP_DIR"/
fi

chown -R "$APP_USER:$APP_USER" "$APP_DIR"

# .env
if [[ ! -f "$APP_DIR/.env" ]]; then
  if [[ -f "$APP_DIR/.env.example" ]]; then
    cp "$APP_DIR/.env.example" "$APP_DIR/.env"
    # Прод-дефолты для слабого VPS
    {
      echo ""
      echo "# --- auto from install.sh ---"
      echo "OCR_DEBUG_IMAGE=0"
      echo "CPU_WORKERS=2"
      echo "FINANCE_EASYOCR=lastresort"
    } >> "$APP_DIR/.env"
    chmod 600 "$APP_DIR/.env"
    chown "$APP_USER:$APP_USER" "$APP_DIR/.env"
    echo ""
    echo "!!! Создан $APP_DIR/.env — ЗАПОЛНИТЕ BOT_TOKEN, ADMIN_ID, OWNER_RECOVERY_PASSWORD"
    echo "    nano $APP_DIR/.env"
    echo ""
  else
    echo "Нет .env.example — прерываю"
    exit 1
  fi
else
  chmod 600 "$APP_DIR/.env"
  chown "$APP_USER:$APP_USER" "$APP_DIR/.env"
  echo ".env уже есть — не трогаю"
fi

# venv + deps
sudo -u "$APP_USER" bash -lc "
  cd '$APP_DIR'
  python3 -m venv .venv
  . .venv/bin/activate
  pip install --upgrade pip
  pip install -r requirements.txt
"

# systemd
UNIT="/etc/systemd/system/${SERVICE_NAME}.service"
sed \
  -e "s|/home/botuser/black-russia-bot|${APP_DIR}|g" \
  -e "s|User=botuser|User=${APP_USER}|g" \
  -e "s|Group=botuser|Group=${APP_USER}|g" \
  "$APP_DIR/deploy/br-bot.service" > "$UNIT"

systemctl daemon-reload
systemctl enable "$SERVICE_NAME"

echo ""
echo "=== Установка файлов готова ==="
echo "1) Заполните секреты:  nano $APP_DIR/.env"
echo "2) Проверка:           sudo -u $APP_USER $APP_DIR/.venv/bin/python $APP_DIR/deploy/preflight.py"
echo "3) Старт:              sudo systemctl start $SERVICE_NAME"
echo "4) Логи:               sudo journalctl -u $SERVICE_NAME -f"
echo ""
echo "Обновление кода позже: sudo bash $APP_DIR/deploy/update.sh"
