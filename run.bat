@echo off
REM Локальный запуск. Для VPS см. HOSTING.txt и папку deploy\
cd /d "%~dp0"

if not exist ".env" (
  echo [ERROR] Нет .env — copy .env.example .env и заполните BOT_TOKEN / ADMIN_ID / OWNER_RECOVERY_PASSWORD
  pause
  exit /b 1
)

if not defined CPU_WORKERS set CPU_WORKERS=4
if not defined FINANCE_EASYOCR set FINANCE_EASYOCR=auto
set OCR_DEBUG_IMAGE=0

python deploy\preflight.py
if errorlevel 1 (
  echo [ERROR] Preflight не пройден
  pause
  exit /b 1
)

pip install -r requirements.txt -q
python bot.py
pause
