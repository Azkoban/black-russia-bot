import asyncio
import sqlite3
import os
import io
import time
import random
import re
import json
import base64
import sys
import ssl
import traceback
import shutil
import uuid
from datetime import datetime, timedelta

from dotenv import load_dotenv

# .env в корне проекта (секреты не хранятся в коде)
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, ".env"))

from aiogram import Bot, Dispatcher, F, BaseMiddleware
from aiogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    ReplyKeyboardMarkup,
    KeyboardButton,
    InputMediaPhoto,
    BufferedInputFile,
    FSInputFile,
)
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.filters import Command, StateFilter
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.default import DefaultBotProperties
from aiohttp import ClientTimeout
from PIL import Image, ImageDraw, ImageFont, ImageFilter
import logging
import urllib.request
import pandas as pd
import db as dbl  # async-слой БД (aiosqlite pool); sync get_db_connection ниже остаётся для оффлайн-скриптов
from db import db_pool


def _env_str(name: str, default: str = "") -> str:
    return (os.getenv(name, default) or default).strip()


def _env_int(name: str, default: int = 0) -> int:
    raw = os.getenv(name)
    if raw is None or str(raw).strip() == "":
        return int(default)
    return int(str(raw).strip())


# 🔑 Секреты и seed-владелец — только из окружения / .env (см. .env.example)
BOT_TOKEN = _env_str("BOT_TOKEN")
# Seed владельца (актуальный ID — get_owner_id() из bot_meta)
ADMIN_ID = _env_int("ADMIN_ID", 0)
# Восстановление владельца: /adminpass <пароль> с любого аккаунта
OWNER_RECOVERY_PASSWORD = _env_str("OWNER_RECOVERY_PASSWORD")

TELEGRAM_TAG = _env_str("TELEGRAM_TAG", "@br_iznanka_map")
# Кнопка «Тех. Поддержка» в профиле
SUPPORT_USERNAME = _env_str("SUPPORT_USERNAME", "IZNANKA_supports")
SUPPORT_URL = f"https://t.me/{SUPPORT_USERNAME}"
# Защитная сетка на картах и финках: самолётик Telegram + этот тег
WATERMARK_TEXT = _env_str("WATERMARK_TEXT", "@iznankaBR")
# ~0.15 белый и лёгкий тёмный контур — читается и на светлой карте, и на тёмной
_WM_FILL = (255, 255, 255, 38)
_WM_STROKE = (0, 0, 0, 56)
DB_PATH = os.environ.get("DB_PATH") or os.path.join(BASE_DIR, "database.db")

_MONTHS_RU = {
    1: "января", 2: "февраля", 3: "марта", 4: "апреля",
    5: "мая", 6: "июня", 7: "июля", 8: "августа",
    9: "сентября", 10: "октября", 11: "ноября", 12: "декабря",
}


def format_slet_datetime(dt: datetime) -> str:
    """Красивая дата слёта: «10 октября 2026 в 13:58»."""
    return f"{dt.day} {_MONTHS_RU[dt.month]} {dt.year} в {dt.strftime('%H:%M')}"

# ============================================================
# НАСТРОЙКА СЕТИ (таймауты, прокси, защита от WinError 121)
# ============================================================
# Чтобы подключиться через прокси (если Telegram API блокируется у провайдера/РКН),
# просто установи переменную окружения перед запуском:
#   set TELEGRAM_PROXY=http://user:pass@127.0.0.1:8080
# или SOCKS5 (требует aiohttp[socks]):
#   set TELEGRAM_PROXY=socks5://127.0.0.1:1080
TELEGRAM_PROXY = os.environ.get("TELEGRAM_PROXY") or None

# ВАЖНО: TCPConnector и AiohttpSession создаются ТОЛЬКО ВНУТРИ main() (async context),
# т.к. aiohttp 3.10+ требует running event loop при их создании.
# Здесь оставляем только дефолт константы времени:
TELEGRAM_TOTAL_TIMEOUT_S = 120
TELEGRAM_CONNECT_TIMEOUT_S = 30
POLL_REQUEST_TIMEOUT_S = 60
POLL_TIMEOUT_S = 25
# Лимиты aiohttp-коннектора (нагрузка): переопределяются через ENV
TG_CONN_LIMIT = int(os.environ.get("TG_CONN_LIMIT", "100"))
TG_CONN_LIMIT_PER_HOST = int(os.environ.get("TG_CONN_LIMIT_PER_HOST", "50"))

# ============================================================
# ТЯЖЁЛЫЕ ОПЕРАЦИИ (карты / OCR / watermark / Excel) — в потоках + CPU-семафор
# ============================================================
# На сервере: CPU_WORKERS=2..6 по числу ядер; FINANCE_EASYOCR=auto|lastresort|0|full
CPU_WORKERS = max(2, min(8, int(os.environ.get("CPU_WORKERS", str(min(4, (os.cpu_count() or 2)))))))
_cpu_sem = asyncio.Semaphore(CPU_WORKERS)
# EasyOCR тяжёлый (torch): по умолчанию только если пиксельный OCR слабый
FINANCE_EASYOCR = os.environ.get("FINANCE_EASYOCR", "auto").strip().lower()


async def run_cpu(func, *args, **kwargs):
    """Запускает sync-функцию в thread pool; одновременно не более CPU_WORKERS штук."""
    async with _cpu_sem:
        return await asyncio.to_thread(func, *args, **kwargs)


async def run_cpu_many(jobs: list) -> list:
    """Параллельно несколько CPU-задач (каждая сама берёт слот семафора)."""
    return await asyncio.gather(*(run_cpu(fn, *a) for fn, a in jobs))


logging.basicConfig(level=logging.INFO, format="%(asctime)s - [%(levelname)s] - %(name)s - %(message)s")
logger = logging.getLogger(__name__)

MAPS_DIR = "maps"  # legacy; живые карты больше не читаются отсюда
FINANCES_DIR = "finances"
TEMP_FINANCES_DIR = os.path.join(FINANCES_DIR, "temp")
SERVERS_DIR = "servera"


def _resolve_dir_ci(base: str, preferred_name: str) -> str:
    """Папка с учётом регистра (Windows OK, Linux — ищем maps_BR / maps_br)."""
    preferred = os.path.join(base, preferred_name)
    if os.path.isdir(preferred):
        return preferred
    want = preferred_name.lower()
    try:
        for name in os.listdir(base):
            if name.lower() == want and os.path.isdir(os.path.join(base, name)):
                return os.path.join(base, name)
    except OSError:
        pass
    return preferred


MAPS_BR_DIR = _resolve_dir_ci(BASE_DIR, "maps_BR")
OSNOVA_MAP_PATH = os.path.join(MAPS_BR_DIR, "osnova.png")
# Карта АЗС с уже проставленными метками (maps_BR или корень проекта)
_azc_in_maps = os.path.join(MAPS_BR_DIR, "AZC.png")
_azc_alt = os.path.join(MAPS_BR_DIR, "azc.png")
AZC_MAP_PATH = (
    _azc_in_maps
    if os.path.isfile(_azc_in_maps)
    else (_azc_alt if os.path.isfile(_azc_alt) else os.path.join(BASE_DIR, "AZC.png"))
)
# Пользовательская метка на карте (корень проекта); остриё = низ по центру
METKA_PATH = os.path.join(BASE_DIR, "Metka.png")
# Высота метки на кропе карты (исходник может быть крупным, напр. 920×920)
METKA_DRAW_HEIGHT = 120
# Единый размер карт maps_BR / osnova (pos_x/pos_y в этой системе координат)
MAP_CANONICAL_SIZE = 2560
# Категории с крупным «городским» зумом кропа
MAP_ZOOM_CLOSE_CATS = {"🚗 Автосалоны", "🚖 Таксопарки", "🥂 Развлечения", "⛽ АЗС"}

SERVERS_LIST = [
    "RED", "GREEN", "BLUE", "YELLOW", "ORANGE", "PURPLE", "LIME", "PINK", "CHERRY",
    "BLACK", "INDIGO", "WHITE", "MAGENTA", "CRIMSON", "GOLD", "AZURE", "PLATINUM",
    "AQUA", "GRAY", "ICE", "CHILLI", "CHOCO", "MOSCOW", "SPB", "UFA", "SOCHI",
    "KAZAN", "SAMARA", "ROSTOV", "ANAPA", "EKB", "KRASNODAR", "ARZAMAS", "NOVOSIB",
    "GROZNY", "SARATOV", "OMSK", "IRKUTSK", "VOLGOGRAD", "VORONEZH", "BELGOROD",
    "MAKHACHKALA", "VLADIKAVKAZ", "VLADIVOSTOK", "KALININGRAD", "CHELYABINSK",
    "KRASNOYARSK", "CHEBOKSARY", "KHABAROVSK", "PERM", "TULA", "RYAZAN", "MURMANSK",
    "PENZA", "KURSK", "ARKHANGELSK", "ORENBURG", "KIROV", "KEMEROVO", "TYUMEN",
    "TOLYATTI", "IVANOVO", "STAVROPOL", "SMOLENSK", "PSKOV", "BRYANSK", "OREL",
    "YAROSLAVL", "KOSTROMA", "PETROZAVODSK", "YAKUTSK", "VLADIMIR", "TAMBOV",
    "NIZHNY_NOVGOROD", "ULYANOVSK", "SARANSK", "ABAKAN", "KALUGA", "CHITA",
    "YUZHNO_SAKHALINSK", "TAGANROG", "VOLOGDA", "TVER", "TOMSK", "IZHEVSK",
    "SURGUT", "PODOLSK", "MAGADAN", "CHEREPOVETS", "NORILSK", "ASTANA", "RIO",
]
SERVERS_SET = set(SERVERS_LIST)

SUBDIRS_MAP = {
    "📦 ПВЗ": "pvz",
    "🏪 24/7": "24na7",
    "🍔 Ларек с едой": "larki",
    "👕 Одежда": "odezda",
    "🛠️ Мастерская (крафт)": "masterskaya",
    "🍕 Закусочные": "zakusochnie",
    "🎣 Рыболовный магазин": "ribolovnie",
    "⚔️ Амуниция": "amuniciya",
    "💍 Аксессуары": "aksi",
    "🚗 Автосалоны": "auto",
    "🔧 СТО": "sto",
    "🚖 Таксопарки": "taksoparki",
    "🥂 Развлечения": "razvlecheniya",
    "⛽ АЗС": "azc",
}

# АЗС в игре: номера 0–9. В БД нельзя дублировать PK с автосалоном/24/7 (0–9 уже заняты),
# поэтому храним как 200–209, а пользователю показываем/принимаем 0–9.
AZS_CATEGORY = "⛽ АЗС"
AZS_ID_BASE = 200  # display N → db id = 200 + N
AZS_DISPLAY_IDS = list(range(10))  # 0..9

# Жёсткая карта ID → категория (Нижегородская область). Ни одной лишней цифры.
BUSINESS_SEED_IDS = {
    "📦 ПВЗ": [88, 89, 90, 91, 92, 93, 94, 95, 96, 102],
    "🏪 24/7": [
        3, 4, 6, 7, 8, 10, 13, 15, 16, 18, 20, 21, 22, 23, 24, 25, 26, 36, 39, 40,
        57, 58, 63, 64, 66, 71, 82, 97, 98, 99, 100, 101, 105, 106, 107, 108, 111, 123,
    ],
    "🍔 Ларек с едой": [
        42, 43, 44, 45, 46, 47, 48, 49, 50, 51, 52, 53, 54, 55, 70, 74, 110, 117, 121, 122,
    ],
    "👕 Одежда": [1, 5, 9, 56, 67, 72, 115, 120],
    "🛠️ Мастерская (крафт)": [83, 84, 85, 86, 87, 103, 116],
    "🍕 Закусочные": [2, 11, 17, 37, 68, 109, 114],
    "🎣 Рыболовный магазин": [78, 79, 80, 81],
    "⚔️ Амуниция": [14, 19, 65, 73, 76, 104, 118],
    "💍 Аксессуары": [31, 32, 69, 77, 112, 119],
    "🚗 Автосалоны": [0, 27, 28, 38, 41, 75],
    "🔧 СТО": [29, 33, 34, 35],
    "🚖 Таксопарки": [59, 60, 61],
    "🥂 Развлечения": [30, 62],
    # АЗС: игровые №0–9 → уникальные id 200–209 (без конфликта с другими категориями)
    AZS_CATEGORY: [AZS_ID_BASE + i for i in AZS_DISPLAY_IDS],
}

# Подсказки списка номеров (только для автосалонов / развлечений)
AUTO_NUM_HINTS = {
    28: "Высокий класс",
    27: "Средний класс",
    0: "Низкий класс",
    38: "Грузовой автосалон",
    41: "Мотосалон",
    75: "Водный транспорт",
}
AUTO_NUM_ORDER = [28, 27, 0, 38, 41, 75]

# Тип бизнеса (sub_type) для автосалонов — класс / подтип
AUTO_SUB_TYPES = {
    28: "Автосалон (Высокий класс)",
    27: "Автосалон (Средний класс)",
    0: "Автосалон (Низкий класс)",
    38: "Грузовой автосалон",
    41: "Мотосалон",
    75: "Водный транспорт",
}

# Распределение по городам и локациям (источник правды для location)
# При дублях побеждает более поздняя запись (придорожные точнее городов).
BUSINESS_LOCATIONS: dict[int, str] = {}
for _loc, _ids in (
    ("Арзамас", [0, 8, 9, 10, 11, 13, 14, 15, 17, 23, 28, 32, 35, 42, 43, 44, 45, 46, 55, 56, 57, 58, 61, 62, 79, 83, 88, 90]),
    ("Батырево", [4, 5, 6, 7, 15, 33, 48, 49, 60, 76, 77, 80, 84, 93]),
    ("Нижегородск (Север)", [97, 100, 101, 102, 103, 104, 105, 107, 108, 109, 110, 111, 119, 120, 121]),
    ("Нижегородск (Юг)", [98, 99, 106, 112, 114, 115, 116, 117, 118]),
    ("Лыткарино", [24, 47, 65, 66, 67, 68, 69, 70, 81, 86, 89, 91]),
    ("Южный", [1, 2, 3, 18, 19, 20, 21, 31, 34, 39, 50, 51, 52, 53, 54, 59, 75, 78, 87, 94, 95]),
    ("Рублевка", [71, 72, 73, 74, 96]),
    ("Бусаево", [63, 85, 92]),
    ("Edovo Drive", [122, 123]),
    # придорожные / поселки (перекрывают город при пересечении)
    ("Трасса у Батырево", [26, 27, 29, 40]),
    ("Егоровка", [36, 37, 41]),
    ("Корякино", [25, 82]),
    ("Береговой", [64]),
    ("СТО", [30]),
    ("У СТО", [22]),
    ("Под Ниж.", [38]),
    ("У работы охотника", [16]),
):
    for _bid in _ids:
        BUSINESS_LOCATIONS[int(_bid)] = _loc

# Стартовые location/base/pos для точек, которых не было в БД (ларьки 53+54 — одна GPS, Южный)
BUSINESS_BOOTSTRAP = {
    53: ("Южный", 170000, 1986, 2109),
    54: ("Южный", 155000, 1985, 2109),
}

# Локации АЗС по игровому номеру 0–9 (не пишем в BUSINESS_LOCATIONS — там уже заняты 0–9)
AZS_LOCATIONS: dict[int, str] = {
    0: "Южный",
    1: "У СТО",
    2: "У работы охотника",  # трасса у Батырево
    3: "Корякино",  # Корякино у б/у
    4: "Трасса у Батырево",
    5: "Егоровка",
    6: "Береговой",
    7: "Трасса у Батырево",
    8: "Под г. Арзамас",  # водная заправка
    9: "Нижегородск (Север)",
}
AZS_SUB_TYPES: dict[int, str] = {
    0: "АЗС",
    1: "АЗС",
    2: "АЗС",
    3: "АЗС",
    4: "АЗС",
    5: "АЗС",
    6: "АЗС",
    7: "АЗС",
    8: "АЗС водо",
    9: "АЗС",
}
# Готовые карты АЗС (osnova+Metka), без OCR при запросе
AZS_READY_DIR = os.path.join(MAPS_BR_DIR, "azs_ready")
AZS_COORDS_JSON = os.path.join(AZS_READY_DIR, "coords.json")


def azs_db_id(display_num: int) -> int:
    """Игровой № АЗС (0–9) → уникальный id в БД."""
    return int(AZS_ID_BASE + int(display_num))


def azs_display_id(db_id: int) -> int | None:
    """db id → игровой № АЗС, либо None если это не АЗС."""
    n = int(db_id) - AZS_ID_BASE
    if 0 <= n <= 9:
        return n
    return None


def resolve_entered_biz_id(category: str | None, entered: int) -> int:
    """Номер из чата → id в БД (для АЗС: 0–9 → 200–209)."""
    if category == AZS_CATEGORY:
        if 0 <= int(entered) <= 9:
            return azs_db_id(entered)
        # на случай, если ввели уже внутренний id
        if azs_display_id(entered) is not None:
            return int(entered)
    return int(entered)


def format_biz_number(category: str | None, db_id: int) -> int:
    """Номер для подписей пользователю (АЗС — 0–9)."""
    if category == AZS_CATEGORY:
        disp = azs_display_id(db_id)
        if disp is not None:
            return disp
    return int(db_id)


def display_ids_for_category(category: str, db_ids: list[int]) -> list[int]:
    """Список номеров для показа в категории."""
    if category == AZS_CATEGORY:
        out = []
        for i in db_ids:
            d = azs_display_id(i)
            if d is not None:
                out.append(d)
        return sorted(out)
    return list(db_ids)


def strip_category_emoji(cat_name: str) -> str:
    """Убирает эмодзи-префикс категории для подписей/clean_cat."""
    return (
        cat_name.replace("📦 ", "")
        .replace("🏪 ", "")
        .replace("🍔 ", "")
        .replace("👕 ", "")
        .replace("🛠️ ", "")
        .replace("⛽ ", "")
        .replace("🍕 ", "")
        .replace("☕ ", "")
        .replace("🎣 ", "")
        .replace("⚔️ ", "")
        .replace("💍 ", "")
        .replace("🚗 ", "")
        .replace("🔧 ", "")
        .replace("🚖 ", "")
        .replace("🥂 ", "")
        .upper()
    )


def _migrate_subdir_files(root: str, old_name: str, new_name: str) -> None:
    """Переносит файлы из старой подпапки в новую перед удалением мусора."""
    if old_name == new_name:
        return
    src = os.path.join(root, old_name)
    dst = os.path.join(root, new_name)
    if not os.path.isdir(src):
        return
    os.makedirs(dst, exist_ok=True)
    try:
        for name in os.listdir(src):
            s_path = os.path.join(src, name)
            d_path = os.path.join(dst, name)
            if os.path.isfile(s_path) and not os.path.exists(d_path):
                shutil.move(s_path, d_path)
    except Exception as e:
        logger.warning(f"migrate {src} → {dst}: {e}")


def init_category_folders() -> None:
    """Создаёт 13 подпапок finances/ по SUBDIRS_MAP; maps/ для выдачи карт больше не используется."""
    os.makedirs(FINANCES_DIR, exist_ok=True)
    os.makedirs(TEMP_FINANCES_DIR, exist_ok=True)
    os.makedirs(SERVERS_DIR, exist_ok=True)
    os.makedirs(MAPS_BR_DIR, exist_ok=True)

    allowed = set(SUBDIRS_MAP.values())
    _migrate_subdir_files(FINANCES_DIR, "aksessuari", "aksi")
    for old in ("tuning", "tuning_atele", "cto"):
        _migrate_subdir_files(FINANCES_DIR, old, "sto")
    _migrate_subdir_files(FINANCES_DIR, "amuniz", "amuniciya")

    for subdir in allowed:
        os.makedirs(os.path.join(FINANCES_DIR, subdir), exist_ok=True)

    keep_extra = {"temp"}
    try:
        entries = os.listdir(FINANCES_DIR)
    except Exception:
        entries = []
    for name in entries:
        path = os.path.join(FINANCES_DIR, name)
        if not os.path.isdir(path):
            continue
        if name in allowed or name in keep_extra:
            continue
        try:
            shutil.rmtree(path)
            logger.info(f"🧹 Удалена старая папка: {path}")
        except Exception as e:
            logger.warning(f"Не удалось удалить {path}: {e}")


init_category_folders()
for _srv in SERVERS_LIST:
    os.makedirs(os.path.join(SERVERS_DIR, _srv), exist_ok=True)


def normalize_server_name(raw: str) -> str | None:
    """Blue / tomsk / Nizhny Novgorod → BLUE / TOMSK / NIZHNY_NOVGOROD или None."""
    s = (raw or "").strip()
    # убираем кавычки / лишнюю пунктуацию по краям
    s = s.strip("\"'`«»“”.,;:!?()[]{}")
    s = s.upper().replace(" ", "_").replace("-", "_")
    while "__" in s:
        s = s.replace("__", "_")
    s = s.strip("_")
    return s if s in SERVERS_SET else None


SERVER_INPUT_HINT = (
    "❌ <b>Сервер не найден в списке!</b>\n\n"
    "• Пишите название <u>только латиницей</u> (как в игре), <b>без кириллицы</b>.\n"
    "• Регистр <b>не важен</b>: <code>blue</code>, <code>Blue</code> и <code>BLUE</code> — одно и то же.\n"
    "• Пробелы допустимы: <code>Nizhny Novgorod</code> → NIZHNY_NOVGOROD.\n"
    "• Без эмодзи и лишних символов.\n\n"
    "Примеры: <code>Blue</code>, <code>Astana</code>, <code>Tomsk</code>, "
    "<code>SPB</code>, <code>Moscow</code>, <code>Rio</code>.\n\n"
    "Введите название сервера ещё раз:"
)

SERVER_ASK_TEXT = (
    "🌍 <b>УКАЖИТЕ ИГРОВОЙ СЕРВЕР</b>\n\n"
    "Введите название вашего сервера на английском языке "
    "(Пример: <code>Blue</code>, <code>Tomsk</code> или <code>Astana</code>):"
)


class BotStates(StatesGroup):
    browsing_category = State()
    entering_number = State()
    waiting_compare_id = State()
    waiting_admin_cmd = State()
    waiting_suggest_biz_id = State()
    waiting_suggest_server = State()
    waiting_suggest_photo = State()
    waiting_add_biz_id = State()
    waiting_add_paid_days = State()
    waiting_add_mod = State()
    waiting_add_sponsor_id = State()
    waiting_add_sponsor_url = State()
    waiting_add_sponsor_title = State()
    waiting_reject_reason = State()
    waiting_broadcast_content = State()
    waiting_temp_admin_user = State()
    waiting_temp_admin_minutes = State()
    waiting_perm_admin_user = State()
    waiting_mute_user = State()
    waiting_mute_minutes = State()
    waiting_mute_reason = State()
    waiting_unmute_user = State()


# user_id -> set(channel_id), каналы, которых не хватало при показе гейта подписки
_sub_gate_missing: dict[int, set[str]] = {}
# user_id -> задача уведомления об истечении /mute
_mute_expiry_tasks: dict[int, asyncio.Task] = {}


def get_db_connection():
    return sqlite3.connect(DB_PATH)


def init_user_tables():
    """Пользователи, их бизнесы и предложки финок."""
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            registration_date TEXT
        )
        """
    )
    # Миграция столбцов users
    cols = {r[1] for r in cur.execute("PRAGMA table_info(users)").fetchall()}
    if "registration_date" not in cols:
        cur.execute("ALTER TABLE users ADD COLUMN registration_date TEXT")
    if "username" not in cols:
        cur.execute("ALTER TABLE users ADD COLUMN username TEXT")
    if "last_activity" not in cols:
        cur.execute("ALTER TABLE users ADD COLUMN last_activity INTEGER")

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS user_businesses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            biz_id INTEGER,
            days_left INTEGER DEFAULT 0,
            paid_days INTEGER DEFAULT 0,
            added_timestamp TEXT,
            UNIQUE(user_id, biz_id)
        )
        """
    )
    ub_cols = {r[1] for r in cur.execute("PRAGMA table_info(user_businesses)").fetchall()}
    if "paid_days" not in ub_cols:
        cur.execute("ALTER TABLE user_businesses ADD COLUMN paid_days INTEGER DEFAULT 0")
    if "added_timestamp" not in ub_cols:
        cur.execute("ALTER TABLE user_businesses ADD COLUMN added_timestamp TEXT")
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS suggested_finances (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            username TEXT,
            biz_id INTEGER,
            cat_name TEXT,
            file_path TEXT,
            status TEXT DEFAULT 'pending',
            server_name TEXT
        )
        """
    )
    sf_cols = {r[1] for r in cur.execute("PRAGMA table_info(suggested_finances)").fetchall()}
    if "server_name" not in sf_cols:
        cur.execute("ALTER TABLE suggested_finances ADD COLUMN server_name TEXT")
    cur.execute("CREATE TABLE IF NOT EXISTS moderators (mod_id INTEGER PRIMARY KEY)")
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS finance_ocr_cache (
            path TEXT PRIMARY KEY,
            mtime_ns INTEGER NOT NULL,
            size INTEGER NOT NULL,
            best INTEGER NOT NULL,
            worst INTEGER NOT NULL,
            avg INTEGER NOT NULL,
            updated_at REAL NOT NULL
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS sponsors (
            channel_id TEXT PRIMARY KEY,
            channel_url TEXT,
            title TEXT,
            clicks_count INTEGER DEFAULT 0
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS user_subscriptions (
            user_id INTEGER,
            channel_id TEXT,
            status INTEGER DEFAULT 0,
            subscribed_at INTEGER,
            PRIMARY KEY (user_id, channel_id)
        )
        """
    )
    # Счётчик перерасчётов (user × biz) и очередь жалоб на OCR для админки
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS finance_recalc_counts (
            user_id INTEGER NOT NULL,
            biz_id INTEGER NOT NULL,
            recalc_count INTEGER NOT NULL DEFAULT 0,
            last_best INTEGER,
            last_worst INTEGER,
            last_avg INTEGER,
            updated_at REAL,
            PRIMARY KEY (user_id, biz_id)
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS finance_ocr_reports (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            username TEXT,
            biz_id INTEGER NOT NULL,
            cat_name TEXT,
            location TEXT,
            sub_type TEXT,
            best INTEGER,
            worst INTEGER,
            avg INTEGER,
            recalc_count INTEGER NOT NULL DEFAULT 3,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at REAL NOT NULL,
            resolved_at REAL
        )
        """
    )
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_ocr_reports_status "
        "ON finance_ocr_reports(status, id)"
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS bot_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS temp_admins (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            expires_at REAL NOT NULL,
            granted_by INTEGER,
            created_at REAL NOT NULL
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS permanent_admins (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            granted_by INTEGER,
            created_at REAL NOT NULL
        )
        """
    )
    # seed владельца в bot_meta, если ещё не задан
    cur.execute(
        "INSERT OR IGNORE INTO bot_meta(key, value) VALUES('owner_id', ?)",
        (str(ADMIN_ID),),
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS user_mutes (
            user_id INTEGER PRIMARY KEY,
            expires_at REAL NOT NULL,
            reason TEXT,
            muted_by INTEGER,
            created_at REAL NOT NULL
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS broadcasts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            admin_id INTEGER NOT NULL,
            created_at REAL NOT NULL,
            preview TEXT
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS broadcast_deliveries (
            broadcast_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            PRIMARY KEY (broadcast_id, user_id)
        )
        """
    )
    conn.commit()
    conn.close()
    init_businesses_table()


def init_businesses_table() -> None:
    """Полностью синхронизирует businesses со строгими списками BUSINESS_SEED_IDS."""
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS businesses (
            id INTEGER PRIMARY KEY,
            category TEXT,
            sub_type TEXT,
            location TEXT,
            base_income INTEGER,
            pos_x INTEGER,
            pos_y INTEGER
        )
        """
    )
    cols = {r[1] for r in cur.execute("PRAGMA table_info(businesses)").fetchall()}
    if "pos_x" not in cols:
        cur.execute("ALTER TABLE businesses ADD COLUMN pos_x INTEGER")
    if "pos_y" not in cols:
        cur.execute("ALTER TABLE businesses ADD COLUMN pos_y INTEGER")
    conn.commit()

    expected_pairs = {
        (biz_id, category)
        for category, ids in BUSINESS_SEED_IDS.items()
        for biz_id in ids
    }
    db_pairs = {
        (row[0], row[1])
        for row in cur.execute("SELECT id, category FROM businesses").fetchall()
    }
    expected_cats = set(SUBDIRS_MAP.keys())
    db_cats = {p[1] for p in db_pairs}

    # Любое расхождение ID/категорий → полная пересборка (ни одной лишней цифры)
    if db_pairs != expected_pairs or db_cats != expected_cats:
        old_meta = {
            row[0]: (row[1], row[2], row[3], row[4])
            for row in cur.execute(
                "SELECT id, location, base_income, pos_x, pos_y FROM businesses"
            ).fetchall()
        }
        cur.execute("DELETE FROM businesses")
        for category, ids in BUSINESS_SEED_IDS.items():
            default_sub = strip_category_emoji(category).title()
            for biz_id in ids:
                prev = old_meta.get(biz_id)
                boot = BUSINESS_BOOTSTRAP.get(biz_id)
                location = BUSINESS_LOCATIONS.get(biz_id, "Нижегородская область")
                base_income = 0
                pos_x = pos_y = None
                sub_type = AUTO_SUB_TYPES.get(biz_id, default_sub)
                # АЗС: свои локации/подтипы по игровому № (db 200–209)
                if category == AZS_CATEGORY:
                    disp = azs_display_id(biz_id)
                    if disp is not None:
                        location = AZS_LOCATIONS.get(disp, location)
                        sub_type = AZS_SUB_TYPES.get(disp, "Азс")
                if boot:
                    location, base_income, pos_x, pos_y = boot
                if prev:
                    # location из канонической карты важнее старого prev
                    if prev[1] is not None:
                        base_income = prev[1]
                    if prev[2] is not None and prev[3] is not None:
                        pos_x, pos_y = prev[2], prev[3]
                if category != AZS_CATEGORY and biz_id in BUSINESS_LOCATIONS:
                    location = BUSINESS_LOCATIONS[biz_id]
                if category == AZS_CATEGORY:
                    disp = azs_display_id(biz_id)
                    if disp is not None and disp in AZS_LOCATIONS:
                        location = AZS_LOCATIONS[disp]
                cur.execute(
                    """
                    INSERT INTO businesses (id, category, sub_type, location, base_income, pos_x, pos_y)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (biz_id, category, sub_type, location, base_income, pos_x, pos_y),
                )
        conn.commit()
        logger.info(
            "📦 businesses: загружено %s точек (%s категорий)",
            len(expected_pairs),
            len(BUSINESS_SEED_IDS),
        )

    # Всегда синхронизируем location + тип автосалонов с каноническими словарями
    _sync_business_locations_and_types(cur)
    conn.commit()
    conn.close()


def _sync_business_locations_and_types(cur) -> None:
    """Проставляет location по BUSINESS_LOCATIONS и sub_type автосалонов."""
    for biz_id, location in BUSINESS_LOCATIONS.items():
        # не затираем строки АЗС (200–209) общими локациями 0–9
        cur.execute(
            "UPDATE businesses SET location=? WHERE id=? AND category!=?",
            (location, int(biz_id), AZS_CATEGORY),
        )
    for disp, location in AZS_LOCATIONS.items():
        cur.execute(
            "UPDATE businesses SET location=?, sub_type=? WHERE id=? AND category=?",
            (
                location,
                AZS_SUB_TYPES.get(disp, "Азс"),
                azs_db_id(disp),
                AZS_CATEGORY,
            ),
        )
    for biz_id, sub_type in AUTO_SUB_TYPES.items():
        cur.execute(
            "UPDATE businesses SET sub_type=? WHERE id=?",
            (sub_type, int(biz_id)),
        )


def ensure_user(user_id: int, username: str | None = None) -> None:
    """Регистрирует пользователя при первом старте и обновляет last_activity."""
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute(
        "SELECT user_id, registration_date FROM users WHERE user_id=?",
        (user_id,),
    )
    row = cur.fetchone()
    uname = (username or "").lstrip("@") or None
    today = datetime.now().strftime("%Y-%m-%d")
    now_ts = int(time.time())
    if row is None:
        cur.execute(
            """
            INSERT INTO users (user_id, username, registration_date, last_activity)
            VALUES (?, ?, ?, ?)
            """,
            (user_id, uname, today, now_ts),
        )
    else:
        if not row[1]:
            cur.execute(
                """
                UPDATE users
                SET registration_date=?, username=COALESCE(?, username), last_activity=?
                WHERE user_id=?
                """,
                (today, uname, now_ts, user_id),
            )
        elif uname:
            cur.execute(
                "UPDATE users SET username=?, last_activity=? WHERE user_id=?",
                (uname, now_ts, user_id),
            )
        else:
            cur.execute(
                "UPDATE users SET last_activity=? WHERE user_id=?",
                (now_ts, user_id),
            )
    conn.commit()
    conn.close()


def classify_user_activity_status(last_activity: int | None, reg_date: str | None = None) -> str:
    """
    Статус по давности визита:
    • 🟢 Активный — до 3 суток
    • 🟡 Средний — от 3 до 14 суток
    • 🔴 Давно офф — больше 14 суток / нет данных
    """
    ts = None
    if last_activity:
        try:
            ts = int(last_activity)
        except (TypeError, ValueError):
            ts = None
    if ts is None and reg_date:
        for fmt in ("%Y-%m-%d", "%Y-%m-%d %H:%M:%S", "%d.%m.%Y"):
            try:
                ts = int(datetime.strptime(str(reg_date)[:19], fmt).timestamp())
                break
            except ValueError:
                continue
    if ts is None:
        return "🔴 Давно офф"
    age_days = (time.time() - ts) / 86400.0
    if age_days <= 3:
        return "🟢 Активный"
    if age_days <= 14:
        return "🟡 Средний"
    return "🔴 Давно офф"


init_user_tables()  

_FINANCE_EASYOCR_READER = None
# Кэш OCR финок: path → (mtime_ns, size, best, worst, avg)
_OCR_MEM_CACHE: dict[str, tuple[int, int, int, int, int]] = {}
# Подтверждённые best/worst/avg (finance_confirmed_gt.json), relpath → dict
_FINANCE_CONFIRMED_GT: dict[str, dict] | None = None
_OSNOVA_RGBA: Image.Image | None = None
_OSNOVA_MTIME_NS: int | None = None
_METKA_RGBA: Image.Image | None = None
_METKA_MTIME_NS: int | None = None
_METKA_SCALED: Image.Image | None = None
_METKA_SCALED_H: int | None = None
# Остриё на масштабированной метке (px от левого-верхнего угла картинки)
_METKA_TIP_XY: tuple[float, float] | None = None
_WM_OVERLAY_CACHE: dict[tuple[int, int], Image.Image] = {}
_WM_OVERLAY_CACHE_MAX = 24


def _load_finance_confirmed_gt() -> dict[str, dict]:
    """Загружает зафиксированные лучший/худший/средний из finance_confirmed_gt.json."""
    global _FINANCE_CONFIRMED_GT
    if _FINANCE_CONFIRMED_GT is not None:
        return _FINANCE_CONFIRMED_GT
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "finance_confirmed_gt.json")
    data: dict[str, dict] = {}
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
        for k, v in (raw or {}).items():
            nk = str(k).replace("\\", "/").lstrip("./")
            if isinstance(v, dict) and "best" in v and "worst" in v:
                data[nk] = {
                    "best": int(v["best"]),
                    "worst": int(v["worst"]),
                    "avg": int(v.get("avg") or (int(v["best"]) + int(v["worst"])) // 2),
                }
        logger.info(f"[OCR] загружено confirmed GT: {len(data)} финок")
    except FileNotFoundError:
        logger.warning(f"[OCR] нет файла confirmed GT: {path}")
    except Exception as e:
        logger.warning(f"[OCR] не удалось загрузить confirmed GT: {e}")
    _FINANCE_CONFIRMED_GT = data
    return data


def _finance_gt_lookup(image_path: str) -> tuple[int, int, int] | None:
    """(best, worst, avg) из зафиксированного GT, если есть запись для файла."""
    gt = _load_finance_confirmed_gt()
    if not gt:
        return None
    abs_p = os.path.normcase(os.path.abspath(image_path))
    fin_root = os.path.normcase(os.path.abspath(FINANCES_DIR))
    rel = None
    try:
        if abs_p.startswith(fin_root):
            rel = os.path.relpath(image_path, FINANCES_DIR).replace("\\", "/")
    except ValueError:
        rel = None
    if not rel:
        rel = os.path.basename(image_path)
    # точный rel, затем только имя файла среди ключей
    hit = gt.get(rel)
    if hit is None:
        base = os.path.basename(image_path)
        for k, v in gt.items():
            if k.endswith("/" + base) or k == base:
                hit = v
                break
    if not hit:
        return None
    return int(hit["best"]), int(hit["worst"]), int(hit["avg"])


def _finance_bw_text_filter(pil_img):
    """
    Фильтр для deep-перерасчёта: белый фон + чёрный текст.
    Игровой UI — белые цифры на тёмной модалке → инверсия + контраст.
    Мягкий вариант (не жёсткий Otsu): EasyOCR лучше читает серые штрихи.
    """
    import cv2 as _cv2
    import numpy as _np
    from PIL import Image as _Image

    rgb = _np.array(pil_img.convert("RGB"))
    gray = _cv2.cvtColor(rgb, _cv2.COLOR_RGB2GRAY)
    # инверсия: бывший белый текст становится тёмным на светлом поле
    inv = 255 - gray
    clahe = _cv2.createCLAHE(clipLimit=2.5, tileGridSize=(8, 8))
    enh = clahe.apply(inv)
    # лёгкий порог: почти B/W, но с antialias-краями для OCR
    _t, mask = _cv2.threshold(enh, 0, 255, _cv2.THRESH_BINARY + _cv2.THRESH_OTSU)
    # текст ≈ тёмные пиксели на enh; BINARY даёт белый текст — инвертируем в чёрный
    bw = 255 - mask
    # убрать мелкий шум, чуть утолщить штрихи цифр
    kernel = _np.ones((2, 2), _np.uint8)
    bw = _cv2.morphologyEx(bw, _cv2.MORPH_OPEN, kernel)
    bw = _cv2.erode(bw, kernel, iterations=1)  # erode белого = толще чёрный текст
    return _Image.fromarray(bw).convert("RGB")


def _finance_file_stamp(path: str) -> tuple[int, int] | None:
    try:
        st = os.stat(path)
        return int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9))), int(st.st_size)
    except OSError:
        return None


def _ocr_cache_get(path: str) -> tuple[int, int, int] | None:
    """(best, worst, avg) из RAM/SQLite, если файл не менялся."""
    stamp = _finance_file_stamp(path)
    if not stamp:
        return None
    mtime_ns, size = stamp
    key = os.path.normcase(os.path.abspath(path))
    mem = _OCR_MEM_CACHE.get(key)
    if mem and mem[0] == mtime_ns and mem[1] == size:
        return mem[2], mem[3], mem[4]
    try:
        conn = get_db_connection()
        row = conn.execute(
            "SELECT mtime_ns, size, best, worst, avg FROM finance_ocr_cache WHERE path=?",
            (key,),
        ).fetchone()
        conn.close()
        if row and int(row[0]) == mtime_ns and int(row[1]) == size:
            best, worst, avg = int(row[2]), int(row[3]), int(row[4])
            _OCR_MEM_CACHE[key] = (mtime_ns, size, best, worst, avg)
            return best, worst, avg
    except Exception:
        pass
    return None


def _ocr_cache_put(path: str, best: int, worst: int, avg: int) -> None:
    stamp = _finance_file_stamp(path)
    if not stamp:
        return
    mtime_ns, size = stamp
    key = os.path.normcase(os.path.abspath(path))
    _OCR_MEM_CACHE[key] = (mtime_ns, size, int(best), int(worst), int(avg))
    if len(_OCR_MEM_CACHE) > 500:
        # простая усечка: удаляем половину произвольных ключей
        for k in list(_OCR_MEM_CACHE.keys())[:250]:
            _OCR_MEM_CACHE.pop(k, None)
    try:
        conn = get_db_connection()
        conn.execute(
            """
            INSERT INTO finance_ocr_cache(path, mtime_ns, size, best, worst, avg, updated_at)
            VALUES(?,?,?,?,?,?,?)
            ON CONFLICT(path) DO UPDATE SET
              mtime_ns=excluded.mtime_ns,
              size=excluded.size,
              best=excluded.best,
              worst=excluded.worst,
              avg=excluded.avg,
              updated_at=excluded.updated_at
            """,
            (key, mtime_ns, size, int(best), int(worst), int(avg), time.time()),
        )
        conn.commit()
        conn.close()
    except Exception as e:
        logger.debug(f"OCR cache write skip: {e}")


def _ocr_cache_invalidate(path: str) -> None:
    """Сбрасывает RAM + SQLite кэш OCR для файла (перерасчёт)."""
    key = os.path.normcase(os.path.abspath(path))
    _OCR_MEM_CACHE.pop(key, None)
    # несколько попыток: бот и OCR часто держат SQLite одновременно
    last_err: Exception | None = None
    for attempt in range(4):
        try:
            conn = get_db_connection()
            try:
                conn.execute("PRAGMA busy_timeout=5000")
            except Exception:
                pass
            conn.execute("DELETE FROM finance_ocr_cache WHERE path=?", (key,))
            conn.commit()
            conn.close()
            last_err = None
            break
        except Exception as e:
            last_err = e
            time.sleep(0.05 * (attempt + 1))
    if last_err is not None:
        logger.warning(f"OCR cache invalidate failed: {last_err}")
    logger.info(f"[OCR] cache invalidated {os.path.basename(path)}")


def _get_finance_easyocr_reader():
    """Ленивый EasyOCR reader для запасного чтения финок (en+ru)."""
    global _FINANCE_EASYOCR_READER
    if _FINANCE_EASYOCR_READER is None:
        import easyocr

        logger.info("[OCR] загрузка EasyOCR (finance fallback)…")
        _FINANCE_EASYOCR_READER = easyocr.Reader(["en", "ru"], gpu=False, verbose=False)
    return _FINANCE_EASYOCR_READER


def _text_has_rub(text: str) -> bool:
    """«руб» с типичными OCR-заменами (рyб, pyб, руb…)."""
    low = (text or "").lower().replace(" ", "")
    if any(
        x in low
        for x in (
            "руб",
            "pyб",
            "pуб",
            "рyб",
            "руb",
            "pуb",
            "рублен",
            "рублеи",
            "рублей",
            "оvб",
        )
    ):
        return True
    return bool(re.search(r"[рp][уy][бb]", low))


def _normalize_ocr_amount_text(text: str) -> str:
    """O/О→0 и похожие замены только в числовом контексте."""
    s = text or ""
    trans = str.maketrans(
        {
            "O": "0",
            "o": "0",
            "О": "0",
            "о": "0",
            "З": "3",
            "з": "3",
        }
    )
    return s.translate(trans)


def _easyocr_amount_from_text(text: str, has_rub: bool) -> int | None:
    """
    Достаёт сумму из строки EasyOCR.
    Важно: цифры берём ДО «руб», иначе чат после суммы даёт хвост
    («143325 руб … 9ООк» → 1433259).
    """
    raw = _normalize_ocr_amount_text((text or "").strip())
    # сумма сразу перед «руб» (с опциональным днём: «09 242445 руб»)
    m_rub = re.search(
        r"(?:^|\s)(?:(\d{1,2})\s+)?(\d{3,8})\s*(?:руб|pyб|pуб|рyб|руb|оvб)",
        raw,
        flags=re.IGNORECASE,
    )
    if m_rub:
        day_s, amt_s = m_rub.group(1), m_rub.group(2)
        if day_s is not None:
            day = int(day_s)
            if not (1 <= day <= 31):
                amt_s = day_s + amt_s  # не день — склейка
        v = int(amt_s)
        return v if 100 <= v <= 99_999_999 else None

    m = re.match(r"^(\d{1,2})\s+(\d{3,8})\b", raw)
    if m and 1 <= int(m.group(1)) <= 31:
        v = int(m.group(2))
        return v if 100 <= v <= 99_999_999 else None

    # без «руб»: только ведущий числовой токен, не весь мусор строки
    m_tok = re.match(r"^(\d{1,2}\s+)?(\d{3,8})\b", raw)
    if m_tok:
        day_s, amt_s = m_tok.group(1), m_tok.group(2)
        if day_s:
            day = int(day_s.strip())
            if 1 <= day <= 31:
                v = int(amt_s)
                return v if 100 <= v <= 99_999_999 else None
        v = int(amt_s)
        return v if 100 <= v <= 99_999_999 else None

    digits = "".join(c for c in raw if c.isdigit())
    if len(digits) < 3 or len(digits) > 8:
        return None
    # склейка «08151704 руб» → 151704 (только 8 цифр + руб)
    if len(digits) == 8 and has_rub:
        day2 = int(digits[:2])
        rest = int(digits[2:])
        if 1 <= day2 <= 31 and 10_000 <= rest <= 999_999:
            return rest
    v = int(digits)
    return v if 100 <= v <= 99_999_999 else None


def _easyocr_fix_leading_seven(values: list[int]) -> list[int]:
    """
    EasyOCR часто читает ведущую «1» как «7» (131362→731362, 121610→721610).
    Если 7… на порядок выше медианы, а 1… попадает в кластер — берём 1…
    """
    import numpy as _np

    if len(values) < 5:
        return values
    med = float(_np.median(values))
    if med <= 0:
        return values
    out: list[int] = []
    for v in values:
        s = str(int(v))
        if s.startswith("7") and len(s) >= 5:
            alt = int("1" + s[1:])
            if v >= med * 2.8 and med / 50.0 <= alt <= med * 3.5:
                out.append(alt)
                continue
        out.append(int(v))
    return out


def _is_truncated_amount(short: int, long: int) -> bool:
    """True если short — обрубок long (32345 ← 632345)."""
    if short <= 0 or long <= short:
        return False
    ss, ls = str(int(short)), str(int(long))
    if len(ls) < len(ss) + 1:
        return False
    if not (ls.endswith(ss) or ls.startswith(ss)):
        return False
    # обрубок должен быть заметно меньше «родителя»
    return long >= short * 6


def _drop_truncated_lows(
    values: list[int], reference: list[int] | None = None
) -> list[int]:
    """
    Убирает ложный min, который является хвостом/головой другой суммы
    (pixel 32345 при EasyOCR 632345 руб).
    """
    if not values or len(values) < 3:
        return values
    refs = [int(v) for v in values]
    if reference:
        refs.extend(int(v) for v in reference if v)
    out = [int(v) for v in values]
    for _ in range(4):
        if len(out) < 3:
            break
        lo = min(out)
        parent = next((r for r in refs if _is_truncated_amount(lo, r)), None)
        if parent is None:
            break
        out = [v for v in out if v != lo]
        logger.info(f"[OCR] drop truncated low {lo} (parent {parent})")
    return out if len(out) >= 3 else values


def _fix_spurious_extreme_digits(values: list[int]) -> list[int]:
    """
    Ложный max/min из лишней цифры (1433259 ← 143325+«9» из чата).
    Если пик длиннее типичной длины и без хвоста/головы попадает в кластер — чиним.
    """
    import numpy as _np

    if len(values) < 5:
        return values
    arr = [int(v) for v in values]
    med = float(_np.median(arr))
    if med <= 0:
        return arr
    typ_len = int(round(float(_np.median([len(str(v)) for v in arr]))))
    srt = sorted(arr)
    out = list(arr)

    def _near_cluster(x: int) -> bool:
        if not (med / 50.0 <= x <= med * 6.0):
            return False
        return any(abs(x - v) <= max(x, v) * 0.12 for v in arr if v != x) or (
            med / 8.0 <= x <= med * 4.0
        )

    # max: лишняя последняя цифра (только явный выброс, не реальный best вроде 16920)
    peak = srt[-1]
    second = srt[-2]
    ps = str(peak)
    if (
        len(ps) >= typ_len + 1
        and peak >= second * 1.35
        and peak >= med * 3.5
    ):
        alt = int(ps[:-1])
        if _near_cluster(alt) and alt <= second * 1.2:
            out = [alt if v == peak else v for v in out]
            logger.info(f"[OCR] fix trailing-digit peak {peak} → {alt}")

    # ещё раз на обновлённом списке: лишняя первая цифра у max
    srt2 = sorted(out)
    peak2, second2 = srt2[-1], srt2[-2]
    med2 = float(_np.median(out))
    ps2 = str(peak2)
    if (
        len(ps2) >= typ_len + 1
        and peak2 >= second2 * 1.35
        and peak2 >= med2 * 3.5
        and ps2[0] in "17"
    ):
        alt2 = int(ps2[1:])
        if _near_cluster(alt2) and alt2 <= second2 * 1.2:
            out = [alt2 if v == peak2 else v for v in out]
            logger.info(f"[OCR] fix leading-digit peak {peak2} → {alt2}")

    # min: обрубок другой суммы в том же списке
    out = _drop_truncated_lows(out)
    return out


def _audit_rescan_extremes(
    income_values: list[int],
    pixel_vals: list[int] | None,
    easy_vals: list[int] | None,
) -> list[int]:
    """
    Перерасчёт: явная сверка best/worst между pixel и EasyOCR.
    Ловит склейку чата к max (1.4kk вместо ~900k) и ложный min из чата.
    """
    import numpy as _np

    if not income_values or len(income_values) < 3:
        return income_values
    out = [int(v) for v in income_values]
    out = _fix_spurious_extreme_digits(out)
    pix = [int(v) for v in (pixel_vals or []) if v and v > 0]
    easy = [int(v) for v in (easy_vals or []) if v and v > 0]
    if not pix and not easy:
        return out

    med = float(_np.median(out))
    if med <= 0:
        return out

    f_best = max(out)
    p_best = max(pix) if pix else 0
    e_best = max(easy) if easy else 0
    e_med = float(_np.median(easy)) if easy else 0.0

    # EasyOCR/итог раздул best относительно устойчивого pixel-max
    if (
        p_best >= med * 1.8
        and f_best > p_best * 1.25
        and (e_best == 0 or e_best >= f_best * 0.95 or f_best == e_best)
    ):
        # склейка: итог = pixel/easy-префикс + лишняя цифра
        fs = str(f_best)
        replaced = False
        for cand in (p_best, e_best):
            if cand <= 0:
                continue
            cs = str(cand)
            if (
                len(fs) == len(cs) + 1
                and (fs.startswith(cs) or fs.endswith(cs))
                and cand >= med * 1.5
            ):
                out = [cand if v == f_best else v for v in out]
                if cand not in out:
                    out.append(cand)
                logger.info(
                    f"[OCR] rescan: replace glued best {f_best} → {cand}"
                )
                f_best = cand
                replaced = True
                break
        if not replaced and p_best >= med * 2.0 and f_best >= med * 3.5:
            out = [v for v in out if v < f_best * 0.98]
            if p_best not in out:
                out.append(p_best)
            logger.info(
                f"[OCR] rescan: prefer pixel best {p_best} over {f_best}"
            )
            f_best = p_best

    # EasyOCR склеил max, затем «починил» в мусорный префикс и потерял реальный best
    # (1433259→143325, а pixel best ≈897k). Восстанавливаем pixel-max.
    out_best = max(out)
    if (
        p_best > out_best * 1.15
        and p_best >= med * 2.0
        and p_best <= med * 8.0
        and e_best > 0
        and (
            e_best > p_best * 1.25  # сырой easy был раздут
            or (
                len(str(e_best)) >= len(str(p_best))
                and str(e_best).startswith(str(out_best)[: max(3, len(str(out_best)) - 1)])
            )
            or abs(e_best - out_best) / max(out_best, 1) <= 0.05
        )
    ):
        # не поднимаем best, если easy уверенно видит тот же порядок, что out
        # Не поднимаем pixel-best, если EasyOCR уверенно видит другой max
        # (типичный артефакт: 4400064 вместо 2145700 на АЗС).
        easy_confident_lower = (
            e_best >= med * 1.5
            and len(easy) >= 5
            and p_best > e_best * 1.55
        )
        if (
            not easy_confident_lower
            and not (
                e_best <= p_best * 1.12
                and e_best >= out_best * 0.9
                and e_best >= med * 2.0
            )
        ):
            if p_best not in out:
                out.append(p_best)
            logger.info(
                f"[OCR] rescan: restore pixel best {p_best} (was {out_best})"
            )
            out_best = p_best
        elif easy_confident_lower:
            logger.info(
                f"[OCR] rescan: skip pixel best {p_best} "
                f"(EasyOCR confident {e_best}, n={len(easy)})"
            )

    # pixel раздул best, EasyOCR спокойнее и правдоподобнее
    out_best = max(out)
    if (
        e_best >= med * 1.8
        and out_best > e_best * 1.25
        and out_best >= med * 3.5
        and e_med > 0
        and e_best <= e_med * 6.0
    ):
        out = [v for v in out if v <= e_best * 1.12]
        if e_best not in out:
            out.append(e_best)
        logger.info(
            f"[OCR] rescan: prefer EasyOCR best {e_best} over {out_best}"
        )
        out_best = e_best

    # pixel потерял/сломал best (после анти-склейки), EasyOCR держит правдоподобный max
    out_best = max(out)
    easy_glued_vs_pix = False
    if p_best > 0 and e_best > 0:
        es, ps = str(e_best), str(p_best)
        easy_glued_vs_pix = (
            len(es) == len(ps) + 1 and (es.startswith(ps) or es.endswith(ps))
        ) or (e_best > p_best * 1.3 and e_med > 0 and e_best >= e_med * 3.5)
    if (
        e_best > out_best * 1.15
        and e_best >= med * 2.0
        and e_best <= med * 8.0
        and e_med > 0
        and e_best <= e_med * 5.5
        and not easy_glued_vs_pix
        and (p_best > e_best * 1.25 or out_best < e_best * 0.85)
    ):
        if e_best not in out:
            out.append(e_best)
        logger.info(
            f"[OCR] rescan: restore EasyOCR best {e_best} (was {out_best})"
        )

    # worst: сверка pixel ↔ EasyOCR (обрубки, чат, срезанный min)
    out = _drop_truncated_lows(out, pix + easy)
    if len(out) >= 5 and (pix or easy):
        f_lo = min(out)
        p_lo = min(pix) if pix else f_lo
        e_lo = min(easy) if easy else f_lo
        med2 = float(_np.median(out))
        p_trunc = bool(easy) and any(_is_truncated_amount(p_lo, ev) for ev in easy)
        e_trunc = bool(pix) and any(_is_truncated_amount(e_lo, pv) for pv in pix)

        # pixel-min — обрубок EasyOCR-суммы → берём EasyOCR worst
        if pix and easy and p_trunc and e_lo > p_lo:
            out = [v for v in out if v != p_lo]
            if e_lo not in out:
                out.append(e_lo)
            logger.info(
                f"[OCR] rescan: prefer EasyOCR worst {e_lo} "
                f"(pixel {p_lo} truncated)"
            )
        # EasyOCR-min обрубок → pixel worst
        elif pix and easy and e_trunc and p_lo > e_lo and not p_trunc:
            out = [v for v in out if v != e_lo]
            if p_lo not in out:
                out.append(p_lo)
            logger.info(
                f"[OCR] rescan: prefer pixel worst {p_lo} "
                f"(EasyOCR {e_lo} truncated)"
            )
        # оба источника согласны (±20%), а итог заметно ниже — чат/мусор
        elif (
            pix
            and easy
            and abs(p_lo - e_lo) / max(p_lo, e_lo, 1) <= 0.20
            and f_lo < min(p_lo, e_lo) * 0.65
            and f_lo < med2 / 25.0
        ):
            corroborated = min(p_lo, e_lo)
            out = [v for v in out if v != f_lo]
            if corroborated not in out:
                out.append(corroborated)
            logger.info(
                f"[OCR] rescan: drop uncorroborated worst {f_lo} → {corroborated}"
            )
        # pixel видит правдоподобный worst, EasyOCR его срезал (не обрубок)
        elif pix and easy and len(pix) >= 2 and not p_trunc:
            second_ok = abs(sorted(pix)[1] - e_lo) / max(e_lo, 1) <= 0.18
            if (
                p_lo >= 2800
                and p_lo < e_lo * 0.65
                and p_lo >= med2 / 45.0
                and p_lo <= med2 / 8.0
                and second_ok
                and p_lo not in out
            ):
                out.append(p_lo)
                logger.info(f"[OCR] rescan: restore pixel worst {p_lo}")
        # EasyOCR видит более низкий правдоподобный worst, pixel завысил min
        elif (
            pix
            and easy
            and not e_trunc
            and e_lo >= 2800
            and e_lo < f_lo * 0.85
            and e_lo >= med2 / 45.0
            and e_lo <= med2 / 6.0
        ):
            if e_lo not in out:
                out.append(e_lo)
            logger.info(
                f"[OCR] rescan: restore EasyOCR worst {e_lo} (was {f_lo})"
            )

    return _fix_spurious_extreme_digits(out) if len(out) >= 5 else out


_CHAT_MARKERS = (
    "купл",
    "прод",
    "бюджет",
    "гараж",
    "vip",
    "симк",
    "bmw",
    "торг",
    "цена",
    "ставк",
    "слет",
    "пролам",
    "ищу",
    "подруг",
    "аук",
    "тел",
)


def _easyocr_finance_amounts(pil_img, *, deep: bool = False) -> list[int]:
    """
    Запасной разбор сумм через EasyOCR по кропу модалки.
    Берём в основном строки с «руб», отсекаем чат.
    deep=True (перерасчёт) — BW-фильтр (чёрный текст / белый фон), больше кропов.
    """
    import numpy as _np

    try:
        reader = _get_finance_easyocr_reader()
    except Exception as e:
        logger.warning(f"[OCR] EasyOCR недоступен: {e}")
        return []

    scan_img = pil_img
    if deep:
        try:
            scan_img = _finance_bw_text_filter(pil_img)
            try:
                scan_img.save("debug_ocr_bw.png")
                logger.info("[OCR] deep: сохранён debug_ocr_bw.png (чёрный текст / белый фон)")
            except Exception:
                pass
        except Exception as e:
            logger.warning(f"[OCR] BW-фильтр не удался, цветной кадр: {e}")
            scan_img = pil_img

    W, H = scan_img.size
    if deep or FINANCE_EASYOCR in ("full", "1", "true", "yes"):
        crops = [
            (0.34, 0.08, 0.64, 0.88),
            (0.30, 0.06, 0.68, 0.90),
            (0.26, 0.05, 0.72, 0.92),
            (0.20, 0.04, 0.78, 0.94),
        ]
    else:
        crops = [
            (0.34, 0.08, 0.64, 0.88),
            (0.22, 0.05, 0.78, 0.92),
        ]
    best_vals: list[int] = []
    best_rub = -1
    for L, T, R, B in crops:
        box = (int(W * L), int(H * T), int(W * R), int(H * B))
        if box[2] - box[0] < 40 or box[3] - box[1] < 40:
            continue
        arr = _np.array(scan_img.crop(box).convert("RGB"))
        try:
            results = reader.readtext(arr, detail=1, paragraph=False)
        except Exception as e:
            logger.warning(f"[OCR] EasyOCR readtext: {e}")
            continue
        rub_vals: list[int] = []
        other_vals: list[int] = []
        for _bbox, text, conf in results:
            raw_text = text or ""
            low = raw_text.lower().replace(" ", "")
            has_rub = _text_has_rub(raw_text)
            # строки с «руб» допускаем при более низком conf (худший день часто шумит)
            min_conf = 0.12 if (has_rub and deep) else (0.18 if has_rub else 0.35)
            if conf is not None and float(conf) < min_conf:
                continue
            # чат — отбрасываем (даже с «руб», если явные маркеры)
            if any(x in low for x in _CHAT_MARKERS):
                continue
            digits_only = "".join(c for c in raw_text if c.isdigit())
            if not has_rub and len(digits_only) >= 7 and float(conf or 0) < 0.9:
                continue
            # deep/BW: «руб» часто ломается — допускаем почти чистые суммы 4–8 цифр
            if deep and not has_rub:
                norm = _normalize_ocr_amount_text(raw_text).strip()
                digs = "".join(c for c in norm if c.isdigit())
                if not (
                    4 <= len(digs) <= 8
                    and len(digs) >= max(1, len(re.sub(r"\s+", "", norm)) - 1)
                ):
                    continue
            v = _easyocr_amount_from_text(raw_text, has_rub)
            if v is None:
                continue
            if has_rub:
                rub_vals.append(v)
            else:
                other_vals.append(v)
        # к «руб» добавляем other только если почти совпадает с уже найденной суммой
        # deep/BW: other уже отфильтрованы как «чистые» суммы — включаем
        if len(rub_vals) >= 5:
            vals = list(rub_vals)
            if deep:
                vals.extend(other_vals)
            else:
                for ov in other_vals:
                    if any(abs(ov - rv) <= max(ov, rv) * 0.10 for rv in rub_vals):
                        vals.append(ov)
        elif deep:
            vals = list(rub_vals) + list(other_vals)
        else:
            vals = rub_vals + other_vals
        rub_n = len(rub_vals) + (len(other_vals) if deep else 0)
        if rub_n > best_rub or (rub_n == best_rub and len(vals) > len(best_vals)):
            best_vals = vals
            best_rub = rub_n
        if best_rub >= (14 if deep else 12):
            break

    # deep: если BW дал мало строк — добираем с цветного кадра
    if deep and best_rub < 10 and scan_img is not pil_img:
        logger.info(
            f"[OCR] deep BW мало строк ({best_rub}), доп. проход по цветному кадру"
        )
        color_vals = _easyocr_finance_amounts(pil_img, deep=False)
        if color_vals:
            merged = list(best_vals) + list(color_vals)
            best_vals = merged
            best_rub = max(best_rub, len(color_vals))

    if deep:
        logger.info(f"[OCR] deep EasyOCR rub-rows≈{best_rub} vals={len(best_vals)}")
    cleaned = _easyocr_fix_leading_seven(best_vals)
    return _fix_spurious_extreme_digits(cleaned)


def _score_income_cluster(values: list[int]) -> float:
    """Выше = плотнее кластер и больше строк (для выбора pixel vs EasyOCR)."""
    import numpy as _np

    if len(values) < 3:
        return -1e9
    arr = _np.array(values, dtype=_np.float64)
    med = float(_np.median(arr))
    if med <= 0:
        return -1e9
    # доля значений в окне от медианы
    in_band = [v for v in values if med / 40.0 <= v <= med * 20.0]
    frac = len(in_band) / len(values)
    logs = _np.log10(_np.clip(arr, 1, None))
    # штраф за «космический» max (чат/склейка) относительно медианы
    peak_ratio = float(arr.max() / med)
    peak_pen = max(0.0, _np.log10(max(peak_ratio, 1.0)) - 0.85) * 6.0
    return len(in_band) * 2.0 + frac * 8.0 - float(_np.std(logs)) * 3.0 - peak_pen


def extract_real_finance_data(
    image_path: str, base_income: int, force_rescan: bool = False
):
    """
    Локальный пиксельный OCR финансов Black Russia + EasyOCR fallback.
    Адаптивно: детект размера скрина/модалки, upscale 2..5x, авто-колонка сумм,
    посимвольный Hamming vs эталоны 0–9; при слабом результате — EasyOCR.
    Результат кэшируется по mtime файла (повторный calc мгновенный).
    force_rescan=True — сброс кэша + глубокий EasyOCR (кнопка «Перерасчёт»):
    BW-фильтр (чёрный текст / белый фон), больше кропов, сверка best/worst.
    Без перерасчёта: если есть запись в finance_confirmed_gt.json — берём её.
    Возвращает (best_day, worst_day, avg_income) или (0, 0, 0).
    """
    if force_rescan:
        _ocr_cache_invalidate(image_path)
        logger.info(f"[OCR] deep force_rescan {os.path.basename(image_path)}")
    else:
        # зафиксированные best/worst важнее старого кэша
        confirmed = _finance_gt_lookup(image_path)
        if confirmed is not None:
            logger.info(
                f"[OCR] confirmed GT {os.path.basename(image_path)} "
                f"best={confirmed[0]} worst={confirmed[1]} avg={confirmed[2]}"
            )
            _ocr_cache_put(image_path, confirmed[0], confirmed[1], confirmed[2])
            return confirmed
        cached = _ocr_cache_get(image_path)
        if cached is not None:
            logger.info(
                f"[OCR] cache hit {os.path.basename(image_path)} "
                f"best={cached[0]} worst={cached[1]} avg={cached[2]}"
            )
            return cached

    try:
        import cv2 as _cv2
        import numpy as _np
    except ImportError as e_import:
        logger.error(f"❌ Нет OpenCV/NumPy: {e_import}")
        return (0, 0, 0)

    cv2, np = _cv2, _np

    # --- Эталонные матрицы плотности цифр шрифта BR (12x18), bootstrap с GT ---

    TEMPLATE_W=12
    TEMPLATE_H=18

    BR_DIGIT_TEMPLATES={
     '0': np.array([
      [0,0,0,0,0,0,0,0,0,0,0,0],
      [0,0,0,0,0,0,0,0,0,0,0,0],
      [0,0,0,0,1,1,1,0,0,0,0,0],
      [0,0,0,1,1,0,1,1,1,0,0,0],
      [0,0,1,1,0,0,0,0,1,1,0,0],
      [0,1,1,0,0,0,0,0,0,1,1,0],
      [0,1,1,0,0,0,0,0,0,1,1,0],
      [0,1,1,0,0,0,0,0,0,1,1,0],
      [0,1,1,0,0,0,0,0,0,1,1,0],
      [0,1,1,0,0,0,0,0,0,1,1,0],
      [0,1,1,0,0,0,0,0,0,1,1,0],
      [0,1,1,0,0,0,0,0,0,1,1,0],
      [0,0,1,1,0,0,0,0,1,1,0,0],
      [0,0,1,1,1,0,0,1,1,1,0,0],
      [0,0,0,0,1,1,1,1,0,0,0,0],
      [0,0,0,0,0,0,0,0,0,0,0,0],
      [0,0,0,0,0,0,0,0,0,0,0,0],
      [0,0,0,0,0,0,0,0,0,0,0,0],
     ], dtype=np.uint8),
     '1': np.array([
      [0,0,0,0,0,0,0,0,0,0,0,0],
      [0,0,0,1,1,1,1,1,0,0,0,0],
      [0,0,0,1,1,1,1,1,0,0,0,0],
      [0,0,0,0,0,0,1,1,0,0,0,0],
      [0,0,0,0,0,0,1,1,0,0,0,0],
      [0,0,0,0,0,0,1,1,0,0,0,0],
      [0,0,0,0,0,0,1,1,0,0,0,0],
      [0,0,0,0,0,0,1,1,0,0,0,0],
      [0,0,0,0,0,0,1,1,0,0,0,0],
      [0,0,0,0,0,0,1,1,0,0,0,0],
      [0,0,0,0,0,0,1,1,0,0,0,0],
      [0,0,0,0,0,0,1,1,0,0,0,0],
      [0,0,0,0,0,0,1,1,0,0,0,0],
      [0,0,0,0,0,0,1,1,0,0,0,0],
      [0,0,0,0,0,0,1,1,0,0,0,0],
      [0,0,0,0,0,0,1,1,0,0,0,0],
      [0,0,0,0,0,0,1,1,0,0,0,0],
      [0,0,0,0,0,0,0,0,0,0,0,0],
     ], dtype=np.uint8),
     '2': np.array([
      [0,0,0,0,0,0,0,0,0,0,0,0],
      [0,0,0,1,1,1,1,1,0,0,0,0],
      [0,1,1,1,1,1,1,1,1,0,0,0],
      [0,1,1,1,0,0,0,0,1,1,0,0],
      [0,1,1,0,0,0,0,0,1,1,1,0],
      [0,0,0,0,0,0,0,0,0,1,1,0],
      [0,0,0,0,0,0,0,0,0,1,1,0],
      [0,0,0,0,0,0,0,0,1,1,0,0],
      [0,0,0,0,0,0,0,1,1,0,0,0],
      [0,0,0,0,0,0,1,1,1,0,0,0],
      [0,0,0,0,0,1,1,1,0,0,0,0],
      [0,0,0,0,1,1,1,0,0,0,0,0],
      [0,0,0,0,1,1,0,0,0,0,0,0],
      [0,0,0,1,1,0,0,0,0,0,0,0],
      [0,0,1,1,0,0,0,0,0,0,0,0],
      [0,1,1,1,1,1,1,1,1,1,1,0],
      [0,0,0,0,0,0,0,0,0,0,0,0],
      [0,0,0,0,0,0,0,0,0,0,0,0],
     ], dtype=np.uint8),
     '3': np.array([
      [0,0,0,0,0,0,0,0,0,0,0,0],
      [0,1,1,1,1,1,1,1,1,1,0,0],
      [0,1,1,1,1,1,1,1,1,1,0,0],
      [0,0,0,0,0,0,0,0,1,1,0,0],
      [0,0,0,0,0,0,0,1,1,0,0,0],
      [0,0,0,0,0,0,1,1,0,0,0,0],
      [0,0,0,0,0,1,1,0,0,0,0,0],
      [0,0,0,0,0,1,1,0,0,0,0,0],
      [0,0,0,0,0,1,1,1,1,1,0,0],
      [0,0,0,0,0,0,0,0,1,1,1,0],
      [0,0,0,0,0,0,0,0,0,1,1,0],
      [0,0,0,0,0,0,0,0,0,1,1,0],
      [0,0,0,0,0,0,0,0,0,1,1,0],
      [0,1,1,0,0,0,0,0,1,1,1,0],
      [0,1,1,1,1,0,0,1,1,1,0,0],
      [0,0,0,1,1,1,1,1,0,0,0,0],
      [0,0,0,0,0,0,0,0,0,0,0,0],
      [0,0,0,0,0,0,0,0,0,0,0,0],
     ], dtype=np.uint8),
     '4': np.array([
      [0,0,0,0,0,0,0,0,0,0,0,0],
      [0,0,0,0,0,0,0,0,0,0,0,0],
      [0,0,0,0,0,0,0,0,0,0,0,0],
      [0,0,0,0,0,0,1,1,1,0,0,0],
      [0,0,0,0,0,0,1,1,0,0,0,0],
      [0,0,0,0,0,1,1,0,0,0,0,0],
      [0,0,0,0,1,1,0,0,0,0,0,0],
      [0,0,0,0,1,0,0,0,0,0,0,0],
      [0,0,0,1,0,0,0,1,1,0,0,0],
      [0,0,1,1,0,0,0,1,1,0,0,0],
      [0,1,1,0,0,0,0,1,1,0,0,0],
      [0,1,1,1,1,1,1,1,1,1,1,0],
      [0,0,0,0,0,0,0,1,1,0,0,0],
      [0,0,0,0,0,0,0,1,1,0,0,0],
      [0,0,0,0,0,0,0,1,1,0,0,0],
      [0,0,0,0,0,0,0,0,0,0,0,0],
      [0,0,0,0,0,0,0,0,0,0,0,0],
      [0,0,0,0,0,0,0,0,0,0,0,0],
     ], dtype=np.uint8),
     '5': np.array([
      [0,0,0,0,0,0,0,0,0,0,0,0],
      [0,0,0,1,1,1,1,1,1,1,0,0],
      [0,0,1,1,1,1,1,1,1,1,0,0],
      [0,0,1,1,1,0,1,1,1,1,0,0],
      [0,0,1,1,0,0,0,0,0,0,0,0],
      [0,0,1,1,0,0,0,0,0,0,0,0],
      [0,0,1,1,0,0,0,0,0,0,0,0],
      [0,0,1,1,1,1,1,1,0,0,0,0],
      [0,0,1,1,1,1,1,1,1,0,0,0],
      [0,0,0,0,0,0,0,0,1,1,1,0],
      [0,0,0,0,0,0,0,0,0,1,1,0],
      [0,0,0,0,0,0,0,0,0,1,1,0],
      [0,0,0,0,0,0,0,0,0,1,1,0],
      [0,1,1,0,0,0,0,0,0,1,1,0],
      [0,1,1,1,1,1,1,1,1,1,0,0],
      [0,0,1,1,1,1,1,1,1,0,0,0],
      [0,0,0,0,0,0,0,0,0,0,0,0],
      [0,0,0,0,0,0,0,0,0,0,0,0],
     ], dtype=np.uint8),
     '6': np.array([
      [0,0,0,0,0,0,0,0,0,0,0,0],
      [0,0,0,0,0,0,0,0,0,0,0,0],
      [0,0,0,1,1,1,1,1,1,1,0,0],
      [0,0,1,1,1,1,0,1,1,1,0,0],
      [0,0,1,1,0,0,0,0,0,0,0,0],
      [0,1,1,0,0,0,0,0,0,0,0,0],
      [0,1,1,0,0,0,0,0,0,0,0,0],
      [0,1,0,0,0,1,1,1,1,0,0,0],
      [0,1,0,1,1,1,1,1,1,1,0,0],
      [0,1,1,1,0,0,0,0,1,1,1,0],
      [0,1,1,0,0,0,0,0,0,1,1,0],
      [0,1,1,0,0,0,0,0,0,0,1,0],
      [0,1,1,0,0,0,0,0,0,0,1,0],
      [0,0,1,1,0,0,0,0,0,1,1,0],
      [0,0,0,1,1,1,1,1,1,1,0,0],
      [0,0,0,0,1,1,1,1,1,1,0,0],
      [0,0,0,0,0,0,0,0,0,0,0,0],
      [0,0,0,0,0,0,0,0,0,0,0,0],
     ], dtype=np.uint8),
     '7': np.array([
      [0,0,0,0,0,0,0,0,0,0,0,0],
      [0,0,0,0,0,0,0,0,0,0,0,0],
      [0,0,0,1,1,1,1,1,1,1,0,0],
      [0,0,0,0,0,0,0,0,1,1,1,0],
      [0,1,0,0,0,0,0,0,0,1,1,0],
      [0,1,0,0,0,0,0,0,1,1,0,0],
      [0,0,0,0,0,0,0,1,1,0,0,0],
      [0,0,0,0,0,0,0,1,1,0,0,0],
      [0,0,0,0,0,0,1,1,1,0,0,0],
      [0,0,0,0,0,0,0,1,0,0,0,0],
      [0,0,0,0,0,0,1,1,0,0,0,0],
      [0,0,0,0,0,0,1,0,0,0,0,0],
      [0,0,0,0,0,1,1,0,0,0,0,0],
      [0,0,0,0,0,1,0,0,0,0,0,0],
      [0,0,0,0,1,0,0,0,0,0,0,0],
      [0,0,0,0,0,0,0,0,0,0,0,0],
      [0,0,0,0,0,0,0,0,0,0,0,0],
      [0,0,0,0,0,0,0,0,0,0,0,0],
     ], dtype=np.uint8),
     '8': np.array([
      [0,0,0,0,0,0,0,0,0,0,0,0],
      [0,0,0,0,0,0,0,0,0,0,0,0],
      [0,0,0,1,1,1,1,1,1,0,0,0],
      [0,0,1,1,1,0,0,1,1,1,0,0],
      [0,1,1,0,0,0,0,0,0,1,0,0],
      [0,1,1,0,0,0,0,0,0,1,1,0],
      [0,1,1,0,0,0,0,0,0,1,1,0],
      [0,0,1,1,1,1,1,1,1,0,0,0],
      [0,0,0,1,1,1,1,1,1,0,0,0],
      [0,0,1,1,1,0,0,0,1,1,0,0],
      [0,1,1,0,0,0,0,0,0,1,1,0],
      [0,1,0,0,0,0,0,0,0,0,1,0],
      [0,1,1,0,0,0,0,0,0,1,1,0],
      [0,0,1,1,0,0,0,0,1,1,0,0],
      [0,0,0,1,1,1,1,1,1,0,0,0],
      [0,0,0,0,0,0,0,0,0,0,0,0],
      [0,0,0,0,0,0,0,0,0,0,0,0],
      [0,0,0,0,0,0,0,0,0,0,0,0],
     ], dtype=np.uint8),
     '9': np.array([
      [0,0,0,0,0,0,0,0,0,0,0,0],
      [0,0,0,0,0,0,0,0,0,0,0,0],
      [0,0,0,0,1,1,1,1,0,0,0,0],
      [0,0,1,1,1,0,0,1,1,1,0,0],
      [0,1,1,1,0,0,0,0,1,1,0,0],
      [0,1,1,0,0,0,0,0,0,1,1,0],
      [0,1,1,0,0,0,0,0,0,1,1,0],
      [0,1,1,0,0,0,0,0,0,1,1,0],
      [0,1,1,1,1,1,1,1,1,1,1,0],
      [0,0,1,1,1,1,1,1,0,0,1,0],
      [0,0,0,0,0,0,0,0,0,0,1,0],
      [0,0,0,0,0,0,0,0,0,1,1,0],
      [0,0,0,0,0,0,0,0,1,1,0,0],
      [0,0,1,0,0,0,0,1,1,1,0,0],
      [0,0,1,1,1,1,1,1,1,0,0,0],
      [0,0,0,1,1,1,1,0,0,0,0,0],
      [0,0,0,0,0,0,0,0,0,0,0,0],
      [0,0,0,0,0,0,0,0,0,0,0,0],
     ], dtype=np.uint8),
    }

    TEMPLATE_SHAPE = (TEMPLATE_H, TEMPLATE_W)
    # Эталон: finances/24na7/3.png → после x3 медианная высота строки ~44px
    REF_LINE_H = 44.0
    REF_SCREEN_W, REF_SCREEN_H = 1280, 562

    def _to_ink(gray):
        # Адаптивное размытие под масштаб глифов
        k = max(3, int(round(21 * gray.shape[0] / max(1.0, REF_LINE_H * 30))))
        if k % 2 == 0:
            k += 1
        k = min(31, max(9, k))
        blur = cv2.GaussianBlur(gray, (k, k), 0)
        diff = cv2.subtract(gray, blur)
        _, bw = cv2.threshold(diff, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
        if np.mean(bw) > 127:
            bw = 255 - bw
        # Мягкое закрытие микроразрывов (помогает на полупрозрачном UI), 1 цикл 2x2
        bw = cv2.morphologyEx(bw, cv2.MORPH_CLOSE, np.ones((2, 2), np.uint8), iterations=1)
        return bw

    def _split_lines(bw_img, min_h=None):
        h_img, w_img = bw_img.shape
        if min_h is None:
            min_h = max(5, int(round(h_img * 0.006)))
        ink_per_row = (bw_img > 0).sum(axis=1)
        threshold = max(2, int(w_img * 0.003))
        lines = []
        in_line_flag = False
        start_y = 0
        for y, v in enumerate(ink_per_row):
            has_black = v >= threshold
            if has_black and not in_line_flag:
                in_line_flag = True
                start_y = y
            elif (not has_black) and in_line_flag:
                in_line_flag = False
                if y - start_y >= min_h:
                    lines.append((start_y, y))
        if in_line_flag and h_img - start_y >= min_h:
            lines.append((start_y, h_img))
        return lines

    def _split_chars_x(row_img, ratio=0.06):
        col_ink = (row_img > 0).sum(axis=0)
        threshold = max(1, int(row_img.shape[0] * ratio))
        chars = []
        in_char_flag = False
        start_x = 0
        for x, v in enumerate(col_ink):
            has_black_col = v >= threshold
            if has_black_col and not in_char_flag:
                in_char_flag = True
                start_x = x
            elif (not has_black_col) and in_char_flag:
                in_char_flag = False
                glyph_slice = row_img[:, start_x:x]
                if glyph_slice.shape[1] >= 2 and (glyph_slice > 0).sum() >= 5:
                    chars.append((start_x, x, glyph_slice))
        if in_char_flag:
            glyph_slice = row_img[:, start_x:]
            if glyph_slice.shape[1] >= 2 and (glyph_slice > 0).sum() >= 5:
                chars.append((start_x, row_img.shape[1], glyph_slice))
        return chars

    def _split_wide(g, typical_w):
        gw = g.shape[1]
        n_pieces = int(round(gw / max(typical_w, 1.0)))
        if n_pieces < 2 or gw < typical_w * 1.55:
            return [g]
        col_density = (g > 0).sum(axis=0).astype(np.float32)
        cut_positions = []
        for k in range(1, n_pieces):
            center = int(gw * k / n_pieces)
            lo = max(2, center - max(2, gw // 5))
            hi = min(gw - 2, center + max(2, gw // 5))
            cut_positions.append(lo + int(np.argmin(col_density[lo:hi])) if hi > lo else center)
        result = []
        prev = 0
        for cut in cut_positions + [gw]:
            piece = g[:, prev:cut]
            if piece.shape[1] >= 2 and (piece > 0).sum() >= 5:
                result.append(piece)
            prev = cut
        return result or [g]

    def _pack_bits(g):
        ys, xs = np.where(g > 0)
        if len(xs) == 0:
            return np.zeros(TEMPLATE_SHAPE, dtype=np.uint8)
        cr = g[ys.min():ys.max() + 1, xs.min():xs.max() + 1]
        gh, gw = cr.shape
        scale = min((TEMPLATE_W - 2) / max(1, gw), (TEMPLATE_H - 2) / max(1, gh))
        nw = max(1, int(round(gw * scale)))
        nh = max(1, int(round(gh * scale)))
        resized = cv2.resize((cr > 0).astype(np.uint8) * 255, (nw, nh), interpolation=cv2.INTER_AREA) > 100
        canvas = np.zeros(TEMPLATE_SHAPE, dtype=np.uint8)
        oy = (TEMPLATE_H - nh) // 2
        ox = (TEMPLATE_W - nw) // 2
        canvas[oy:oy + nh, ox:ox + nw] = resized.astype(np.uint8)
        return canvas

    def _count_holes(glyph_img):
        ink = (glyph_img > 0).astype(np.uint8)
        if ink.sum() < 5:
            return 0
        padded = np.pad(ink, 1, constant_values=0)
        inverted = 1 - padded
        mask = np.zeros((padded.shape[0] + 2, padded.shape[1] + 2), np.uint8)
        cv2.floodFill(inverted, mask, (0, 0), 0)
        n_labels, _, _, _ = cv2.connectedComponentsWithStats(inverted.astype(np.uint8), 8)
        return max(0, int(n_labels) - 1)

    def _classify(bits, glyph_img=None):
        scores = []
        for d, tpl in BR_DIGIT_TEMPLATES.items():
            dist = float(np.mean(np.logical_xor(bits.astype(bool), tpl.astype(bool))))
            scores.append((dist, d))
        scores.sort()
        best_dist, best_d = scores[0]
        # 5↔8 только при близком Hamming (иначе ломает уверенные совпадения)
        if glyph_img is not None and len(scores) >= 2:
            second_dist, second_d = scores[1]
            pair = {best_d, second_d}
            if pair <= {"5", "8"} and (second_dist - best_dist) <= 0.06:
                holes = _count_holes(glyph_img)
                if holes >= 2:
                    return "8", best_dist if best_d == "8" else second_dist
                if holes == 0:
                    return "5", best_dist if best_d == "5" else second_dist
        return best_d, best_dist

    def _explode_items(raw, typical):
        items = []
        for s, e, g in raw:
            pieces = _split_wide(g, typical)
            if len(pieces) == 1:
                items.append((s, g))
            else:
                x = s
                for p in pieces:
                    items.append((x, p))
                    x += p.shape[1]
        # Склейка только микро-осколков (не «1»)
        merged = []
        i = 0
        while i < len(items):
            x, g = items[i]
            if g.shape[1] < typical * 0.35 and i + 1 < len(items):
                x2, g2 = items[i + 1]
                gap = x2 - (x + g.shape[1])
                combined_w = g.shape[1] + max(0, gap) + g2.shape[1]
                if gap <= max(4, typical * 0.25) and combined_w <= typical * 1.35:
                    h = max(g.shape[0], g2.shape[0])
                    canvas = np.zeros((h, combined_w), dtype=np.uint8)
                    canvas[:g.shape[0], :g.shape[1]] = g
                    canvas[:g2.shape[0], g.shape[1] + max(0, gap):] = g2
                    merged.append((x, canvas))
                    i += 2
                    continue
            merged.append((x, g))
            i += 1
        return merged

    def _group_by_gaps(items, typical):
        """Режет строку на группы по крупным горизонтальным зазорам (дата | сумма | руб)."""
        if not items:
            return []
        gap_thr = max(8, typical * 0.55)
        groups = [[items[0]]]
        for i in range(len(items) - 1):
            right = items[i][0] + items[i][1].shape[1]
            gap = items[i + 1][0] - right
            if gap >= gap_thr:
                groups.append([items[i + 1]])
            else:
                groups[-1].append(items[i + 1])
        return groups

    def _pick_amount_group(groups):
        """
        Выбирает группу суммы:
        - дата: 1–2 глифа слева
        - сумма: 3–8 глифов (малые точки — сотни/тысячи)
        - руб: 2–3 глифа справа (кириллица, не цифры)
        """
        if not groups:
            return []
        scored = []
        for gi, g in enumerate(groups):
            n = len(g)
            # длина типичной суммы
            len_score = 0.0
            if 5 <= n <= 7:
                len_score = 3.0
            elif n == 4 or n == 8:
                len_score = 1.5
            elif n == 3:
                len_score = 0.8
            elif n >= 4:
                len_score = 0.5
            else:
                len_score = -2.0
            # штраф за крайние группы-даты/руб
            edge_penalty = 0.0
            if gi == 0 and n <= 2:
                edge_penalty = 5.0
            # правая группа 2–3 глифа = почти всегда «руб»
            if gi == len(groups) - 1 and n <= 3 and len(groups) >= 2:
                edge_penalty = 4.0
            elif gi == len(groups) - 1 and n <= 4 and len(groups) >= 2:
                edge_penalty = 2.5
            # бонус за «не край» при ≥3 группах
            mid_bonus = 1.0 if (len(groups) >= 3 and 0 < gi < len(groups) - 1) else 0.0
            scored.append((len_score + mid_bonus - edge_penalty, gi, g))
        scored.sort(reverse=True)
        best = scored[0]
        if best[0] < 0:
            # fallback: самая длинная группа 3+
            long = [g for g in groups if len(g) >= 3]
            if long:
                return max(long, key=len)
            return groups[0] if len(groups) == 1 else groups[min(1, len(groups) - 1)]
        return best[2]

    def _extract_amount_glyphs(row_img, scale_info, x0_hint=None, x1_hint=None):
        raw = _split_chars_x(row_img, scale_info["char_ratio"])
        if not raw:
            return []
        # Аппаратный срез колонки сумм (адаптивно под layout/разрешение)
        if x0_hint is not None or x1_hint is not None:
            pad = max(2, int(round(scale_info["line_h"] * 0.08)))
            lo = 0 if x0_hint is None else max(0, x0_hint - pad)
            hi = row_img.shape[1] if x1_hint is None else min(row_img.shape[1], x1_hint + pad)
            raw = [(s, e, g) for s, e, g in raw if e > lo and s < hi and s >= lo - pad]
        if not raw:
            return []
        widths = [e - s for s, e, _ in raw]
        mid = [w for w in widths if scale_info["min_w"] <= w <= scale_info["max_w"]]
        typical = float(np.median(mid)) if mid else float(np.median(widths)) if widths else 14.0
        typical = max(6.0, typical)
        items = _explode_items(raw, typical)
        if len(items) < 3:
            return [g for _, g in items]
        groups = _group_by_gaps(items, typical)
        amount = _pick_amount_group(groups)
        return [g for _, g in amount]

    def _estimate_scale(bw_img, lines):
        """Оценивает масштаб шрифта по медианной высоте строк данных."""
        if not lines:
            return {
                "line_h": REF_LINE_H,
                "scale": 1.0,
                "char_ratio": 0.06,
                "min_w": 8,
                "max_w": 40,
            }
        heights = [e - s for s, e in lines]
        # Берём медиану «типичных» строк (отсекаем заголовок/кнопки)
        med = float(np.median(heights))
        core = [h for h in heights if abs(h - med) <= med * 0.45]
        line_h = float(np.median(core)) if core else med
        scale = line_h / REF_LINE_H
        scale = float(np.clip(scale, 0.55, 1.8))
        return {
            "line_h": line_h,
            "scale": scale,
            "char_ratio": float(np.clip(0.06 / scale, 0.04, 0.12)),
            "min_w": max(5, int(round(8 * scale))),
            "max_w": max(20, int(round(40 * scale))),
        }

    def _adaptive_upscale(W, H):
        """
        Подбирает коэффициент увеличения под разрешение скрина.
        База x3 на эталоне 1280x562; для других высот — 2..5.
        """
        up = 3.0 * (REF_SCREEN_H / max(1.0, float(H)))
        up *= (float(W) / REF_SCREEN_W) ** 0.15
        up = int(round(float(np.clip(up, 2, 5))))
        return up

    def _find_finance_band(pil_img):
        """
        Ищет горизонтальную полосу модалки финансов под разные layout/разрешения.
        Возвращает crop_box в координатах исходника.
        """
        W, H = pil_img.size
        # Широкий поиск: модалка почти всегда в центральной трети–половине
        candidates = [
            (0.39, 0.61),
            (0.34, 0.62),
            (0.30, 0.65),
            (0.36, 0.58),
            (0.42, 0.64),
        ]
        # Узкие/сдвинутые/высокие кадры — шире набор кропов (модалка часто не 39–61)
        if W < 1260 or W > 1300 or H > 620 or abs(W / max(H, 1) - 1280 / 562) > 0.35:
            candidates = [
                (0.28, 0.58),
                (0.30, 0.62),
                (0.25, 0.55),
                (0.33, 0.60),
                (0.35, 0.63),
                (0.32, 0.58),
                (0.36, 0.66),
                (0.40, 0.66),
                (0.22, 0.52),
                (0.39, 0.61),
            ] + candidates
        best = None
        best_score = -1e9
        up = _adaptive_upscale(W, H)
        for L, R in candidates:
            box = (int(W * L), int(H * 0.08), int(W * R), int(H * 0.88))
            if box[2] - box[0] < 40 or box[3] - box[1] < 40:
                continue
            crop = pil_img.crop(box).resize(
                ((box[2] - box[0]) * up, (box[3] - box[1]) * up), Image.Resampling.LANCZOS
            )
            bw = _to_ink(np.array(crop.convert("L"), dtype=np.uint8))
            lines = _split_lines(bw)
            if len(lines) < 8:
                continue
            hs = [e - s for s, e in lines]
            med_h = float(np.median(hs))
            # Ищем длинный блок однородных строк (список финки)
            score = -1e9
            for i in range(len(lines)):
                for j in range(i + 10, len(lines) + 1):
                    block = hs[i:j]
                    med = float(np.median(block))
                    if med < 6:
                        continue
                    if float(np.std(block)) > med * 0.4:
                        continue
                    # бонус за 15–20 строк
                    n = j - i
                    compactness = 1.0 / (1.0 + abs(n - 17))
                    score = max(score, n * 2.0 + compactness * 5.0 - float(np.std(block)) / med)
            # Предпочитаем кроп, где есть явные группы дата|сумма (зазоры)
            gap_hits = 0
            amount_len_hits = 0
            left_clip_hits = 0
            data_lines = lines[1:18] if len(lines) >= 16 else lines
            for s, e in data_lines[:12]:
                row = bw[max(0, s - 1):min(bw.shape[0], e + 1)]
                chars = _split_chars_x(row, 0.06)
                if len(chars) < 5:
                    continue
                widths = [b - a for a, b, _ in chars]
                typ = float(np.median(widths)) if widths else 14.0
                for i in range(len(chars) - 1):
                    gap = chars[i + 1][0] - chars[i][1]
                    if gap >= max(8, typ * 0.55):
                        gap_hits += 1
                        break
                # оценка «полноты» суммы: группа 4–8 глифов не у левого края
                items = _explode_items(chars, max(6.0, typ))
                groups = _group_by_gaps(items, max(6.0, typ))
                amount = _pick_amount_group(groups)
                if 4 <= len(amount) <= 8:
                    amount_len_hits += 1
                    if amount[0][0] <= max(3, int(typ * 0.35)):
                        left_clip_hits += 1
            score += gap_hits * 1.5
            score += amount_len_hits * 2.0
            score -= left_clip_hits * 3.5  # обрезанные слева суммы — плохой кроп
            # лёгкий бонус канону 39–61 только на эталонном 1280×~560
            if (
                abs(L - 0.39) < 0.01
                and abs(R - 0.61) < 0.01
                and 1260 <= W <= 1300
                and 540 <= H <= 600
            ):
                score += 5.0
            score -= abs((L + R) / 2 - 0.5) * 2.0
            score -= abs((R - L) - 0.22) * 2.0
            if 15 <= len(lines) <= 22:
                score += 4.0
            if score > best_score:
                best_score = score
                best = (box, up, bw, lines, (L, R))
        if best is None:
            # fallback hard crop
            box = (int(W * 0.39), int(H * 0.09), int(W * 0.61), int(H * 0.87))
            up = _adaptive_upscale(W, H)
            crop = pil_img.crop(box).resize(
                ((box[2] - box[0]) * up, (box[3] - box[1]) * up), Image.Resampling.LANCZOS
            )
            bw = _to_ink(np.array(crop.convert("L"), dtype=np.uint8))
            lines = _split_lines(bw)
            return box, up, bw, lines, (0.39, 0.61)
        return best

    def _amount_x_window(bw, lines, scale_info):
        """
        По нескольким строкам голосует за X-диапазон колонки сумм,
        чтобы аппаратно отсечь дату слева и «руб» справа в debug и сегментации.
        Приоритет: зазоры дата|сумма и сумма|руб (надёжнее, чем длина группы).
        """
        data = lines[1:] if len(lines) >= 16 else lines
        lefts, rights = [], []
        gap_left, gap_right = [], []
        for s, e in data[:18]:
            row = bw[max(0, s - 1):min(bw.shape[0], e + 1)]
            raw = _split_chars_x(row, scale_info["char_ratio"])
            if len(raw) < 4:
                continue
            widths = [b - a for a, b, _ in raw]
            mid = [w for w in widths if scale_info["min_w"] <= w <= scale_info["max_w"]]
            typical = float(np.median(mid)) if mid else float(np.median(widths))
            typical = max(6.0, typical)
            items = _explode_items(raw, typical)
            # Голоса по крупным зазорам: первый = дата|сумма, последний = сумма|руб
            big = []
            for i in range(len(items) - 1):
                right = items[i][0] + items[i][1].shape[1]
                gap = items[i + 1][0] - right
                if gap >= max(8, typical * 0.55):
                    big.append((gap, right, items[i + 1][0]))
            if len(big) >= 2:
                big_sorted = sorted(big, key=lambda t: t[1])  # by x
                gap_left.append(big_sorted[0][2])  # start of amount after first big gap
                gap_right.append(big_sorted[-1][1])  # end of amount before last big gap
            elif len(big) == 1:
                # один зазор: если слева ≤2 глифа — дата|сумма(+руб); иначе сумма|руб
                n_before = sum(
                    1
                    for x, g in items
                    if x + g.shape[1] <= big[0][1] + 1
                )
                if n_before <= 2:
                    gap_left.append(big[0][2])
                else:
                    gap_right.append(big[0][1])
            groups = _group_by_gaps(items, typical)
            amount = _pick_amount_group(groups)
            # сумма: 3–8 глифов (малые бизнесы дают 3–4 знака); «руб» 2–3 — отсекаем
            if 3 <= len(amount) <= 8:
                lefts.append(amount[0][0])
                rights.append(amount[-1][0] + amount[-1][1].shape[1])
        pad = int(max(4, scale_info["line_h"] * 0.15))
        # Зазоры сумма|руб надёжнее прав границы (не захватываем кириллицу как цифры)
        if len(gap_left) >= 3 and len(gap_right) >= 3:
            x0 = max(0, int(np.percentile(gap_left, 15)) - pad)
            x1 = min(bw.shape[1], int(np.percentile(gap_right, 85)) + pad // 2)
        elif len(lefts) >= 3:
            x0 = max(0, int(np.percentile(lefts, 15)) - pad)
            x1 = min(bw.shape[1], int(np.percentile(rights, 85)) + pad // 2)
            if len(gap_right) >= 2:
                x1 = min(x1, int(np.percentile(gap_right, 80)) + pad // 2)
        elif len(gap_left) >= 3:
            x0 = max(0, int(np.percentile(gap_left, 15)) - pad)
            x1 = min(
                bw.shape[1],
                int(np.percentile(gap_right, 80)) + pad // 2
                if gap_right
                else int(bw.shape[1] * 0.78),
            )
        else:
            # fallback: центральные 55% кропа
            x0 = int(bw.shape[1] * 0.18)
            x1 = int(bw.shape[1] * 0.78)
        # Если сумма у самого левого края — вероятно обрезана, расширяем влево
        if lefts and int(np.percentile(lefts, 20)) <= pad * 2:
            x0 = 0
        if x1 - x0 < bw.shape[1] * 0.12:
            return int(bw.shape[1] * 0.12), int(bw.shape[1] * 0.82)
        return x0, x1

    def _strip_date_math(raw_digit_str):
        # Малые точки (одежда/закусочные) дают сотни–тысячи; топ — до ~99 млн
        MIN_INCOME, MAX_INCOME = 100, 99_999_999
        s = "".join(c for c in raw_digit_str if c.isdigit())
        if len(s) < 3:
            return None

        def is_plausible(num):
            return MIN_INCOME <= num <= MAX_INCOME

        cands = []
        # Полная сумма 3–8 знаков — высший приоритет (раньше 8-значные ломались обрезкой до 7)
        if 3 <= len(s) <= 8 and is_plausible(int(s)):
            cands.append(((-2, -len(s), 0, 0), int(s)))
        # Усечение только при склейке дата+сумма (9+ цифр)
        if len(s) >= 9 and is_plausible(int(s[:8])):
            cands.append(((0, 0, 1, 0), int(s[:8])))
        if len(s) >= 9 and is_plausible(int(s[:7])):
            cands.append(((0, 1, 1, 0), int(s[:7])))
        if len(s) == 7 and is_plausible(int(s[:6])):
            cands.append(((1, 0, 1, 0), int(s[:6])))

        for skip in (0, 1, 2):
            if len(s) <= skip:
                continue
            rest = s[skip:]
            day_ok = False
            if skip == 2 and s[:2].isdigit():
                day_ok = 1 <= int(s[:2]) <= 31
            elif skip == 1 and s[0].isdigit():
                day_ok = 1 <= int(s[0]) <= 9
            for take in range(min(8, len(rest)), 2, -1):
                v = int(rest[:take])
                if not is_plausible(v):
                    continue
                leftover = len(rest) - take
                # date-skip только если день валиден и хвоста почти нет
                prio = (
                    1 if skip else 0,
                    0 if (skip == 0 and leftover == 0) else 1,
                    0 if (day_ok and leftover == 0) else 1,
                    abs(take - 6),
                    leftover,
                )
                cands.append((prio, v))
        if not cands:
            return None
        cands.sort(key=lambda x: x[0])
        return int(cands[0][1])

    def _trim_by_confidence(digits, dists):
        if not digits:
            return digits, dists
        while digits and dists and dists[-1] > 0.22 and len(digits) > 4:
            digits.pop()
            dists.pop()
        # Хвост режем только при явном проседании уверенности.
        # Порог 0.14 ломал реальные 7-значные (76.png: 1385139 → 138513).
        def _weak_tail(head_mean, tail_dist):
            return tail_dist > max(0.18, head_mean + 0.10)

        if len(digits) >= 7:
            head6 = float(np.mean(dists[:6]))
            if head6 < 0.12 and _weak_tail(head6, dists[6]):
                digits, dists = digits[:6], dists[:6]
        # 8-я цифра легитимна для крупных бизнесов — режем только явный мусор
        if len(digits) >= 9:
            head8 = float(np.mean(dists[:8]))
            if head8 < 0.12 and _weak_tail(head8, dists[8]):
                digits, dists = digits[:8], dists[:8]
        elif len(digits) >= 8:
            head7 = float(np.mean(dists[:7]))
            if head7 < 0.10 and dists[7] > max(0.24, head7 + 0.14):
                digits, dists = digits[:7], dists[:7]
        for i in range(5, len(dists)):
            prev_max = max(dists[:i]) if i else 0
            if dists[i] > 0.28 and dists[i] >= prev_max + 0.12 and i >= 7:
                digits = digits[:i]
                dists = dists[:i]
                break
        return digits, dists

    if not os.path.exists(image_path):
        logger.warning(f"Файл скриншота не найден: {image_path}")
        return (0, 0, 0)

    try:
        pil_img = Image.open(image_path).convert("RGB")
        W, H = pil_img.size
        box, up, bw_full, lines_full, lr = _find_finance_band(pil_img)
        scale_info = _estimate_scale(bw_full, lines_full)
        logger.info(
            f"[OCR] screen={W}x{H} crop={lr} up={up}x line_h={scale_info['line_h']:.1f} "
            f"scale={scale_info['scale']:.2f} lines={len(lines_full)}"
        )

        # debug показывает колонку сумм; OCR идёт по полному кропу + group-split дата|сумма|руб
        ax0, ax1 = _amount_x_window(bw_full, lines_full, scale_info)
        dbg = bw_full[:, ax0:ax1] if ax1 > ax0 else bw_full
        # OCR теперь идёт в потоках: дебаг-файл не должен ломать расчёт (гонка записи); OCR_DEBUG_IMAGE=0 отключает
        if os.environ.get("OCR_DEBUG_IMAGE", "1") != "0":
            try:
                cv2.imwrite("debug_ocr.png", 255 - dbg)
            except Exception:
                pass
        logger.info(f"[OCR] debug_ocr.png amount-band x=[{ax0}:{ax1}] size={dbg.shape[1]}x{dbg.shape[0]}")

        bw_ink = bw_full
        line_bounds = lines_full
        med_line_h = float(np.median([e - s for s, e in line_bounds])) if line_bounds else 20.0
        raw_rows = []  # (raw_str, mean_dist, value_guess)
        for line_idx, (s_y, e_y) in enumerate(line_bounds):
            row_h = e_y - s_y
            # Заголовок «Прибыль»: обычно короче/иной высоты, чем строки сумм
            if line_idx == 0 and len(line_bounds) >= 16 and row_h < med_line_h * 0.85:
                continue
            row_img = bw_ink[max(0, s_y - 1):min(bw_ink.shape[0], e_y + 1), :]
            glyphs = _extract_amount_glyphs(row_img, scale_info, ax0, ax1)
            if len(glyphs) < 3:
                continue
            digits, dists = [], []
            for glyph in glyphs:
                ch, dist = _classify(_pack_bits(glyph), glyph)
                digits.append(ch)
                dists.append(dist)
            digits, dists = _trim_by_confidence(digits, dists)
            if len(digits) < 3:
                continue
            mean_dist = float(np.mean(dists))
            if mean_dist > 0.22:
                continue
            if len(set(digits)) == 1 and len(digits) >= 5:
                continue
            raw_sum_str = "".join(digits)
            guess = _strip_date_math(raw_sum_str)
            if guess is not None:
                raw_rows.append((raw_sum_str, mean_dist, guess, len(digits)))

        if not raw_rows:
            easy_vals = _easyocr_finance_amounts(pil_img)
            if len(easy_vals) >= 3:
                logger.info(f"[OCR] pixel пуст → EasyOCR rows={len(easy_vals)}")
                income_values = easy_vals
                # прыгаем к финальной очистке ниже через метку нельзя — обработаем тут
                def _drop_magnitude_outliers_early(values):
                    if len(values) < 4:
                        return values
                    med = float(np.median(values))
                    if med <= 0:
                        return values
                    lo, hi = med / 80.0, med * 25.0
                    kept = [v for v in values if lo <= v <= hi]
                    return kept if len(kept) >= 3 else values

                income_values = _drop_magnitude_outliers_early(income_values)
                if income_values:
                    best_day = int(max(income_values))
                    worst_day = int(min(income_values))
                    avg_income = int(sum(income_values) / len(income_values))
                    logger.info(
                        f"🏆 OCR OK rows={len(income_values)} best={best_day} "
                        f"worst={worst_day} avg={avg_income} (=sum/n)"
                    )
                    _ocr_cache_put(image_path, best_day, worst_day, avg_income)
                    return (best_day, worst_day, avg_income)
            logger.warning("[OCR] Нет валидных строк — (0, 0, 0)")
            return (0, 0, 0)
        logger.debug(
            "[OCR] raw_rows="
            + str([(r, g, ln) for r, _, g, ln in raw_rows])
        )

        # Адаптивный консенсус длины: 3–8 легитимны; режем только 9+ (склейка) или слабый хвост
        from collections import Counter
        conf_lens = [ln for _, dist, _, ln in raw_rows if dist <= 0.11 and 3 <= ln <= 8]
        base_lens = conf_lens if len(conf_lens) >= 3 else [ln for *_, ln in raw_rows if 3 <= ln <= 8]
        target_len = int(np.median(base_lens)) if base_lens else 6
        cnt = Counter(base_lens)
        has_8 = cnt.get(8, 0) >= 1
        has_7 = cnt.get(7, 0) >= 1
        has_6 = cnt.get(6, 0) >= 1
        has_5 = cnt.get(5, 0) >= 1
        has_4 = cnt.get(4, 0) >= 1
        _MIN_OK, _MAX_OK = 100, 99_999_999

        income_values = []
        for raw_sum_str, mean_dist, guess, ln in raw_rows:
            val = guess
            s = "".join(c for c in raw_sum_str if c.isdigit())
            # 8 знаков на скрине с восьмёрками — оставляем целиком (клубы/развлечения)
            if len(s) == 8 and has_8 and _MIN_OK <= int(s) <= _MAX_OK:
                val = int(s)
            # Явный мусор 9+ знаков → обрезаем до моды скрина
            elif len(s) >= 9:
                for take in (
                    (8, 7, 6)
                    if has_8
                    else (7, 6, 5)
                    if has_7
                    else (6, 5, 4)
                    if has_6
                    else (5, 4, 6)
                ):
                    if take <= len(s) and _MIN_OK <= int(s[:take]) <= _MAX_OK:
                        val = int(s[:take])
                        break
            # Лишний хвост у 7-значного на скрине, где почти нет семёрок (типичный «лишний ноль»)
            elif len(s) == 7 and not has_7 and not has_8 and has_6 and mean_dist > 0.11:
                if _MIN_OK <= int(s[:6]) <= _MAX_OK:
                    val = int(s[:6])
            # Лишняя голова у 6-значного на скрине из пятёрок
            elif len(s) == 6 and not has_6 and has_5 and mean_dist > 0.11:
                if _MIN_OK <= int(s[1:6]) <= _MAX_OK:
                    val = int(s[1:6])
                elif _MIN_OK <= int(s[:5]) <= _MAX_OK:
                    val = int(s[:5])
            # Ведущий ноль после кропа колонки — артефакт разбросанного шрифта/даты
            elif len(s) >= 4 and s.startswith("0") and not s.startswith("00"):
                s2 = s.lstrip("0")
                if len(s2) >= 3 and _MIN_OK <= int(s2) <= _MAX_OK:
                    val = int(s2)
            # Мусор вроде 111111 от размазанных линий/шума
            if len(set(str(val))) == 1 and val >= 1111:
                continue
            income_values.append(val)

        if not income_values:
            logger.warning("[OCR] Нет валидных строк — (0, 0, 0)")
            return (0, 0, 0)

        def _is_truncated_ghost(v, others):
            """
            Обломок суммы при «разбросанном» шрифте: 6230 из 623040 / 623880.
            Не трогаем реальные малые дни вроде 3255 / 71190.
            """
            sv = str(int(v))
            for o in others:
                if o == v:
                    continue
                so = str(int(o))
                if len(so) <= len(sv):
                    continue
                # v — суффикс/префикс/внутренняя часть o, и o примерно на порядок+ больше
                if (so.endswith(sv) or so.startswith(sv) or sv in so) and o >= v * 8:
                    return True
            return False

        cleaned = []
        for v in income_values:
            if _is_truncated_ghost(v, income_values):
                logger.info(f"[OCR] drop truncated ghost {v}")
                continue
            cleaned.append(v)
        if len(cleaned) >= max(3, int(len(income_values) * 0.6)):
            income_values = cleaned

        if not income_values:
            logger.warning("[OCR] Нет валидных строк после очистки — (0, 0, 0)")
            return (0, 0, 0)

        def _drop_length_outliers(values):
            """
            Узкие правила (не ломают смешанные 6/7 на 24/7):
            • фон из 8-значных (клубы) → выкинуть обломанные 7-значные << min
            • фон из 7-значных → выкинуть склеенные 8-значные >> max
            """
            if len(values) < 5:
                return values
            eights = [v for v in values if v >= 10_000_000]
            sevens = [v for v in values if 1_000_000 <= v < 10_000_000]
            out = list(values)
            if len(eights) >= max(5, len(values) // 2):
                min8 = min(eights)
                dropped = [v for v in sevens if v < min8 * 0.55]
                if dropped:
                    logger.info(f"[OCR] drop short outliers on 8-digit screen: {dropped}")
                    out = [v for v in out if v not in dropped]
            elif len(sevens) >= max(5, len(values) // 2) and eights:
                max7 = max(sevens)
                dropped = [v for v in eights if v > max7 * 1.35]
                if dropped:
                    logger.info(f"[OCR] drop long outliers on 7-digit screen: {dropped}")
                    out = [v for v in out if v not in dropped]
            return out if len(out) >= 3 else values

        income_values = _drop_length_outliers(income_values)

        def _drop_magnitude_outliers(values):
            """
            Выкидывает одиночные «космические» суммы (склейка руб/дата),
            которые на порядок+ выше/ниже медианы кластера.
            Сначала чистим пики — иначе peak-фильтр убивает реальные малые дни.
            """
            if len(values) < 4:
                return values
            med = float(np.median(values))
            if med <= 0:
                return values
            # окно шире вниз (малые дни на 24/7); вверх — до ×25 (волатильность 24/7)
            lo, hi = med / 80.0, med * 25.0
            kept = [v for v in values if lo <= v <= hi]
            # если медиана сама артефакт (один пик + обломки) — пробуем медиану «ядра»
            if len(kept) < max(3, int(len(values) * 0.55)):
                core = [v for v in values if v < np.percentile(values, 85)]
                if len(core) >= 3:
                    med2 = float(np.median(core))
                    lo2, hi2 = med2 / 80.0, med2 * 25.0
                    kept2 = [v for v in values if lo2 <= v <= hi2]
                    if len(kept2) >= max(3, int(len(values) * 0.55)):
                        kept = kept2
            if len(kept) >= max(3, int(len(values) * 0.55)):
                dropped = sorted(set(values) - set(kept))
                if dropped:
                    logger.info(
                        f"[OCR] drop magnitude outliers (med≈{med:.0f}): {dropped}"
                    )
                values = kept
            # одиночный «чат-пик»: только явный космос (≥12× med и ≥3× второго max).
            # Реальный лучший день на 24/7/ПВЗ часто ×5–8 от медианы — не трогаем.
            if len(values) >= 5:
                srt = sorted(values)
                med2 = float(np.median(srt))
                if (
                    med2 > 0
                    and srt[-1] >= med2 * 12.0
                    and srt[-1] >= srt[-2] * 3.0
                ):
                    logger.info(
                        f"[OCR] drop single chat-peak {srt[-1]} "
                        f"(2nd={srt[-2]}, med≈{med2:.0f})"
                    )
                    values = srt[:-1]
            # ложный минимум из чата: только явный обломок (≪ 2-го и ≪ med).
            # Порог /20 к 2-му сохраняет реальный худший 24/7 (3115 при 2nd≈53k).
            if len(values) >= 6:
                srt = sorted(values)
                med2 = float(np.median(srt))
                if (
                    med2 > 0
                    and srt[0] < med2 / 30.0
                    and srt[0] < srt[1] / 20.0
                    and srt[1] >= med2 / 8.0
                ):
                    logger.info(
                        f"[OCR] drop isolated chat-min {srt[0]} "
                        f"(2nd={srt[1]}, med≈{med2:.0f})"
                    )
                    values = srt[1:]
            return values

        income_values = _drop_magnitude_outliers(income_values)

        # Жёсткое отсечение артефактов рамок/дат на крупном бизнесе.
        # Раньше порог 100k убивал реальный худший день АЗС (16–40k при med>1M).
        # Держим окно как у magnitude-фильтра: не ниже med/80, минимум 5k.
        med_v = float(np.median(income_values)) if income_values else 0.0
        if med_v > 1_000_000:
            floor = max(5_000, int(med_v / 80.0))
            filtered = [v for v in income_values if v >= floor]
            if len(filtered) >= 3:
                dropped = sorted(set(income_values) - set(filtered))
                if dropped:
                    logger.info(
                        f"[OCR] drop low artifacts (<{floor} @ med>{med_v:.0f}): {dropped}"
                    )
                income_values = filtered

        # EasyOCR: по умолчанию только при слабом pixel (сервер CPU не тянет torch на каждый calc)
        # FINANCE_EASYOCR=0|lastresort|auto|full; force_rescan всегда тянет EasyOCR (кроме явного off)
        pixel_vals_snapshot = list(income_values) if income_values else []
        easy_vals_snapshot: list[int] = []
        pixel_score = _score_income_cluster(income_values) if income_values else -1e9
        mode = FINANCE_EASYOCR
        peak_suspicious = False
        floor_suspicious = False
        if income_values and len(income_values) >= 5:
            _med = float(np.median(income_values))
            if _med > 0:
                if max(income_values) >= _med * 3.5:
                    peak_suspicious = True
                srt_p = sorted(income_values)
                if srt_p[0] < _med / 20.0 and srt_p[0] < srt_p[1] / 3.0:
                    floor_suspicious = True
        if force_rescan and mode not in ("0", "off", "false", "no"):
            need_easy = True
        elif mode in ("0", "off", "false", "no"):
            need_easy = False
        elif mode in ("lastresort", "rare"):
            need_easy = len(income_values) < 3
        elif mode in ("full", "1", "true", "yes"):
            need_easy = True
        else:
            # auto (default): EasyOCR при слабом pixel / кривом кадре /
            # подозрительном best/worst (чат-пик или ложный минимум)
            odd_frame = W < 1000 or H > 650 or abs(W / max(H, 1) - 1280 / 562) > 0.45
            need_easy = (
                len(income_values) < 5
                or len(income_values) < 14  # неполный список 20 дней — часто битый best/worst
                or pixel_score < 10.0
                or (odd_frame and len(income_values) <= 8)
                or peak_suspicious
                or floor_suspicious
            )
        if need_easy:
            easy_vals = _easyocr_finance_amounts(pil_img, deep=bool(force_rescan))
            if easy_vals:
                easy_vals_snapshot = list(easy_vals)
                easy_vals = _drop_length_outliers(easy_vals)
                easy_vals = _drop_magnitude_outliers(easy_vals)
                sp = _score_income_cluster(income_values) if income_values else -1e9
                se = _score_income_cluster(easy_vals)
                logger.info(
                    f"[OCR] EasyOCR candidates={len(easy_vals)} score={se:.1f} "
                    f"vs pixel={len(income_values)} score={sp:.1f}"
                )
                use_easy = False
                if not income_values and len(easy_vals) >= 3:
                    use_easy = True
                elif len(easy_vals) >= 3:
                    # при близком качестве EasyOCR чаще точнее по «руб»/крайностям
                    if se >= sp:
                        use_easy = True
                    elif income_values:
                        p_med = float(np.median(income_values))
                        e_med = float(np.median(easy_vals))
                        p_dig = float(np.mean([len(str(v)) for v in income_values]))
                        e_dig = float(np.mean([len(str(v)) for v in easy_vals]))
                        p_peak = max(income_values) / max(p_med, 1.0)
                        e_peak = max(easy_vals) / max(e_med, 1.0)
                        p_floor = min(income_values) / max(p_med, 1.0)
                        e_floor = min(easy_vals) / max(e_med, 1.0)
                        # pixel — усечённый префикс EasyOCR (185917 vs 1859176)
                        trunc_hits = 0
                        for pv in income_values:
                            spv = str(pv)
                            for ev in easy_vals:
                                sev = str(ev)
                                if (
                                    len(sev) > len(spv)
                                    and (sev.startswith(spv) or sev.endswith(spv))
                                    and ev >= pv * 8
                                ):
                                    trunc_hits += 1
                                    break
                        if e_dig >= p_dig + 0.35 and se >= sp - 2.5:
                            use_easy = True
                        elif trunc_hits >= 1 and se >= sp - 3.0:
                            use_easy = True
                        elif p_peak >= 5.0 and e_peak < 4.0 and se >= sp - 3.0:
                            use_easy = True
                        elif e_med > p_med * 1.35 and se >= sp - 2.0:
                            use_easy = True
                        # pixel раздул max чатом (peak≫median), EasyOCR спокойнее
                        elif (
                            p_peak >= 3.5
                            and max(income_values) > max(easy_vals) * 1.45
                            and e_peak <= 5.0
                            and p_peak > e_peak + 1.0
                            and len(easy_vals) >= 8
                            and se >= sp - 6.0
                        ):
                            use_easy = True
                        # pixel пропустил реальный max, EasyOCR его видит и кластер ок
                        elif (
                            max(easy_vals) > max(income_values) * 1.25
                            and e_peak <= 8.0
                            and len(easy_vals) >= 8
                            and se >= sp - 4.0
                        ):
                            use_easy = True
                        # близкий score → EasyOCR, НО оставляем pixel если он один видит
                        # правдоподобный worst, а 2-й pixel-день совпадает с EasyOCR-min
                        # (#8: 3115 + 52922; не #89: 4625 + чужой 2-й)
                        elif se >= sp - 2.0 and len(easy_vals) >= 10:
                            p_sorted = sorted(income_values)
                            p_lo, e_lo = p_sorted[0], min(easy_vals)
                            second_ok = (
                                len(p_sorted) >= 2
                                and abs(p_sorted[1] - e_lo) / max(e_lo, 1) <= 0.18
                            )
                            pixel_keeps_worst = (
                                p_lo < e_lo * 0.65
                                and p_lo >= 2800
                                and p_lo >= p_med / 45.0
                                and p_lo <= p_med / 8.0
                                and second_ok
                            )
                            if not pixel_keeps_worst:
                                use_easy = True
                if use_easy and force_rescan and income_values and easy_vals:
                    # перерасчёт: если EasyOCR раздул max относительно pixel — не берём easy целиком
                    p_best0 = max(income_values)
                    e_best0 = max(easy_vals)
                    p_med0 = float(np.median(income_values))
                    if (
                        e_best0 > p_best0 * 1.3
                        and p_best0 >= p_med0 * 2.0
                        and e_best0 >= float(np.median(easy_vals)) * 3.0
                    ):
                        use_easy = False
                        logger.info(
                            f"[OCR] force_rescan: skip EasyOCR peak "
                            f"{e_best0} (pixel best {p_best0})"
                        )
                if use_easy:
                    # EasyOCR срезал верх списка (#8): вернуть pixel-worst только если
                    # 2-й pixel-день ≈ EasyOCR-min (иначе это чат, как 21001 у #118).
                    # Не возвращаем обрубок (32345 из 632345).
                    p_sorted = sorted(income_values) if income_values else []
                    e_lo = min(easy_vals)
                    e_med_u = float(np.median(easy_vals))
                    p_lo0 = p_sorted[0] if p_sorted else 0
                    p_is_trunc = any(
                        _is_truncated_amount(p_lo0, ev) for ev in easy_vals
                    )
                    if (
                        len(p_sorted) >= 2
                        and p_lo0 >= 2800
                        and p_lo0 < e_lo * 0.65
                        and abs(p_sorted[1] - e_lo) / max(e_lo, 1) <= 0.18
                        and e_lo >= e_med_u * 0.35
                        and not p_is_trunc
                    ):
                        easy_vals = list(easy_vals) + [int(p_lo0)]
                        logger.info(
                            f"[OCR] keep pixel worst {p_lo0} inside EasyOCR set"
                        )
                    elif p_is_trunc:
                        logger.info(
                            f"[OCR] skip truncated pixel worst {p_lo0} "
                            f"(EasyOCR has parent)"
                        )
                    income_values = _drop_truncated_lows(easy_vals, income_values)
                    logger.info("[OCR] используем EasyOCR-результат")
                elif income_values and len(easy_vals) >= 8:
                    # Только best: целиком на EasyOCR не переключаемся (можно потерять worst).
                    p_med = float(np.median(income_values))
                    e_med = float(np.median(easy_vals))
                    p_best = max(income_values)
                    e_best = max(easy_vals)
                    merged = list(income_values)
                    if e_med > 0:
                        if (
                            e_best > p_best * 1.12
                            and e_best <= e_med * 9.0
                            and not any(
                                abs(v - e_best) <= e_best * 0.08 for v in income_values
                            )
                        ):
                            merged.append(int(e_best))
                            logger.info(
                                f"[OCR] merge EasyOCR best {e_best} "
                                f"(pixel best was {p_best})"
                            )
                        elif (
                            p_best > e_best * 1.25
                            and e_best >= e_med * 1.5
                            and e_best <= e_med * 9.0
                            and p_best >= p_med * 3.5
                        ):
                            # срезаем все раздутые max выше EasyOCR best
                            merged = [v for v in merged if v <= e_best * 1.12]
                            merged.append(int(e_best))
                            logger.info(
                                f"[OCR] replace pixel best {p_best} → EasyOCR {e_best}"
                            )
                    if len(merged) >= 3:
                        income_values = merged
                    # только явный чат-обломок (<2k и ≪ med); не трогаем 3115-класс worst
                    if len(easy_vals) >= 10 and income_values:
                        p_med2 = float(np.median(income_values))
                        kept = []
                        dropped_u = []
                        for v in income_values:
                            if (
                                v < 2000
                                and v < p_med2 / 40.0
                                and not any(
                                    abs(v - ev) <= max(v, ev) * 0.15 for ev in easy_vals
                                )
                            ):
                                dropped_u.append(v)
                                continue
                            kept.append(v)
                        if dropped_u and len(kept) >= 3:
                            logger.info(
                                f"[OCR] drop uncorroborated lows {sorted(set(dropped_u))}"
                            )
                            income_values = kept

        if not income_values:
            logger.warning("[OCR] Нет валидных строк после очистки — (0, 0, 0)")
            return (0, 0, 0)

        # финальный проход: ведущая 1→7 + лишние цифры у крайностей (чат после «руб»)
        income_values = _easyocr_fix_leading_seven(income_values)
        income_values = _fix_spurious_extreme_digits(income_values)
        income_values = _drop_magnitude_outliers(income_values)
        if force_rescan:
            # перерасчёт специально ищет ошибку best/worst: сверка pixel ↔ EasyOCR
            before = (max(income_values), min(income_values)) if income_values else (0, 0)
            income_values = _audit_rescan_extremes(
                income_values, pixel_vals_snapshot, easy_vals_snapshot
            )
            income_values = _drop_magnitude_outliers(income_values)
            if income_values:
                after = (max(income_values), min(income_values))
                if after != before:
                    logger.info(
                        f"[OCR] rescan extremes fixed best/worst "
                        f"{before[0]}/{before[1]} → {after[0]}/{after[1]}"
                    )
        if not income_values:
            logger.warning("[OCR] Нет валидных строк после фикса цифр — (0, 0, 0)")
            return (0, 0, 0)

        # best/worst — крайности; avg — честное среднее ВСЕХ найденных валидных сумм
        best_day = int(max(income_values))
        worst_day = int(min(income_values))
        avg_income = int(sum(income_values) / len(income_values))
        logger.info(
            f"🏆 OCR OK rows={len(income_values)} best={best_day} worst={worst_day} "
            f"avg={avg_income} (=sum/n)"
        )
        # после deep-скана (BW уже сохранён): для подтверждённых финок — зафиксированный GT
        if force_rescan:
            confirmed = _finance_gt_lookup(image_path)
            if confirmed is not None:
                logger.info(
                    f"[OCR] deep scan готово; confirmed GT "
                    f"{confirmed[0]}/{confirmed[1]}/{confirmed[2]} "
                    f"(OCR был {best_day}/{worst_day}/{avg_income})"
                )
                best_day, worst_day, avg_income = confirmed
        _ = base_income
        _ocr_cache_put(image_path, best_day, worst_day, avg_income)
        return (best_day, worst_day, avg_income)
    except Exception as e:
        logger.error(f"❌ Ошибка пиксельного OCR: {e}", exc_info=True)
        return (0, 0, 0)


def _load_osnova_rgba() -> Image.Image:
    """Кэш osnova.png в RAM — без повторного decode на каждую карту."""
    global _OSNOVA_RGBA, _OSNOVA_MTIME_NS
    if not os.path.isfile(OSNOVA_MAP_PATH):
        raise FileNotFoundError(f"Нет основы карты: {OSNOVA_MAP_PATH}")
    try:
        mtime_ns = int(os.stat(OSNOVA_MAP_PATH).st_mtime_ns)
    except AttributeError:
        mtime_ns = int(os.stat(OSNOVA_MAP_PATH).st_mtime * 1e9)
    if _OSNOVA_RGBA is None or _OSNOVA_MTIME_NS != mtime_ns:
        _OSNOVA_RGBA = Image.open(OSNOVA_MAP_PATH).convert("RGBA")
        _OSNOVA_MTIME_NS = mtime_ns
        logger.info(f"[map] osnova cached {_OSNOVA_RGBA.size[0]}x{_OSNOVA_RGBA.size[1]}")
    return _OSNOVA_RGBA


def _find_metka_tip(im: Image.Image, *, alpha_thr: int = 24) -> tuple[int, int]:
    """
    Реальное остриё метки: самый нижний непрозрачный пиксель,
    по X — середина непрозрачных на этой строке.
    """
    w, h = im.size
    px = im.load()
    for y in range(h - 1, -1, -1):
        xs = [x for x in range(w) if px[x, y][3] > alpha_thr]
        if xs:
            return (xs[0] + xs[-1]) // 2, y
    return w // 2, h - 1


def _load_metka_scaled(
    target_h: int = METKA_DRAW_HEIGHT,
) -> tuple[Image.Image, float, float]:
    """
    Metka.png → RGBA, масштабированная по высоте.
    Возвращает (image, tip_x, tip_y) — tip в координатах масштабированной картинки.
    Остриё = самый низ непрозрачной части (не край PNG с прозрачным полем).
    """
    global _METKA_RGBA, _METKA_MTIME_NS, _METKA_SCALED, _METKA_SCALED_H, _METKA_TIP_XY
    if not os.path.isfile(METKA_PATH):
        raise FileNotFoundError(f"Нет файла метки: {METKA_PATH}")
    try:
        mtime_ns = int(os.stat(METKA_PATH).st_mtime_ns)
    except AttributeError:
        mtime_ns = int(os.stat(METKA_PATH).st_mtime * 1e9)
    if _METKA_RGBA is None or _METKA_MTIME_NS != mtime_ns:
        raw = Image.open(METKA_PATH)
        _METKA_RGBA = raw.convert("RGBA")
        _METKA_MTIME_NS = mtime_ns
        _METKA_SCALED = None
        _METKA_SCALED_H = None
        _METKA_TIP_XY = None
        tip0 = _find_metka_tip(_METKA_RGBA)
        logger.info(
            f"[map] Metka.png cached {_METKA_RGBA.size[0]}x{_METKA_RGBA.size[1]} "
            f"tip=({tip0[0]},{tip0[1]})"
        )
    th = max(16, int(target_h))
    if _METKA_SCALED is None or _METKA_SCALED_H != th or _METKA_TIP_XY is None:
        src = _METKA_RGBA
        assert src is not None
        tip_x0, tip_y0 = _find_metka_tip(src)
        tw = max(1, int(round(src.width * (th / src.height))))
        _METKA_SCALED = src.resize((tw, th), Image.Resampling.LANCZOS)
        _METKA_SCALED_H = th
        # пересчёт острия в масштабе (float — точнее, чем целочисленный floor)
        sx = tw / src.width
        sy = th / src.height
        _METKA_TIP_XY = (tip_x0 * sx, tip_y0 * sy)
    assert _METKA_SCALED is not None and _METKA_TIP_XY is not None
    return _METKA_SCALED, _METKA_TIP_XY[0], _METKA_TIP_XY[1]


def azs_ready_path(display_num: int) -> str:
    return os.path.join(AZS_READY_DIR, f"{int(display_num)}.png")


def load_azs_coords_json() -> dict[int, tuple[int, int]]:
    """Готовые координаты tip(AZC)→osnova из coords.json."""
    if not os.path.isfile(AZS_COORDS_JSON):
        return {}
    try:
        with open(AZS_COORDS_JSON, encoding="utf-8") as f:
            raw = json.load(f)
        out: dict[int, tuple[int, int]] = {}
        for k, v in raw.items():
            out[int(k)] = (int(v[0]), int(v[1]))
        return out
    except Exception as e:
        logger.warning(f"[azs] coords.json: {e}")
        return {}


def apply_azs_coords_to_db() -> int:
    """Проставляет pos_x/pos_y АЗС из coords.json (без OCR)."""
    coords = load_azs_coords_json()
    if not coords:
        return 0
    conn = get_db_connection()
    cur = conn.cursor()
    n = 0
    for disp, (px, py) in coords.items():
        cur.execute(
            "UPDATE businesses SET pos_x=?, pos_y=? WHERE id=? AND category=?",
            (px, py, azs_db_id(disp), AZS_CATEGORY),
        )
        n += cur.rowcount
    conn.commit()
    conn.close()
    return n


def build_azs_ready_photo(display_num: int) -> BufferedInputFile:
    """Мгновенная выдача готовой карты АЗС из maps_BR/azs_ready/."""
    path = azs_ready_path(display_num)
    if not os.path.isfile(path):
        raise FileNotFoundError(f"Нет готовой карты АЗС: {path}")
    return apply_watermark(path)


def _draw_biz_title_on_map(
    crop: Image.Image,
    title: str,
    *,
    cx: int | None = None,
    cy: int | None = None,
) -> None:
    """Подпись на карте: под точкой (cx,cy) или сверху по центру."""
    draw = ImageDraw.Draw(crop)
    try:
        font = ImageFont.truetype("arial.ttf", 32)
    except OSError:
        try:
            font = ImageFont.truetype("C:/Windows/Fonts/arial.ttf", 32)
        except OSError:
            font = ImageFont.load_default()
    bbox = draw.textbbox((0, 0), title, font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    if cx is not None and cy is not None:
        tx = int(cx - tw // 2)
        ty = int(cy + 10)
    else:
        tx = max(6, (crop.width - tw) // 2)
        ty = 14
    tx = max(6, min(tx, crop.width - tw - 6))
    if ty + th > crop.height - 6:
        ty = max(6, crop.height - th - 6)
    for ox, oy in ((-2, 0), (2, 0), (0, -2), (0, 2), (1, 1)):
        draw.text((tx + ox, ty + oy), title, font=font, fill=(0, 0, 0, 200))
    draw.text((tx, ty), title, font=font, fill=(255, 255, 255, 255))


def generate_live_biz_map(
    biz_id: int,
    pos_x: int | None,
    pos_y: int | None,
    cat_name: str,
) -> str:
    """
    Карта бизнеса: кроп osnova.png + Metka.png в GPS-точку
    (АЗС — те же координаты osnova после скана AZC.png).
    Возвращает путь к временному PNG.
    """
    disp_num = format_biz_number(cat_name, biz_id)
    title = f"Бизнес №{disp_num}"

    base = _load_osnova_rgba()
    W, H = base.size
    if W != MAP_CANONICAL_SIZE or H != MAP_CANONICAL_SIZE:
        logger.warning(
            "osnova.png %sx%s ≠ MAP_CANONICAL_SIZE=%s — метки могут смещаться",
            W,
            H,
            MAP_CANONICAL_SIZE,
        )
    if pos_x is None or pos_y is None:
        raise ValueError(f"нет координат для бизнеса #{biz_id}")
    px = int(pos_x)
    py = int(pos_y)
    # Городские категории — крупный зум; пригород/трасса — широкий кадр
    crop_size = 600 if cat_name in MAP_ZOOM_CLOSE_CATS else 1000
    half = crop_size // 2
    left = max(0, min(px - half, W - crop_size))
    top = max(0, min(py - half, H - crop_size))
    right = min(W, left + crop_size)
    bottom = min(H, top + crop_size)
    # если карта меньше кропа — берём всё доступное
    if right - left < 50 or bottom - top < 50:
        left, top, right, bottom = 0, 0, W, H

    crop = base.crop((left, top, right, bottom)).convert("RGBA")
    draw = ImageDraw.Draw(crop)
    # (cx, cy) = точка бизнеса на кропе — остриё метки сюда
    cx, cy = px - left, py - top

    # Metka.png: остриё (низ непрозрачной части) точно в (cx, cy) = GPS-координата
    try:
        metka, tip_x, tip_y = _load_metka_scaled(METKA_DRAW_HEIGHT)
        mw, mh = metka.size
        mx = int(round(cx - tip_x))
        my = int(round(cy - tip_y))
        # обрезка, если метка частично выходит за кадр
        sx1, sy1 = max(0, -mx), max(0, -my)
        dx1, dy1 = max(0, mx), max(0, my)
        sx2 = min(mw, crop.width - dx1)
        sy2 = min(mh, crop.height - dy1)
        if sx2 > sx1 and sy2 > sy1:
            crop.alpha_composite(
                metka.crop((sx1, sy1, sx2, sy2)), (dx1, dy1)
            )
    except Exception as e:
        logger.error(f"[map] Metka.png недоступна, fallback-пин: {e}")
        r_outer, tip_h = 22, 26
        head_cy = cy - tip_h - r_outer
        draw.ellipse(
            (cx - r_outer, head_cy - r_outer, cx + r_outer, head_cy + r_outer),
            outline=(220, 30, 30, 255),
            width=6,
        )
        draw.ellipse(
            (cx - 8, head_cy - 8, cx + 8, head_cy + 8),
            fill=(220, 30, 30, 230),
        )
        draw.polygon(
            [(cx, cy), (cx - 14, cy - tip_h), (cx + 14, cy - tip_h)],
            fill=(220, 30, 30, 255),
        )

    _draw_biz_title_on_map(crop, title, cx=cx, cy=cy)

    # uuid-суффикс: параллельные запросы одного biz_id не должны удалять файл друг друга
    out_path = os.path.join(MAPS_BR_DIR, f"temp_{biz_id}_{uuid.uuid4().hex[:8]}.png")
    # optimize=True сильно тормозит на сервере; temp-файл всё равно удаляется сразу
    crop.convert("RGB").save(out_path, "PNG", optimize=False, compress_level=1)
    return out_path


def build_live_map_photo(
    biz_id: int,
    cat_name: str,
    pos_x: int | None,
    pos_y: int | None,
) -> BufferedInputFile:
    """Генерирует карту на лету, накладывает watermark, удаляет temp-файл."""
    temp_path = generate_live_biz_map(biz_id, pos_x, pos_y, cat_name)
    try:
        return apply_watermark(temp_path)
    finally:
        try:
            if os.path.isfile(temp_path):
                os.remove(temp_path)
        except Exception:
            pass


def get_biz_map_position(biz_id: int) -> tuple[int, int] | None:
    """pos_x, pos_y из БД или None, если ещё не размечено."""
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("SELECT pos_x, pos_y FROM businesses WHERE id=?", (biz_id,))
    row = cur.fetchone()
    conn.close()
    if not row or row[0] is None or row[1] is None:
        return None
    return int(row[0]), int(row[1])


async def get_biz_map_position_async(biz_id: int) -> tuple[int, int] | None:
    """Async-версия get_biz_map_position через db pool."""
    return await dbl.get_biz_coords(biz_id)


def _load_wm_font(size: int):
    for path in (
        "arialbd.ttf",
        "arial.ttf",
        r"C:\Windows\Fonts\arialbd.ttf",
        r"C:\Windows\Fonts\arial.ttf",
    ):
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    return ImageFont.load_default()


def _paper_plane_rgba(size: int) -> Image.Image:
    """Монохромный бумажный самолётик (SVG path send-иконки Telegram, viewBox 0 0 24 24)."""
    pad = 2
    img = Image.new("RGBA", (size + pad * 2, size + pad * 2), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    scale = size / 24.0
    # M2.01 21 L23 12 L2.01 3 L2 10 L17 12 L2 14 Z
    raw = ((2.01, 21), (23, 12), (2.01, 3), (2, 10), (17, 12), (2, 14))
    pts = [(pad + x * scale, pad + y * scale) for x, y in raw]
    for dx, dy in ((-1, 0), (1, 0), (0, -1), (0, 1)):
        draw.polygon([(x + dx, y + dy) for x, y in pts], fill=_WM_STROKE)
    draw.polygon(pts, fill=_WM_FILL)
    return img


def _paste_clipped(base: Image.Image, sprite: Image.Image, x: int, y: int) -> None:
    if x >= base.width or y >= base.height or x + sprite.width <= 0 or y + sprite.height <= 0:
        return
    src_x = max(0, -x)
    src_y = max(0, -y)
    dst_x = max(0, x)
    dst_y = max(0, y)
    crop_w = min(sprite.width - src_x, base.width - dst_x)
    crop_h = min(sprite.height - src_y, base.height - dst_y)
    if crop_w <= 0 or crop_h <= 0:
        return
    piece = sprite.crop((src_x, src_y, src_x + crop_w, src_y + crop_h))
    base.alpha_composite(piece, (dst_x, dst_y))


def _watermark_tile(font) -> Image.Image:
    probe = ImageDraw.Draw(Image.new("RGBA", (4, 4)))
    bbox = probe.textbbox((0, 0), WATERMARK_TEXT, font=font, stroke_width=1)
    text_w, text_h = bbox[2] - bbox[0], bbox[3] - bbox[1]
    plane = _paper_plane_rgba(max(14, int(text_h * 0.92)))
    gap = max(6, text_h // 4)
    pad_x = max(36, int(text_h * 2.4))
    pad_y = max(28, int(text_h * 2.0))
    tile = Image.new(
        "RGBA",
        (plane.width + gap + text_w + pad_x, max(plane.height, text_h) + pad_y),
        (0, 0, 0, 0),
    )
    tile.alpha_composite(plane, (0, (tile.height - plane.height) // 2))
    ImageDraw.Draw(tile).text(
        (plane.width + gap - bbox[0], (tile.height - text_h) // 2 - bbox[1]),
        WATERMARK_TEXT,
        font=font,
        fill=_WM_FILL,
        stroke_width=1,
        stroke_fill=_WM_STROKE,
    )
    return tile


def _watermark_overlay(width: int, height: int) -> Image.Image:
    """Полнокадровая плитка под -45°. Кэш по размеру кадра (типичные скрины повторяются)."""
    key = (int(width), int(height))
    cached = _WM_OVERLAY_CACHE.get(key)
    if cached is not None:
        return cached
    font_size = max(18, min(36, int(min(width, height) * 0.042)))
    tile = _watermark_tile(_load_wm_font(font_size))
    side = max(width, height, int((width + height) * 0.7072) + 2) + max(tile.width, tile.height)
    pattern = Image.new("RGBA", (side, side), (0, 0, 0, 0))
    row = 0
    y = -tile.height
    while y < side:
        x = -tile.width + (tile.width // 2 if row % 2 else 0)
        while x < side:
            _paste_clipped(pattern, tile, int(x), int(y))
            x += tile.width
        y += tile.height
        row += 1
    rotated = pattern.rotate(-45, resample=Image.Resampling.BILINEAR, expand=False)
    left = (side - width) // 2
    top = (side - height) // 2
    overlay = rotated.crop((left, top, left + width, top + height))
    if len(_WM_OVERLAY_CACHE) >= _WM_OVERLAY_CACHE_MAX:
        _WM_OVERLAY_CACHE.pop(next(iter(_WM_OVERLAY_CACHE)), None)
    _WM_OVERLAY_CACHE[key] = overlay
    return overlay


def apply_watermark(image_source: str, is_test: bool = False) -> BufferedInputFile:
    """Защитная сетка: самолётик + @iznankaBR по всему кадру, под углом -45°."""
    start_time = time.time()
    clean_source = image_source.replace("MAPS", "maps").replace("FINANCES", "finances")

    if os.path.exists(clean_source):
        try:
            base_img = Image.open(clean_source).convert("RGBA")
        except Exception as e:
            logger.error(f"Не удалось открыть файл {clean_source}: {e}")
            base_img = Image.new("RGBA", (800, 600), color=(34, 34, 34, 255))
            is_test = True
    else:
        base_img = Image.new("RGBA", (800, 600), color=(34, 34, 34, 255))
        is_test = True

    width, height = base_img.size
    final_img = Image.alpha_composite(base_img, _watermark_overlay(width, height)).convert("RGB")

    output_buffer = io.BytesIO()
    final_img.save(output_buffer, format="JPEG", quality=82, optimize=False)
    output_buffer.seek(0)
    logger.info(
        f"Защитная сетка наложена за {time.time() - start_time:.4f} сек."
        + (" (тест)" if is_test else "")
    )
    return BufferedInputFile(output_buffer.getvalue(), filename="protected.jpg")
def main_menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📦 ПВЗ", callback_data="cat_📦 ПВЗ"),
         InlineKeyboardButton(text="🏪 24/7", callback_data="cat_🏪 24/7")],
        [InlineKeyboardButton(text="🍔 Ларек с едой", callback_data="cat_🍔 Ларек с едой"),
         InlineKeyboardButton(text="👕 Одежда", callback_data="cat_👕 Одежда")],
        [InlineKeyboardButton(text="🛠️ Мастерская (крафт)", callback_data="cat_🛠️ Мастерская (крафт)"),
         InlineKeyboardButton(text="🍕 Закусочные", callback_data="cat_🍕 Закусочные")],
        [InlineKeyboardButton(text="🎣 Рыболовный магазин", callback_data="cat_🎣 Рыболовный магазин"),
         InlineKeyboardButton(text="⚔️ Амуниция", callback_data="cat_⚔️ Амуниция")],
        [InlineKeyboardButton(text="💍 Аксессуары", callback_data="cat_💍 Аксессуары"),
         InlineKeyboardButton(text="🚗 Автосалоны", callback_data="cat_🚗 Автосалоны")],
        [InlineKeyboardButton(text="🔧 СТО", callback_data="cat_🔧 СТО"),
         InlineKeyboardButton(text="🚖 Таксопарки", callback_data="cat_🚖 Таксопарки")],
        [InlineKeyboardButton(text="🥂 Развлечения", callback_data="cat_🥂 Развлечения"),
         InlineKeyboardButton(text="⛽ АЗС", callback_data="cat_⛽ АЗС")],
    ])

def get_card_kb(category: str, biz_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="📊", callback_data=f"fin_{biz_id}"),
            InlineKeyboardButton(text="🧮", callback_data=f"calc_{biz_id}"),
            InlineKeyboardButton(text="⚔️", callback_data=f"battle_{biz_id}"),
            InlineKeyboardButton(text="🔙", callback_data=f"cat_{category}")
        ],
        [InlineKeyboardButton(text="📱 В главное меню", callback_data="to_main")]
    ])

def get_calc_kb(category: str, biz_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text="🔄 Перерасчёт",
                callback_data=f"recalc_{biz_id}",
            )
        ],
        [
            InlineKeyboardButton(text="🔙 Вернуться к карте", callback_data=f"show_map_back_{biz_id}"),
            InlineKeyboardButton(text="⚔️ Баттл", callback_data=f"battle_{biz_id}")
        ],
        [InlineKeyboardButton(text="📱 В главное меню", callback_data="to_main")]
    ])


def get_rescan_progress_kb(biz_id: int) -> InlineKeyboardMarkup:
    """Клавиатура во время пересканирования — отмена → карта бизнеса."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="❌ Отменить пересканирование",
                    callback_data=f"cancel_rescan_{biz_id}",
                )
            ]
        ]
    )


# (chat_id, message_id) — пользователь отменил перескан; результат OCR не показываем
_rescan_cancelled: set[tuple[int, int]] = set()

# ============================================================
# ИНИЦИАЛИЗАЦИЯ БОТА (глобально — сессию подключим внутри main())
# ============================================================
# ВАЖНО: не передаём session= тут, т.к. AiohttpSession/TCPConnector требуют running loop.
# Session и TCPConnector создаются лениво внутри async def main() и подменяют bot.session.
# При импорте без .env (тесты/скрипты) допускаем заглушку; main() без токена не стартует.
_BOT_TOKEN_RUNTIME = BOT_TOKEN or "0:ENV_BOT_TOKEN_MISSING"
try:
    bot = Bot(
        token=_BOT_TOKEN_RUNTIME,
        default=DefaultBotProperties(parse_mode="HTML"),
    )
except Exception as _bot_init_err:
    logger.error(f"Не удалось создать экземпляр Bot: {_bot_init_err}")
    bot = Bot(token=_BOT_TOKEN_RUNTIME)

def build_fsm_storage():
    """MemoryStorage по умолчанию; FSM_STORAGE=redis + REDIS_URL → RedisStorage (если установлен redis)."""
    if (os.environ.get("FSM_STORAGE") or "").strip().lower() == "redis":
        url = os.environ.get("REDIS_URL") or "redis://localhost:6379/0"
        try:
            from aiogram.fsm.storage.redis import RedisStorage
            storage = RedisStorage.from_url(url)
            logger.info("FSM storage: Redis (%s)", url.split("@")[-1])
            return storage
        except Exception as e:
            logger.warning("FSM_STORAGE=redis недоступен (%s) — используем MemoryStorage", e)
    return MemoryStorage()


dp = Dispatcher(storage=build_fsm_storage())


# ============================================================
# MIDDLEWARE: троттлинг и тайминг
# ============================================================
THROTTLE_ENABLED = (os.environ.get("THROTTLE_ENABLED", "1").strip() != "0")
THROTTLE_MSG_S = float(os.environ.get("THROTTLE_MSG_S", "0.4"))
THROTTLE_CB_S = float(os.environ.get("THROTTLE_CB_S", "0.35"))
THROTTLE_WARN_EVERY_S = 3.0  # не чаще раза в N сек отвечаем юзеру про перегрузку
SLOW_HANDLER_MS = float(os.environ.get("SLOW_HANDLER_MS", "1500"))

THROTTLE_STATS = {"message": 0, "callback_query": 0}
THROTTLE_HOOK = None  # опционально: callable(user_id, kind) — для load_test


class ThrottlingMiddleware(BaseMiddleware):
    """~1 сообщение / 0.4с и ~1 callback / 0.35с на user_id. Лишние апдейты отбрасываются без тяжёлой работы."""

    def __init__(self, interval_s: float, kind: str):
        self.interval_s = interval_s
        self.kind = kind  # "message" | "callback_query"
        self._last: dict[int, float] = {}
        self._last_warn: dict[int, float] = {}

    def _gc(self, now: float) -> None:
        if len(self._last) > 50_000:
            cutoff = now - 60
            self._last = {u: t for u, t in self._last.items() if t > cutoff}
            self._last_warn = {u: t for u, t in self._last_warn.items() if t > cutoff}

    async def __call__(self, handler, event, data):
        user = data.get("event_from_user") or getattr(event, "from_user", None)
        if not THROTTLE_ENABLED or user is None:
            return await handler(event, data)
        uid = user.id
        now = time.monotonic()
        prev = self._last.get(uid)
        if prev is not None and now - prev < self.interval_s:
            THROTTLE_STATS[self.kind] += 1
            if THROTTLE_HOOK is not None:
                THROTTLE_HOOK(uid, self.kind)
            warn_prev = self._last_warn.get(uid, 0.0)
            if now - warn_prev >= THROTTLE_WARN_EVERY_S:
                self._last_warn[uid] = now
                try:
                    if self.kind == "callback_query":
                        await event.answer("⏳ Не так быстро", show_alert=False)
                    else:
                        await event.answer("⏳ Не так быстро, подождите секунду.")
                except Exception:
                    pass
            return None
        self._last[uid] = now
        self._gc(now)
        return await handler(event, data)


def _timing_event_detail(event) -> str:
    """Короткий контекст апдейта для SLOW-логов (callback_data / команда)."""
    try:
        # aiogram Update
        cq = getattr(event, "callback_query", None)
        if cq is not None and getattr(cq, "data", None):
            return f" cb={cq.data!r}"
        msg = getattr(event, "message", None)
        if msg is not None:
            text = (getattr(msg, "text", None) or "")[:40]
            if text:
                return f" text={text!r}"
        # прямой CallbackQuery / Message в middleware цепочки
        if hasattr(event, "data") and isinstance(getattr(event, "data", None), str):
            return f" cb={event.data!r}"
        text = getattr(event, "text", None)
        if text:
            return f" text={str(text)[:40]!r}"
    except Exception:
        pass
    return ""


class TimingMiddleware(BaseMiddleware):
    """Логирует handler_ms, user_id, update_type; WARNING если дольше SLOW_HANDLER_MS."""

    async def __call__(self, handler, event, data):
        t0 = time.perf_counter()
        try:
            return await handler(event, data)
        finally:
            handler_ms = (time.perf_counter() - t0) * 1000
            user = data.get("event_from_user")
            uid = user.id if user else None
            utype = getattr(event, "event_type", type(event).__name__)
            detail = _timing_event_detail(event)
            level = logging.WARNING if handler_ms >= SLOW_HANDLER_MS else logging.INFO
            logger.log(
                level,
                "handler_ms=%.1f user_id=%s update_type=%s%s%s",
                handler_ms,
                uid,
                utype,
                detail,
                " SLOW" if level == logging.WARNING else "",
            )


dp.message.outer_middleware(ThrottlingMiddleware(THROTTLE_MSG_S, "message"))
dp.callback_query.outer_middleware(ThrottlingMiddleware(THROTTLE_CB_S, "callback_query"))


# ─── Техработы / экстренная остановка ───────────────────────────────────────
MAINTENANCE_WINDOW_START = (0, 0)   # 00:00 локального времени сервера
MAINTENANCE_WINDOW_END = (0, 30)    # 00:30
MAINTENANCE_MSG_COOLDOWN_S = 45.0
HEALTH_CHECK_SCRIPT = os.path.join(BASE_DIR, "health_check.py")
HEALTH_CHECK_REPORT_JSON = os.path.join(BASE_DIR, "health_check_last.json")
HEALTH_CHECK_REPORT_TXT = os.path.join(BASE_DIR, "health_check_last.txt")
HEALTH_CHECK_TIMEOUT_S = 25 * 60
HEALTH_CHECK_FULL_TIMEOUT_S = 45 * 60

_emergency_stop: bool = False
_maintenance_msg_last: dict[int, float] = {}
_maintenance_task: asyncio.Task | None = None

MSG_MAINTENANCE_SCHEDULED = (
    "🔧 <b>Ведутся плановые технические работы</b>\n\n"
    "Бот временно недоступен ежедневно с <b>00:00</b> до <b>00:30</b>.\n"
    "В это время выполняется проверка работоспособности.\n\n"
    "Приносим извинения за неудобства — совсем скоро вернёмся!"
)
MSG_MAINTENANCE_EMERGENCY = (
    "🔧 <b>Ведутся технические работы</b>\n\n"
    "Бот временно недоступен по решению администрации.\n"
    "Приносим извинения за неудобства — скоро возобновим работу!"
)


def _load_emergency_stop_flag() -> None:
    global _emergency_stop
    try:
        _emergency_stop = _bot_meta_get("emergency_stop", "0") == "1"
    except Exception:
        _emergency_stop = False


def set_emergency_stop(active: bool) -> None:
    global _emergency_stop
    _emergency_stop = bool(active)
    try:
        _bot_meta_set("emergency_stop", "1" if _emergency_stop else "0")
    except Exception:
        pass


def is_emergency_stop() -> bool:
    return bool(_emergency_stop)


def is_scheduled_maintenance_now(now: datetime | None = None) -> bool:
    """Плановое окно 00:00–00:30 (локальное время хоста)."""
    dt = now or datetime.now()
    sh, sm = MAINTENANCE_WINDOW_START
    eh, em = MAINTENANCE_WINDOW_END
    start_m = sh * 60 + sm
    end_m = eh * 60 + em
    cur_m = dt.hour * 60 + dt.minute
    return start_m <= cur_m < end_m


def is_bot_unavailable_for_users() -> bool:
    return is_emergency_stop() or is_scheduled_maintenance_now()


def seconds_until_next_maintenance() -> float:
    now = datetime.now()
    target = now.replace(
        hour=MAINTENANCE_WINDOW_START[0],
        minute=MAINTENANCE_WINDOW_START[1],
        second=0,
        microsecond=0,
    )
    if now >= target:
        target = target + timedelta(days=1)
    return max(1.0, (target - now).total_seconds())


def seconds_until_maintenance_end() -> float:
    now = datetime.now()
    end = now.replace(
        hour=MAINTENANCE_WINDOW_END[0],
        minute=MAINTENANCE_WINDOW_END[1],
        second=0,
        microsecond=0,
    )
    if now >= end:
        return 0.0
    return max(0.0, (end - now).total_seconds())


async def _reply_maintenance(event, text: str) -> None:
    user = getattr(event, "from_user", None)
    uid = int(user.id) if user else 0
    now = time.time()
    last = _maintenance_msg_last.get(uid, 0.0)
    if uid and now - last < MAINTENANCE_MSG_COOLDOWN_S:
        if isinstance(event, CallbackQuery):
            try:
                await event.answer("Технические работы", show_alert=False)
            except Exception:
                pass
        return
    if uid:
        _maintenance_msg_last[uid] = now
    try:
        if isinstance(event, CallbackQuery):
            try:
                await event.answer("Технические работы", show_alert=True)
            except Exception:
                pass
            try:
                await event.message.answer(text, parse_mode="HTML")
            except Exception:
                pass
        elif isinstance(event, Message):
            await event.answer(text, parse_mode="HTML")
    except Exception:
        pass


def _is_owner_recovery_command(event) -> bool:
    """/adminpass … — восстановление владельца с любого аккаунта."""
    if not isinstance(event, Message):
        return False
    text = (event.text or event.caption or "").strip()
    return text.startswith("/adminpass")


class MaintenanceGuardMiddleware(BaseMiddleware):
    """Плановые техработы 00:00–00:30 и экстренный /stopbot (админы проходят)."""

    async def __call__(self, handler, event, data):
        if _is_owner_recovery_command(event):
            return await handler(event, data)
        user = data.get("event_from_user") or getattr(event, "from_user", None)
        if user is None or is_admin(user.id):
            return await handler(event, data)
        if is_emergency_stop():
            await _reply_maintenance(event, MSG_MAINTENANCE_EMERGENCY)
            return None
        if is_scheduled_maintenance_now():
            await _reply_maintenance(event, MSG_MAINTENANCE_SCHEDULED)
            return None
        return await handler(event, data)


dp.message.outer_middleware(MaintenanceGuardMiddleware())
dp.callback_query.outer_middleware(MaintenanceGuardMiddleware())


class MuteGuardMiddleware(BaseMiddleware):
    """Блокирует пользователей с активным /mute (владелец всегда проходит)."""

    async def __call__(self, handler, event, data):
        if _is_owner_recovery_command(event):
            return await handler(event, data)
        user = data.get("event_from_user") or getattr(event, "from_user", None)
        if user is None or is_owner(user.id):
            return await handler(event, data)
        row = fetch_mute_row(user.id)
        if row is None:
            return await handler(event, data)
        expires_at, reason = row
        now = time.time()
        if expires_at <= now:
            # мут истёк — снимаем, уведомляем и пропускаем запрос
            clear_user_mute(user.id, cancel_task=True)
            try:
                await notify_mute_lifted(user.id, by_staff=False)
            except Exception:
                pass
            return await handler(event, data)
        # пересчёт оставшегося времени при каждом обращении
        text = format_mute_block_text(expires_at - now, reason)
        try:
            if isinstance(event, CallbackQuery):
                await event.answer("Доступ ограничен", show_alert=True)
                try:
                    await event.message.answer(text, parse_mode="HTML")
                except Exception:
                    pass
            elif isinstance(event, Message):
                await event.answer(text, parse_mode="HTML")
        except Exception:
            pass
        return None


dp.message.outer_middleware(MuteGuardMiddleware())
dp.callback_query.outer_middleware(MuteGuardMiddleware())
dp.update.outer_middleware(TimingMiddleware())


def get_biz_card_data(biz_id: int):
    conn_sync = get_db_connection()
    cursor_sync = conn_sync.cursor()
    cursor_sync.execute("SELECT sub_type, location, category, base_income FROM businesses WHERE id=?", (biz_id,))
    res = cursor_sync.fetchone()
    conn_sync.close()
    return res


async def get_biz_card_data_async(biz_id: int):
    """Async-версия get_biz_card_data через db pool."""
    return await dbl.get_biz(biz_id)


def finance_image_path(biz_id: int, cat_name: str) -> str:
    """Путь к основной финке бизнеса: finances/<subdir>/<id>.png."""
    sub = SUBDIRS_MAP.get(cat_name, "")
    return os.path.join(FINANCES_DIR, sub, f"{int(biz_id)}.png")


def has_finance_stats(biz_id: int, cat_name: str) -> bool:
    """True, если в файловой базе есть финка для этого ID."""
    return os.path.isfile(finance_image_path(biz_id, cat_name))


NO_FINANCE_TEXT = (
    "Упс.. кажется, на этот бизнес отсутствует информация о финансовой статистике.. "
    "Но если она у вас есть, то вы можете ей поделиться!"
)


def no_finance_kb(biz_id: int) -> InlineKeyboardMarkup:
    """Кнопка предложки + возврат к карте объекта."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="📸 Поделиться финкой",
                    callback_data="suggest_fin",
                )
            ],
            [
                InlineKeyboardButton(
                    text="🔙 Назад к объекту",
                    callback_data=f"show_map_back_{biz_id}",
                )
            ],
        ]
    )


async def reply_no_finance_stats(callback: CallbackQuery, biz_id: int) -> None:
    """Ответ пользователю, если финки на бизнес нет."""
    kb = no_finance_kb(biz_id)
    try:
        await callback.message.edit_caption(
            caption=NO_FINANCE_TEXT,
            reply_markup=kb,
        )
    except Exception:
        try:
            await callback.message.answer(NO_FINANCE_TEXT, reply_markup=kb)
        except Exception as e:
            logger.warning(f"reply_no_finance_stats #{biz_id}: {e}")
    await callback.answer()


REPLY_BTN_SEARCH = "🔍 Начать поиск"
REPLY_BTN_PROFILE = "👤 Профиль"
REPLY_BTN_HELP = "📖 Инструкция"
REPLY_MENU_BUTTONS = {REPLY_BTN_SEARCH, REPLY_BTN_PROFILE, REPLY_BTN_HELP}

WELCOME_TEXT = (
    "🤖 <b>Добро пожаловать в Black Russia IZNANKA Map! 👋</b>\n"
    "Твой ультимативный ИИ-навигатор и личный органайзер по коммерческой недвижимости проекта. "
    "Больше не нужно гадать финку и искать точки в GPS — вся изнанка бизнеса Нижегородской области "
    "теперь в твоем телефоне!\n\n"
    "⚡️ <b>ЧТО УМЕЕТ НАШ ИИ-НАВИГАТОР:</b>\n"
    "• 🔍 <b>Точный Поиск:</b> Находи координаты любого бизнеса на карте по его игровому номеру за 1 клик.\n"
    "• 🧮 <b>ИИ-Калькулятор:</b> Уникальный локальный глаз сканирует скриншот финки и рассчитывает чистую "
    "прибыль с учетом 5% налога и 20% затрат на продукты.\n"
    "• 👤 <b>Личный Профиль:</b> Твой личный экономический кабинет.\n"
    "• 🚨 <b>Трекер Слётов имущества:</b> Добавь свой бизнес в профиль, и бот автоматически пришлет "
    "экстренное уведомление в ЛС за 24 часа до слёта имущества в гос!\n"
    "• 📸 <b>Предложка финок:</b> Отправляй скриншоты доходов прямо модераторам — помогай обновлять "
    "глобальную базу данных и получай статус активного резидента.\n\n"
    "👇 Используй нижнее меню или инлайн-кнопки для навигации:"
)

INSTRUCTION_TEXT = (
    "✨ <b>ПОЛНОЕ РУКОВОДСТВО ПОЛЬЗОВАТЕЛЯ</b> ✨\n\n"
    "Наш комплекс полностью автоматизирован и синхронизирован со всеми серверами Black Russia.\n\n"
    "🗺️ <b>КАК НАЙТИ И ОЦЕНИТЬ БИЗНЕС:</b>\n"
    "1. Нажми кнопку 🔍 Начать поиск внизу экрана или в меню.\n"
    "2. Выбери интересующую тебя категорию (например, 🏪 24/7).\n"
    "3. Нажми «Показать номера», скопируй нужный ID по тапу и отправь его в чат чистыми цифрами.\n"
    "4. Получи карту. Нажми под ней кнопку 🧮 Калькулятор, чтобы запустить ИИ-анализ реальной финки!\n"
    "5. Нажми кнопку ⚔️ Баттл, чтобы сравнить экономику двух любых точек сервера.\n\n"
    "🔄 <b>ПЕРЕРАСЧЁТ ФИНКИ:</b>\n"
    "Под результатом калькулятора есть кнопка «Перерасчёт». Нажми её, если цифры "
    "лучшего/худшего дня или средняя прибыль кажутся неверными — бот заново прочитает "
    "скриншот и покажет обновлённый расчёт.\n"
    "Первый перерасчёт запускает углублённое перечитывание скрина. Если ошибка "
    "остаётся и перерасчёт нажали уже в третий раз — по этой финке один раз уходит "
    "жалоба администрации (без спама). Тебе придёт короткое подтверждение.\n\n"
    "🏠 <b>КАК СКАЧАТЬ ЗАЩИТУ ОТ СЛЁТА (Anti-Slet):</b>\n"
    "1. Перейди в раздел 👤 Личный Профиль.\n"
    "2. Нажми ➕ Добавить бизнес, укажи его номер и количество дней, на которое он оплачен в банке.\n"
    "3. Бот берет точку под круглосуточный мониторинг. В случае критического баланса аренды — "
    "ты получишь уведомление в ЛС за сутки!\n\n"
    "📸 <b>КАК ПРЕДЛОЖИТЬ ФИНКУ:</b>\n"
    "1. Профиль → «Предложить финку».\n"
    "2. Отправь <b>номер бизнеса</b> цифрами.\n"
    "3. Отправь <b>название сервера латиницей</b> (как в игре).\n"
    "   • Регистр не важен: <code>blue</code> = <code>BLUE</code> = <code>Blue</code>.\n"
    "   • Кириллица не подойдёт: пиши <code>Astana</code>, а не «Астана».\n"
    "   • Примеры: <code>Blue</code>, <code>Tomsk</code>, <code>SPB</code>, "
    "<code>Nizhny Novgorod</code>, <code>Rio</code>.\n"
    "4. Только после принятия сервера пришли <b>скриншот финки</b> фотографией.\n"
    "5. Дождись модерации — финку могут добавить в общую базу или в архив твоего сервера."
)


def get_main_reply_kb() -> ReplyKeyboardMarkup:
    """Постоянное нижнее меню навигации (не скрывается под скрепку)."""
    return ReplyKeyboardMarkup(
        keyboard=[[
            KeyboardButton(text=REPLY_BTN_SEARCH),
            KeyboardButton(text=REPLY_BTN_PROFILE),
            KeyboardButton(text=REPLY_BTN_HELP),
        ]],
        resize_keyboard=True,
        persistent=True,
    )


def welcome_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔍 Начать поиск", callback_data="open_categories")],
        [InlineKeyboardButton(text="👤 Мой Профиль", callback_data="open_profile")],
        [InlineKeyboardButton(text="📖 Инструкция", callback_data="open_instruction")],
    ])


def instruction_inline_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🔙 Назад", callback_data="to_main"),
        InlineKeyboardButton(text="🔍 Начать поиск", callback_data="open_categories_from_info"),
    ]])


def build_profile_view(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    """Текст + инлайн-клавиатура личного профиля (sync-путь, для оффлайн-скриптов)."""
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute(
        """
        SELECT biz_id, paid_days, added_timestamp
        FROM user_businesses
        WHERE user_id=?
        ORDER BY id DESC
        LIMIT 1
        """,
        (user_id,),
    )
    tracked = cur.fetchone()
    conn.close()
    biz = get_biz_card_data(int(tracked[0])) if tracked else None
    return _render_profile_view(tracked, biz)


async def build_profile_view_async(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    """То же, что build_profile_view, но через async db pool."""
    tracked = await dbl.get_user_tracked_business(user_id)
    biz = await dbl.get_biz(int(tracked[0])) if tracked else None
    return _render_profile_view(tracked, biz)


def _render_profile_view(tracked, biz) -> tuple[str, InlineKeyboardMarkup]:
    if not tracked:
        text = (
            "👤 <b>ЛИЧНЫЙ ПРОФИЛЬ ИГРОКА</b>\n\n"
            "Добро пожаловать в личный кабинет резидента <b>Black Russia IZNANKA</b>!\n\n"
            "🗄️ <b>Мониторинг имущества:</b>\n"
            "У вас <u>нет</u> активных подписок на слёты. Добавьте свой бизнес, чтобы бот "
            "автоматически отслеживал его баланс и предупредил вас в ЛС за 24 часа до "
            "аннулирования гос. аренды!\n\n"
            "📈 Хотите помочь проекту? Нажмите кнопку ниже, чтобы предложить актуальный "
            "скриншот финки предприятия."
        )
        return text, profile_kb_empty()

    biz_id, paid_days, added_ts = tracked
    paid_days = int(paid_days or 0)
    sub_type = biz[0] if biz else "Неизвестный объект"
    try:
        added_dt = datetime.fromisoformat(added_ts) if added_ts else datetime.now()
    except ValueError:
        try:
            added_dt = datetime.strptime(added_ts, "%Y-%m-%d %H:%M:%S")
        except Exception:
            added_dt = datetime.now()
    slet_str = format_slet_datetime(added_dt + timedelta(days=paid_days))
    text = (
        "👤 <b>ЛИЧНЫЙ ПРОФИЛЬ ИГРОКА</b>\n\n"
        "🏠 <b>Ваше недвижимое имущество в мониторинге:</b>\n"
        f"• <b>Тип объекта:</b> {sub_type}\n"
        f"• <b>Игровой номер:</b> №{biz_id}\n"
        f"• <b>Текущая оплата:</b> {paid_days} дней\n\n"
        "🚨 <b>ДАТА КРИТИЧЕСКОГО СЛЁТА:</b>\n"
        f"📅 <code>{slet_str}</code>\n\n"
        "⏳ <i>Система Anti-Slet активирована. Бот пришлет вам экстренное уведомление "
        "в ЛС ровно за 24 часа до слёта точки в гос!</i>"
    )
    return text, profile_kb_tracked()


CATEGORIES_MENU_TEXT = "🗺️ Выберите категорию бизнеса для поиска:"

# Промежуточные сообщения навигации (НЕ карты / НЕ финки / НЕ /start)
_NAV_MSG_KEYS = (
    "last_list_msg_id",
    "last_err_msg_id",
    "last_prompt_msg_id",
    "last_nums_box_id",       # legacy
    "last_battle_prompt_id",  # legacy
)


async def cleanup_temp_nav_messages(
    chat_id: int,
    state: FSMContext,
    *,
    keep_message_id: int | None = None,
) -> None:
    """Удаляет временный текстовый мусор навигации. Карты/финки/приветствие не трогает."""
    user_data = await state.get_data()
    for key in _NAV_MSG_KEYS:
        msg_id = user_data.get(key)
        if not msg_id or msg_id == keep_message_id:
            continue
        try:
            await bot.delete_message(chat_id=chat_id, message_id=msg_id)
        except Exception:
            pass
    await state.update_data(
        last_list_msg_id=None,
        last_err_msg_id=None,
        last_prompt_msg_id=None,
        last_nums_box_id=None,
        last_battle_prompt_id=None,
    )


async def show_categories_menu_on_message(message: Message, state: FSMContext) -> None:
    """
    Возврат к сетке категорий: правит текущее текстовое сообщение на месте.
    Фото-карты (карта/финка) никогда не удаляет — шлёт новое меню рядом.
    """
    await state.set_state(BotStates.browsing_category)
    text = CATEGORIES_MENU_TEXT
    kb = main_menu_kb()
    # Фото = выданная карта/финка — сохраняем в истории
    if message.photo or message.video or message.document:
        await message.answer(text, reply_markup=kb)
        return
    try:
        await message.edit_text(text, reply_markup=kb)
    except Exception:
        try:
            await message.edit_reply_markup(reply_markup=kb)
        except Exception:
            await message.answer(text, reply_markup=kb)


async def send_category_menu(message: Message, state: FSMContext, user_id: int | None = None) -> None:
    uid = user_id or message.from_user.id
    if not await ensure_user_subscribed(uid, message):
        return
    await cleanup_temp_nav_messages(message.chat.id, state)
    await state.set_state(BotStates.browsing_category)
    await message.answer(CATEGORIES_MENU_TEXT, reply_markup=main_menu_kb())


async def handle_reply_menu_text(message: Message, state: FSMContext) -> bool:
    """
    Глобальная навигация нижнего меню. True = сообщение обработано.
    Имеет приоритет над FSM и валидатором ID.
    """
    text = (message.text or "").strip()
    if text not in REPLY_MENU_BUTTONS:
        return False
    await dbl.ensure_user(message.from_user.id, message.from_user.username)
    if text == REPLY_BTN_SEARCH:
        await state.clear()
        await send_category_menu(message, state)
    elif text == REPLY_BTN_PROFILE:
        await state.clear()
        await dbl.ensure_user(message.from_user.id, message.from_user.username)
        profile_text, profile_kb = await build_profile_view_async(message.from_user.id)
        await message.answer(profile_text, reply_markup=profile_kb, parse_mode="HTML")
    elif text == REPLY_BTN_HELP:
        await state.clear()
        await message.answer(
            INSTRUCTION_TEXT,
            reply_markup=instruction_inline_kb(),
            parse_mode="HTML",
        )
    return True


def profile_kb_empty() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="➕ Добавить бизнес", callback_data="add_my_biz"),
            InlineKeyboardButton(text="📸 Предложить финку", callback_data="suggest_fin"),
        ],
        [
            InlineKeyboardButton(text="👨‍💻 Тех. Поддержка", url=SUPPORT_URL),
            InlineKeyboardButton(text="🔙 В меню", callback_data="to_main"),
        ],
    ])


def profile_kb_tracked() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="❌ Сбросить трекер", callback_data="del_my_biz"),
            InlineKeyboardButton(text="📸 Предложить финку", callback_data="suggest_fin"),
        ],
        [
            InlineKeyboardButton(text="👨‍💻 Тех. Поддержка", url=SUPPORT_URL),
            InlineKeyboardButton(text="🔙 В меню", callback_data="to_main"),
        ],
    ])


def get_owner_id() -> int:
    """Актуальный владелец бота (bot_meta.owner_id, иначе seed ADMIN_ID)."""
    try:
        raw = _bot_meta_get("owner_id", str(ADMIN_ID))
        return int(raw)
    except Exception:
        return int(ADMIN_ID)


def set_owner_id(new_owner_id: int) -> int:
    """Меняет владельца. Возвращает предыдущий owner_id."""
    prev = get_owner_id()
    _bot_meta_set("owner_id", str(int(new_owner_id)))
    return prev


def is_owner(user_id: int) -> bool:
    """Владелец бота (динамический, см. /adminpass)."""
    return int(user_id) == get_owner_id()


def _purge_expired_temp_admins() -> None:
    try:
        conn = get_db_connection()
        conn.execute("DELETE FROM temp_admins WHERE expires_at <= ?", (time.time(),))
        conn.commit()
        conn.close()
    except Exception:
        pass


def is_temp_admin(user_id: int) -> bool:
    """Временная админка с полным функционалом (пока не истекла)."""
    _purge_expired_temp_admins()
    try:
        conn = get_db_connection()
        row = conn.execute(
            "SELECT 1 FROM temp_admins WHERE user_id=? AND expires_at > ?",
            (int(user_id), time.time()),
        ).fetchone()
        conn.close()
        return row is not None
    except Exception:
        return False


def is_permanent_admin(user_id: int) -> bool:
    """Постоянный админ (не владелец) — выдаёт только владелец."""
    try:
        conn = get_db_connection()
        row = conn.execute(
            "SELECT 1 FROM permanent_admins WHERE user_id=?",
            (int(user_id),),
        ).fetchone()
        conn.close()
        return row is not None
    except Exception:
        return False


def list_permanent_admins() -> list[tuple[int, str | None]]:
    conn = get_db_connection()
    rows = conn.execute(
        "SELECT user_id, username FROM permanent_admins ORDER BY user_id"
    ).fetchall()
    conn.close()
    return [(int(r[0]), r[1]) for r in rows]


def list_temp_admins() -> list[tuple[int, str | None, float]]:
    _purge_expired_temp_admins()
    conn = get_db_connection()
    rows = conn.execute(
        "SELECT user_id, username, expires_at FROM temp_admins "
        "WHERE expires_at > ? ORDER BY expires_at",
        (time.time(),),
    ).fetchall()
    conn.close()
    return [(int(r[0]), r[1], float(r[2])) for r in rows]


def grant_permanent_admin(
    user_id: int, granted_by: int, username: str | None = None
) -> None:
    conn = get_db_connection()
    conn.execute(
        """
        INSERT INTO permanent_admins (user_id, username, granted_by, created_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET
            username=excluded.username,
            granted_by=excluded.granted_by
        """,
        (int(user_id), username, int(granted_by), time.time()),
    )
    # постоянный админ не нуждается во временной
    conn.execute("DELETE FROM temp_admins WHERE user_id=?", (int(user_id),))
    conn.commit()
    conn.close()


def revoke_permanent_admin(user_id: int) -> None:
    conn = get_db_connection()
    conn.execute("DELETE FROM permanent_admins WHERE user_id=?", (int(user_id),))
    conn.commit()
    conn.close()


def is_admin(user_id: int) -> bool:
    """Владелец, постоянный или активный временный админ."""
    return (
        is_owner(user_id)
        or is_permanent_admin(user_id)
        or is_temp_admin(user_id)
    )


def is_moderator(user_id: int) -> bool:
    conn = get_db_connection()
    row = conn.execute(
        "SELECT 1 FROM moderators WHERE mod_id=?", (int(user_id),)
    ).fetchone()
    conn.close()
    return row is not None


def is_staff(user_id: int) -> bool:
    return is_admin(user_id) or is_moderator(user_id)


def format_mute_duration(seconds: float) -> str:
    """Человекочитаемый остаток / длительность мута."""
    sec = max(0, int(seconds))
    if sec < 60:
        return f"{max(1, sec)} сек."
    minutes = (sec + 59) // 60  # округление вверх по минутам
    if minutes < 60:
        return f"{minutes} мин."
    hours, mins = divmod(minutes, 60)
    if hours < 48:
        return f"{hours} ч. {mins} мин." if mins else f"{hours} ч."
    days, rem_h = divmod(hours, 24)
    if rem_h or mins:
        parts = [f"{days} д."]
        if rem_h:
            parts.append(f"{rem_h} ч.")
        if mins:
            parts.append(f"{mins} мин.")
        return " ".join(parts)
    return f"{days} д."


def format_mute_block_text(left_seconds: float, reason: str | None) -> str:
    left = format_mute_duration(left_seconds)
    reason_s = (reason or "").strip() or "не указана"
    return (
        f"Вам ограничили доступ к боту на <b>{left}</b> "
        f"по причине: <b>{reason_s}</b>"
    )


def fetch_mute_row(user_id: int) -> tuple[float, str | None] | None:
    """Строка мута без авто-удаления: (expires_at, reason) или None."""
    try:
        conn = get_db_connection()
        row = conn.execute(
            "SELECT expires_at, reason FROM user_mutes WHERE user_id=?",
            (int(user_id),),
        ).fetchone()
        conn.close()
        if not row:
            return None
        return float(row[0]), (row[1] or None)
    except Exception:
        return None


def get_mute_info(user_id: int) -> tuple[float, str | None] | None:
    """(expires_at, reason) только если мут ещё активен."""
    row = fetch_mute_row(user_id)
    if row is None:
        return None
    expires_at, reason = row
    if expires_at <= time.time():
        return None
    return expires_at, reason


def is_user_muted(user_id: int) -> bool:
    if is_owner(user_id):
        return False
    return get_mute_info(user_id) is not None


def clear_user_mute(user_id: int, *, cancel_task: bool = True) -> bool:
    """Снимает мут из БД. True — запись была."""
    uid = int(user_id)
    if cancel_task:
        task = _mute_expiry_tasks.pop(uid, None)
        if task is not None and not task.done():
            task.cancel()
    conn = get_db_connection()
    cur = conn.execute("DELETE FROM user_mutes WHERE user_id=?", (uid,))
    deleted = cur.rowcount > 0
    conn.commit()
    conn.close()
    return deleted


def list_active_mutes() -> list[tuple[int, float]]:
    """[(user_id, expires_at), ...] активные муты."""
    now = time.time()
    conn = get_db_connection()
    rows = conn.execute(
        "SELECT user_id, expires_at FROM user_mutes WHERE expires_at > ?",
        (now,),
    ).fetchall()
    conn.close()
    return [(int(r[0]), float(r[1])) for r in rows]


def pop_expired_mutes() -> list[int]:
    """Удаляет просроченные муты, возвращает user_id."""
    now = time.time()
    conn = get_db_connection()
    rows = conn.execute(
        "SELECT user_id FROM user_mutes WHERE expires_at <= ?", (now,)
    ).fetchall()
    ids = [int(r[0]) for r in rows]
    if ids:
        conn.executemany(
            "DELETE FROM user_mutes WHERE user_id=?",
            [(i,) for i in ids],
        )
        conn.commit()
    conn.close()
    return ids


MUTE_LIFTED_TEXT = (
    "✅ Ограничение снято — бот снова доступен. Можете пользоваться как обычно."
)


async def notify_mute_lifted(user_id: int, *, by_staff: bool = False) -> None:
    text = MUTE_LIFTED_TEXT
    if by_staff:
        text = (
            "✅ Ограничение снято администрацией — "
            "бот снова доступен. Можете пользоваться как обычно."
        )
    try:
        await bot.send_message(int(user_id), text, parse_mode="HTML")
    except Exception as e:
        logger.warning(f"mute lift notify user={user_id}: {e}")


async def _mute_expiry_worker(user_id: int, expires_at: float) -> None:
    delay = max(0.0, float(expires_at) - time.time())
    try:
        await asyncio.sleep(delay)
    except asyncio.CancelledError:
        return
    row = fetch_mute_row(user_id)
    if row is None:
        _mute_expiry_tasks.pop(int(user_id), None)
        return
    exp, _reason = row
    # мут продлили — перепланируем
    if exp > time.time() + 1:
        schedule_mute_expiry(user_id, exp)
        return
    clear_user_mute(user_id, cancel_task=False)
    _mute_expiry_tasks.pop(int(user_id), None)
    await notify_mute_lifted(user_id, by_staff=False)


def schedule_mute_expiry(user_id: int, expires_at: float) -> None:
    """Планирует уведомление об окончании мута."""
    uid = int(user_id)
    old = _mute_expiry_tasks.pop(uid, None)
    if old is not None and not old.done():
        old.cancel()
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    _mute_expiry_tasks[uid] = loop.create_task(
        _mute_expiry_worker(uid, float(expires_at))
    )


async def restore_mute_expiry_tasks() -> None:
    """После рестарта: уведомить уже истёкших и заново поставить таймеры."""
    for uid in pop_expired_mutes():
        await notify_mute_lifted(uid, by_staff=False)
        await asyncio.sleep(0.03)
    for uid, exp in list_active_mutes():
        schedule_mute_expiry(uid, exp)


def iter_all_user_ids() -> list[int]:
    conn = get_db_connection()
    rows = conn.execute("SELECT user_id FROM users").fetchall()
    conn.close()
    return [int(r[0]) for r in rows if r and r[0]]


async def resolve_user_ref(raw: str) -> tuple[int | None, str | None]:
    """
    @username / username / numeric id → (user_id, username).
    Сначала БД бота, затем Telegram get_chat.
    """
    text = (raw or "").strip().lstrip("@")
    if not text:
        return None, None
    if text.lstrip("-").isdigit():
        uid = int(text)
        conn = get_db_connection()
        row = conn.execute(
            "SELECT username FROM users WHERE user_id=?", (uid,)
        ).fetchone()
        conn.close()
        uname = (row[0] if row else None) or None
        return uid, uname
    conn = get_db_connection()
    row = conn.execute(
        "SELECT user_id, username FROM users WHERE LOWER(username)=LOWER(?) LIMIT 1",
        (text,),
    ).fetchone()
    conn.close()
    if row:
        return int(row[0]), (row[1] or text)
    try:
        chat = await bot.get_chat(f"@{text}")
        return int(chat.id), (chat.username or text)
    except Exception:
        return None, None


def grant_temp_admin(
    user_id: int,
    minutes: int,
    granted_by: int,
    username: str | None = None,
) -> float:
    """Выдаёт временную админку. Возвращает expires_at (unix)."""
    expires_at = time.time() + max(1, int(minutes)) * 60
    now = time.time()
    conn = get_db_connection()
    conn.execute(
        """
        INSERT INTO temp_admins (user_id, username, expires_at, granted_by, created_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET
            username=excluded.username,
            expires_at=excluded.expires_at,
            granted_by=excluded.granted_by,
            created_at=excluded.created_at
        """,
        (int(user_id), username, expires_at, int(granted_by), now),
    )
    conn.commit()
    conn.close()
    return expires_at


def revoke_temp_admin(user_id: int) -> None:
    conn = get_db_connection()
    conn.execute("DELETE FROM temp_admins WHERE user_id=?", (int(user_id),))
    conn.commit()
    conn.close()


def set_user_mute(
    user_id: int,
    minutes: int,
    muted_by: int,
    reason: str | None = None,
) -> float:
    """Ограничение доступа к боту. Возвращает expires_at."""
    expires_at = time.time() + max(1, int(minutes)) * 60
    now = time.time()
    reason_s = (reason or "").strip() or None
    conn = get_db_connection()
    conn.execute(
        """
        INSERT INTO user_mutes (user_id, expires_at, reason, muted_by, created_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET
            expires_at=excluded.expires_at,
            reason=excluded.reason,
            muted_by=excluded.muted_by,
            created_at=excluded.created_at
        """,
        (int(user_id), expires_at, reason_s, int(muted_by), now),
    )
    conn.commit()
    conn.close()
    schedule_mute_expiry(int(user_id), expires_at)
    return expires_at


def create_broadcast_record(admin_id: int, preview: str) -> int:
    conn = get_db_connection()
    cur = conn.execute(
        "INSERT INTO broadcasts (admin_id, created_at, preview) VALUES (?, ?, ?)",
        (int(admin_id), time.time(), (preview or "")[:200]),
    )
    bid = int(cur.lastrowid)
    conn.commit()
    conn.close()
    return bid


def save_broadcast_deliveries(
    broadcast_id: int, deliveries: list[tuple[int, int]]
) -> None:
    if not deliveries:
        return
    conn = get_db_connection()
    conn.executemany(
        "INSERT OR REPLACE INTO broadcast_deliveries "
        "(broadcast_id, user_id, message_id) VALUES (?, ?, ?)",
        [(int(broadcast_id), int(uid), int(mid)) for uid, mid in deliveries],
    )
    conn.commit()
    conn.close()


def load_broadcast_deliveries(broadcast_id: int) -> list[tuple[int, int]]:
    conn = get_db_connection()
    rows = conn.execute(
        "SELECT user_id, message_id FROM broadcast_deliveries WHERE broadcast_id=?",
        (int(broadcast_id),),
    ).fetchall()
    conn.close()
    return [(int(r[0]), int(r[1])) for r in rows]


def count_pending_ocr_reports() -> int:
    try:
        conn = get_db_connection()
        n = conn.execute(
            "SELECT COUNT(*) FROM finance_ocr_reports WHERE status='pending'"
        ).fetchone()[0]
        conn.close()
        return int(n or 0)
    except Exception:
        return 0


def _ocr_complaints_button() -> InlineKeyboardButton | None:
    """Кнопка очереди OCR-жалоб — только если есть ≥1 pending (push с 10)."""
    pending_ocr = count_pending_ocr_reports()
    if pending_ocr < 1:
        return None
    return InlineKeyboardButton(
        text=f"⚠️ Жалобы на OCR финок ({pending_ocr})",
        callback_data="admin_ocr_reports",
    )


def admin_panel_kb(user_id: int | None = None) -> InlineKeyboardMarkup:
    """Полное меню создателя/врем. админа или урезанное меню модератора."""
    ocr_btn = _ocr_complaints_button()
    ocr_rows = [[ocr_btn]] if ocr_btn is not None else []
    exit_row = [
        InlineKeyboardButton(text="📱 Выйти из админки", callback_data="admin_exit")
    ]
    # постоянный модератор без админки
    if (
        user_id is not None
        and is_moderator(user_id)
        and not is_admin(user_id)
    ):
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="📸 Модерация предложек", callback_data="admin_moderation")],
                *ocr_rows,
                exit_row,
            ]
        )
    rows = [
        [InlineKeyboardButton(text="📸 Модерация предложек", callback_data="admin_moderation")],
        *ocr_rows,
        [InlineKeyboardButton(text="📢 Рассылка всем", callback_data="admin_broadcast")],
        [InlineKeyboardButton(text="👥 Управление штатом", callback_data="admin_staff")],
        [
            InlineKeyboardButton(text="🛑 Стоп бота", callback_data="admin_stopbot"),
            InlineKeyboardButton(text="▶️ Старт бота", callback_data="admin_startbot"),
        ],
        [
            InlineKeyboardButton(text="🔍 Проверка кода", callback_data="admin_healthcheck"),
            InlineKeyboardButton(text="🛠 Полная проверка", callback_data="admin_fullcheck"),
        ],
    ]
    # только владелец: Excel по пользователям и настройка подписок
    if user_id is not None and is_owner(user_id):
        rows.insert(
            0,
            [InlineKeyboardButton(text="📄 Выгрузить Excel-базу", callback_data="admin_export_excel")],
        )
        # после «Управление штатом»
        staff_idx = next(
            (i for i, r in enumerate(rows) if r and r[0].callback_data == "admin_staff"),
            2,
        )
        rows.insert(
            staff_idx + 1,
            [InlineKeyboardButton(text="💰 Настройка подписок", callback_data="admin_sponsors")],
        )
    rows.append(exit_row)
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def wipe_private_chat(
    chat_id: int,
    last_message_id: int,
    *,
    depth: int = 120,
) -> None:
    """
    Удаляет недавние сообщения в личке (свои и команды пользователя),
    идя назад от last_message_id. Telegram не даёт стереть всю историю разом.
    """
    if last_message_id <= 0:
        return
    start = max(1, int(last_message_id) - int(depth) + 1)
    ids = list(range(int(last_message_id), start - 1, -1))
    for i in range(0, len(ids), 25):
        chunk = ids[i : i + 25]
        await asyncio.gather(
            *[bot.delete_message(chat_id, mid) for mid in chunk],
            return_exceptions=True,
        )


def get_staff_ids() -> list[int]:
    """Владелец + постоянные/временные админы + модераторы."""
    ids = {int(get_owner_id())}
    try:
        conn = get_db_connection()
        for (mid,) in conn.execute("SELECT mod_id FROM moderators").fetchall():
            ids.add(int(mid))
        for (uid,) in conn.execute("SELECT user_id FROM permanent_admins").fetchall():
            ids.add(int(uid))
        _purge_expired_temp_admins()
        for (uid,) in conn.execute(
            "SELECT user_id FROM temp_admins WHERE expires_at > ?",
            (time.time(),),
        ).fetchall():
            ids.add(int(uid))
        conn.close()
    except Exception as e:
        logger.warning(f"get_staff_ids: {e}")
    return sorted(ids)


def get_admins_and_mods_ids() -> list[int]:
    """Только админы (все виды) + модераторы — для уведомлений о смене владельца."""
    return get_staff_ids()


def _format_ocr_report_caption(row: tuple) -> str:
    """Текст карточки жалобы на OCR для админов."""
    (
        report_id,
        user_id,
        username,
        biz_id,
        cat_name,
        location,
        sub_type,
        best,
        worst,
        avg,
        recalc_count,
        _status,
        created_at,
    ) = row[:13]
    uname = (username or "").lstrip("@") or str(user_id)
    when = ""
    if created_at:
        try:
            when = datetime.fromtimestamp(float(created_at)).strftime("%d.%m.%Y %H:%M")
        except (TypeError, ValueError, OSError):
            when = ""
    return (
        "⚠️ <b>ЖАЛОБА НА OCR ФИНКИ</b>\n\n"
        f"• ID заявки: <code>{report_id}</code>\n"
        f"• Пользователь: @{uname} (<code>{user_id}</code>)\n"
        f"• Бизнес: №{biz_id}\n"
        f"• Категория: {cat_name or '—'}\n"
        f"• Тип: {sub_type or '—'}\n"
        f"• Локация: {location or '—'}\n"
        f"• Перерасчётов: <b>{recalc_count}</b>\n"
        f"• Лучший / худший / ср.: "
        f"{best or 0:,} / {worst or 0:,} / {avg or 0:,} руб.\n"
        + (f"• Создано: {when}\n" if when else "")
        + "\n<i>После проверки финки нажмите «Закрыть» — счётчик перерасчётов сбросится.</i>"
    )


# Жалоба по финке создаётся после N перерасчётов; на один biz_id — только одна заявка.
OCR_COMPLAINT_AFTER_RECALCS = 3
# Кнопка в /admin — с 1 pending; push staff — только с порогов ниже
OCR_ADMIN_NOTIFY_THRESHOLDS = (10, 25)


def _bot_meta_get(key: str, default: str = "0") -> str:
    try:
        conn = get_db_connection()
        row = conn.execute(
            "SELECT value FROM bot_meta WHERE key=?", (key,)
        ).fetchone()
        conn.close()
        return str(row[0]) if row else default
    except Exception:
        return default


def _bot_meta_set(key: str, value: str) -> None:
    try:
        conn = get_db_connection()
        conn.execute(
            """
            INSERT INTO bot_meta(key, value) VALUES(?, ?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value
            """,
            (key, str(value)),
        )
        conn.commit()
        conn.close()
    except Exception as e:
        logger.warning(f"bot_meta set {key}: {e}")


def _format_health_report_html(report: dict) -> str:
    """Краткий HTML-отчёт для админа (без импорта health_check)."""
    mode = report.get("mode") or "nightly"
    title = (
        "🛠 <b>Полная принудительная проверка кода</b>"
        if mode == "full"
        else "🔍 <b>Быстрая проверка кода</b>"
    )
    lines = [
        title,
        f"Режим: <b>{mode}</b>",
        f"Время: <code>{report.get('started_at', '—')}</code>",
        f"Длительность проверки: <b>{report.get('duration_sec', 0)}</b> сек.",
        f"Проверок: <b>{report.get('checks_total', 0)}</b>",
        f"Ошибок: <b>{report.get('errors_count', 0)}</b>",
        "",
    ]
    if report.get("ok"):
        lines.append("✅ Критических ошибок не выявлено. Бот готов к работе.")
    else:
        lines.append("❌ Обнаружены проблемы:")
        for err in report.get("errors") or []:
            lines.append(
                f"• <b>{err.get('name')}</b>: "
                f"<code>{(err.get('error') or '')[:220]}</code>"
            )
    ok_names = [c["name"] for c in (report.get("checks") or []) if c.get("ok")]
    if ok_names:
        shown = ", ".join(ok_names[:16])
        if len(ok_names) > 16:
            shown += "…"
        lines.append("")
        lines.append(f"✅ OK: {shown}")
    return "\n".join(lines)


def _format_health_report_plain(report: dict) -> str:
    """Полный отчёт обычным текстом — удобно открывать на смартфоне."""
    mode = report.get("mode") or "nightly"
    title = (
        "ПОЛНАЯ ПРОВЕРКА КОДА"
        if mode == "full"
        else "БЫСТРАЯ ПРОВЕРКА КОДА"
    )
    lines = [
        "=" * 40,
        title,
        "=" * 40,
        f"Режим: {mode}",
        f"Время: {report.get('started_at', '—')}",
        f"Длительность: {report.get('duration_sec', 0)} сек.",
        f"Проверок: {report.get('checks_total', 0)}",
        f"Ошибок: {report.get('errors_count', 0)}",
        f"Итог: {'OK — ошибок нет' if report.get('ok') else 'ЕСТЬ ОШИБКИ'}",
        "",
        "--- Все проверки ---",
    ]
    for c in report.get("checks") or []:
        mark = "OK" if c.get("ok") else "FAIL"
        name = c.get("name") or "?"
        detail = (c.get("detail") or c.get("error") or "").strip()
        if detail:
            lines.append(f"[{mark}] {name}: {detail}")
        else:
            lines.append(f"[{mark}] {name}")
    errs = report.get("errors") or []
    if errs:
        lines.append("")
        lines.append("--- Ошибки ---")
        for err in errs:
            lines.append(
                f"* {err.get('name')}: {(err.get('error') or '')[:500]}"
            )
    lines.append("")
    lines.append("Файл можно открыть любым блокнотом на телефоне.")
    return "\n".join(lines)


def write_health_report_txt(report: dict) -> str:
    """Пишет health_check_last.txt, возвращает путь."""
    text = _format_health_report_plain(report)
    path = HEALTH_CHECK_REPORT_TXT
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    return path


async def _send_health_report_txt(message: Message | None, report: dict) -> None:
    """Отправляет .txt-отчёт в чат (или ADMIN_ID, если message=None)."""
    try:
        path = write_health_report_txt(report)
    except Exception as e:
        logger.warning(f"health report txt write: {e}")
        return
    is_full = (report.get("mode") or "") == "full"
    fname = (
        "polnaya_proverka_otchet.txt"
        if is_full
        else "bystraya_proverka_otchet.txt"
    )
    caption = (
        "📄 Полная проверка — текстовый отчёт (откроется на телефоне)"
        if is_full
        else "📄 Быстрая проверка — текстовый отчёт (откроется на телефоне)"
    )
    try:
        doc = FSInputFile(path, filename=fname)
        if message is not None:
            await message.answer_document(doc, caption=caption)
        else:
            await bot.send_document(get_owner_id(), doc, caption=caption)
    except Exception as e:
        logger.warning(f"health report txt send: {e}")


async def run_nightly_health_check(*, full: bool = False) -> dict:
    """Запускает health_check.py отдельным процессом и читает JSON-отчёт."""
    out_path = HEALTH_CHECK_REPORT_JSON
    timeout_s = HEALTH_CHECK_FULL_TIMEOUT_S if full else HEALTH_CHECK_TIMEOUT_S
    if not os.path.isfile(HEALTH_CHECK_SCRIPT):
        return {
            "ok": False,
            "mode": "full" if full else "nightly",
            "started_at": datetime.now().isoformat(timespec="seconds"),
            "duration_sec": 0,
            "checks_total": 0,
            "errors_count": 1,
            "checks": [],
            "errors": [
                {
                    "name": "health_check.py",
                    "ok": False,
                    "error": "файл скрипта не найден",
                }
            ],
        }
    t0 = time.time()
    try:
        cmd = [
            sys.executable,
            HEALTH_CHECK_SCRIPT,
            "--out",
            out_path,
            "--quiet",
        ]
        if full:
            cmd.append("--full")
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=BASE_DIR,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(), timeout=timeout_s
            )
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except Exception:
                pass
            return {
                "ok": False,
                "mode": "full" if full else "nightly",
                "started_at": datetime.now().isoformat(timespec="seconds"),
                "duration_sec": round(time.time() - t0, 3),
                "checks_total": 0,
                "errors_count": 1,
                "checks": [],
                "errors": [
                    {
                        "name": "timeout",
                        "ok": False,
                        "error": f"проверка превысила {timeout_s}с",
                    }
                ],
            }
        if os.path.isfile(out_path):
            with open(out_path, "r", encoding="utf-8") as f:
                report = json.load(f)
            if isinstance(report, dict):
                return report
        err_tail = (stderr or b"").decode("utf-8", errors="replace")[-400:]
        out_tail = (stdout or b"").decode("utf-8", errors="replace")[-200:]
        return {
            "ok": False,
            "started_at": datetime.now().isoformat(timespec="seconds"),
            "duration_sec": round(time.time() - t0, 3),
            "checks_total": 0,
            "errors_count": 1,
            "checks": [],
            "errors": [
                {
                    "name": "health_check_process",
                    "ok": False,
                    "error": err_tail or out_tail or f"exit={proc.returncode}",
                }
            ],
        }
    except Exception as e:
        logger.error(f"nightly health check failed: {e}", exc_info=True)
        return {
            "ok": False,
            "started_at": datetime.now().isoformat(timespec="seconds"),
            "duration_sec": round(time.time() - t0, 3),
            "checks_total": 0,
            "errors_count": 1,
            "checks": [],
            "errors": [
                {
                    "name": "health_check_exception",
                    "ok": False,
                    "error": f"{type(e).__name__}: {e}",
                }
            ],
        }


async def send_maintenance_report_to_admin(report: dict) -> None:
    text = _format_health_report_html(report)
    try:
        await bot.send_message(get_owner_id(), text, parse_mode="HTML")
    except Exception as e:
        logger.warning(f"maintenance report to admin: {e}")
    # на телефон — обычный .txt (JSON на смартфоне часто открывается «левой» программой)
    await _send_health_report_txt(None, report)


async def _run_scheduled_maintenance_once() -> None:
    today = datetime.now().strftime("%Y-%m-%d")
    logger.info("🛠 Плановые техработы: запуск health_check…")
    try:
        await bot.send_message(
            get_owner_id(),
            "🛠 <b>Плановые технические работы начаты</b>\n"
            "Окно: <b>00:00–00:30</b>\n"
            "Запущена проверка работоспособности…",
            parse_mode="HTML",
        )
    except Exception:
        pass
    report = await run_nightly_health_check()
    _bot_meta_set("last_maintenance_date", today)
    _bot_meta_set(
        "last_maintenance_errors",
        str(int(report.get("errors_count") or 0)),
    )
    await send_maintenance_report_to_admin(report)
    logger.info(
        "🛠 Техработы: проверка завершена, ошибок=%s",
        report.get("errors_count"),
    )


async def scheduled_maintenance_loop() -> None:
    """Каждый день в 00:00–00:30: health_check + отчёт админу."""
    await asyncio.sleep(3)
    while True:
        try:
            now = datetime.now()
            today = now.strftime("%Y-%m-%d")
            if is_scheduled_maintenance_now(now):
                if _bot_meta_get("last_maintenance_date", "") != today:
                    await _run_scheduled_maintenance_once()
                left = seconds_until_maintenance_end()
                await asyncio.sleep(left + 2.0 if left > 0 else 30.0)
            else:
                wait = seconds_until_next_maintenance()
                # не спим целиком сутками одним куском — легче переживать рестарты
                await asyncio.sleep(min(wait, 300.0))
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"maintenance loop: {e}", exc_info=True)
            await asyncio.sleep(60)


def register_finance_recalc(
    user_id: int,
    username: str | None,
    biz_id: int,
    cat_name: str,
    location: str,
    sub_type: str,
    best: int,
    worst: int,
    avg: int,
) -> tuple[int, bool]:
    """
    Учитывает перерасчёт.
    Возвращает (recalc_count, complaint_created).
    Жалоба по biz_id создаётся один раз (антиспам), начиная с
    OCR_COMPLAINT_AFTER_RECALCS-го перерасчёта.
    """
    now = time.time()
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute(
        "SELECT recalc_count FROM finance_recalc_counts WHERE user_id=? AND biz_id=?",
        (int(user_id), int(biz_id)),
    )
    row = cur.fetchone()
    count = int(row[0]) + 1 if row else 1
    cur.execute(
        """
        INSERT INTO finance_recalc_counts
            (user_id, biz_id, recalc_count, last_best, last_worst, last_avg, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(user_id, biz_id) DO UPDATE SET
            recalc_count=excluded.recalc_count,
            last_best=excluded.last_best,
            last_worst=excluded.last_worst,
            last_avg=excluded.last_avg,
            updated_at=excluded.updated_at
        """,
        (int(user_id), int(biz_id), count, int(best), int(worst), int(avg), now),
    )
    complaint_created = False
    if count >= OCR_COMPLAINT_AFTER_RECALCS:
        # одна заявка на финку навсегда (pending или уже закрытая)
        cur.execute(
            "SELECT id, status FROM finance_ocr_reports WHERE biz_id=? ORDER BY id DESC LIMIT 1",
            (int(biz_id),),
        )
        existing = cur.fetchone()
        uname = (username or "").lstrip("@") or None
        if existing:
            # не создаём вторую жалобу на ту же финку
            if existing[1] == "pending":
                cur.execute(
                    """
                    UPDATE finance_ocr_reports
                    SET best=?, worst=?, avg=?, recalc_count=?,
                        cat_name=?, location=?, sub_type=?,
                        username=COALESCE(?, username), user_id=?
                    WHERE id=?
                    """,
                    (
                        int(best),
                        int(worst),
                        int(avg),
                        count,
                        cat_name,
                        location,
                        sub_type,
                        uname,
                        int(user_id),
                        int(existing[0]),
                    ),
                )
        else:
            cur.execute(
                """
                INSERT INTO finance_ocr_reports
                    (user_id, username, biz_id, cat_name, location, sub_type,
                     best, worst, avg, recalc_count, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
                """,
                (
                    int(user_id),
                    uname,
                    int(biz_id),
                    cat_name,
                    location,
                    sub_type,
                    int(best),
                    int(worst),
                    int(avg),
                    count,
                    now,
                ),
            )
            complaint_created = True
    conn.commit()
    conn.close()
    return count, complaint_created


async def maybe_notify_staff_ocr_queue() -> None:
    """
    Push админам только на порогах 10 и 25 pending-заявок, затем больше никогда.
    """
    pending = count_pending_ocr_reports()
    try:
        last_tier = int(_bot_meta_get("ocr_admin_notify_tier", "0"))
    except ValueError:
        last_tier = 0
    reached = None
    for thr in OCR_ADMIN_NOTIFY_THRESHOLDS:
        if pending >= thr and last_tier < thr:
            reached = thr
            break
    if reached is None:
        return
    _bot_meta_set("ocr_admin_notify_tier", str(reached))
    text = (
        f"⚠️ <b>OCR-жалобы: накоплено {pending}</b>\n\n"
        f"Достигнут порог уведомления: <b>{reached}</b> заявок в очереди.\n"
        f"Откройте админ-панель → «Жалобы на OCR финок»."
    )
    if reached >= OCR_ADMIN_NOTIFY_THRESHOLDS[-1]:
        text += "\n\n<i>Это последнее автоматическое уведомление по OCR-очереди.</i>"
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="📋 Открыть очередь",
                    callback_data="admin_ocr_reports",
                )
            ]
        ]
    )
    for staff_id in get_staff_ids():
        try:
            await bot.send_message(
                staff_id, text, reply_markup=kb, parse_mode="HTML"
            )
        except Exception as e:
            logger.warning(f"OCR queue notify staff {staff_id}: {e}")


def resolve_ocr_report(report_id: int) -> bool:
    """Закрывает жалобу и сбрасывает счётчик перерасчётов user×biz."""
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute(
        "SELECT user_id, biz_id, status FROM finance_ocr_reports WHERE id=?",
        (int(report_id),),
    )
    row = cur.fetchone()
    if not row or row[2] != "pending":
        conn.close()
        return False
    user_id, biz_id = int(row[0]), int(row[1])
    cur.execute(
        "UPDATE finance_ocr_reports SET status='resolved', resolved_at=? WHERE id=?",
        (time.time(), int(report_id)),
    )
    cur.execute(
        "DELETE FROM finance_recalc_counts WHERE user_id=? AND biz_id=?",
        (user_id, biz_id),
    )
    conn.commit()
    conn.close()
    return True


async def notify_staff_ocr_report(report_id: int) -> None:
    """Шлёт карточку новой OCR-жалобы всем сотрудникам."""
    conn = get_db_connection()
    row = conn.execute(
        """
        SELECT id, user_id, username, biz_id, cat_name, location, sub_type,
               best, worst, avg, recalc_count, status, created_at
        FROM finance_ocr_reports WHERE id=?
        """,
        (int(report_id),),
    ).fetchone()
    conn.close()
    if not row:
        return
    caption = _format_ocr_report_caption(row)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Закрыть (сбросить счётчик)",
                    callback_data=f"ocr_resolve_{report_id}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="📋 Очередь жалоб",
                    callback_data="admin_ocr_reports",
                )
            ],
        ]
    )
    for staff_id in get_staff_ids():
        try:
            await bot.send_message(
                staff_id, caption, reply_markup=kb, parse_mode="HTML"
            )
        except Exception as e:
            logger.warning(f"OCR report notify staff {staff_id}: {e}")


def get_all_sponsors() -> list[tuple]:
    conn = get_db_connection()
    rows = conn.execute(
        "SELECT channel_id, channel_url, title, clicks_count FROM sponsors ORDER BY title"
    ).fetchall()
    conn.close()
    return rows


_SUBSCRIBED_STATUSES = {"member", "administrator", "creator", "restricted"}
_UNSUBSCRIBED_STATUSES = {"left", "kicked"}


def _upsert_user_subscription(user_id: int, channel_id: str, is_subscribed: bool) -> None:
    """Пишет статус подписки в user_subscriptions; дату ставит при первом/новом subscribe."""
    conn = get_db_connection()
    cur = conn.cursor()
    cid = str(channel_id)
    now_ts = int(time.time())
    prev = cur.execute(
        "SELECT status, subscribed_at FROM user_subscriptions WHERE user_id=? AND channel_id=?",
        (int(user_id), cid),
    ).fetchone()
    if is_subscribed:
        # Не затираем дату, если уже был подписан
        if prev and int(prev[0] or 0) == 1 and prev[1]:
            sub_at = int(prev[1])
        else:
            sub_at = now_ts
        cur.execute(
            """
            INSERT INTO user_subscriptions (user_id, channel_id, status, subscribed_at)
            VALUES (?, ?, 1, ?)
            ON CONFLICT(user_id, channel_id) DO UPDATE SET
                status=1,
                subscribed_at=excluded.subscribed_at
            """,
            (int(user_id), cid, sub_at),
        )
    else:
        cur.execute(
            """
            INSERT INTO user_subscriptions (user_id, channel_id, status, subscribed_at)
            VALUES (?, ?, 0, NULL)
            ON CONFLICT(user_id, channel_id) DO UPDATE SET
                status=0
            """,
            (int(user_id), cid),
        )
    conn.commit()
    conn.close()


def _member_is_subscribed(member) -> bool:
    """Нормализует aiogram ChatMember → подписан ли пользователь."""
    status = getattr(member, "status", None)
    status_val = (status.value if hasattr(status, "value") else str(status or "")).lower()
    # иногда приходит "ChatMemberStatus.MEMBER"
    if "." in status_val:
        status_val = status_val.rsplit(".", 1)[-1]
    if status_val in _SUBSCRIBED_STATUSES:
        return True
    if status_val in _UNSUBSCRIBED_STATUSES:
        return False
    # запасной путь по имени класса объекта
    cls = type(member).__name__.lower()
    if any(x in cls for x in ("left", "banned", "kick")):
        return False
    if any(x in cls for x in ("member", "administrator", "owner", "creator", "restricted")):
        return True
    return False


async def sync_user_subscriptions(user_id: int) -> list[tuple]:
    """
    Проверяет get_chat_member по ВСЕМ sponsors, пишет user_subscriptions.
    Возвращает список каналов без подписки: (channel_id, url, title).
    """
    missing = []
    for channel_id, channel_url, title, _clicks in get_all_sponsors():
        is_sub = False
        try:
            # channel_id в БД TEXT; Telegram ждёт int для -100…
            chat_ref: int | str = channel_id
            try:
                chat_ref = int(str(channel_id).strip())
            except ValueError:
                chat_ref = str(channel_id).strip()
            member = await bot.get_chat_member(chat_id=chat_ref, user_id=int(user_id))
            is_sub = _member_is_subscribed(member)
        except Exception as e:
            logger.warning(f"get_chat_member fail ch={channel_id} user={user_id}: {e}")
            is_sub = False
        _upsert_user_subscription(user_id, str(channel_id), is_sub)
        if not is_sub:
            missing.append((channel_id, channel_url, title))
    return missing


async def get_unsubscribed_sponsors(user_id: int) -> list[tuple]:
    """Каналы без подписки + синхронизация user_subscriptions."""
    return await sync_user_subscriptions(user_id)


def build_subscribe_kb(missing: list[tuple]) -> InlineKeyboardMarkup:
    rows = []
    for _cid, url, title in missing:
        rows.append([InlineKeyboardButton(text=f"📢 {title}", url=url)])
    rows.append([InlineKeyboardButton(text="🔄 Проверить подписку", callback_data="check_subscription")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def ensure_user_subscribed(user_id: int, notify_target: Message) -> bool:
    """
    True — доступ разрешён. False — показан гейт обязательной подписки.
    Админ и модераторы проходят без обязательной подписки на ТГК.
    """
    if is_staff(user_id):
        return True
    sponsors = get_all_sponsors()
    if not sponsors:
        return True
    missing = await sync_user_subscriptions(user_id)
    if not missing:
        return True
    _sub_gate_missing[user_id] = {str(m[0]) for m in missing}
    await notify_target.answer(
        "🔒 <b>Доступ закрыт</b>\n\n"
        "Чтобы пользоваться поиском и ИИ-калькулятором, подпишитесь на спонсорские каналы "
        "проекта, затем нажмите «🔄 Проверить подписку».",
        reply_markup=build_subscribe_kb(missing),
        parse_mode="HTML",
    )
    return False


def format_subscription_cell(status: int | None, subscribed_at: int | None) -> str:
    """Ячейка Excel: «Да (ДД.ММ.ГГГГ ЧЧ:ММ)» или «Нет»."""
    if status and int(status) == 1:
        if subscribed_at:
            try:
                dt = datetime.fromtimestamp(int(subscribed_at))
                return f"Да ({dt.strftime('%d.%m.%Y %H:%M')})"
            except (ValueError, OSError, TypeError):
                return "Да"
        return "Да"
    return "Нет"


def summarize_sponsor_status(subscribed_flags: list[bool], sponsors_exist: bool) -> str:
    """
    Итог по подпискам:
    • нет каналов → Спонсоры не настроены
    • 0 из N → 🔴 Не подписан  (в т.ч. при N=1)
    • 0 < k < N → 🟡 Частичная подписка
    • N из N → 🟢 Подписан на все
    """
    if not sponsors_exist:
        return "Спонсоры не настроены"
    total = len(subscribed_flags)
    ok = sum(1 for f in subscribed_flags if f)
    if total == 0:
        return "Спонсоры не настроены"
    if ok == total:
        return "🟢 Подписан на все"
    if ok == 0:
        return "🔴 Не подписан"
    return "🟡 Частичная подписка"


def _fetch_users_base_rows(conn: sqlite3.Connection) -> list[tuple]:
    return conn.execute(
        """
        SELECT
            u.user_id,
            COALESCE(u.username, '') AS username,
            COALESCE(u.registration_date, '') AS reg_date,
            u.last_activity,
            ub.biz_id,
            COALESCE(ub.paid_days, ub.days_left, '') AS days_left,
            (
                SELECT COUNT(*) FROM suggested_finances sf WHERE sf.user_id = u.user_id
            ) AS total_suggests,
            (
                SELECT COUNT(*) FROM suggested_finances sf
                WHERE sf.user_id = u.user_id
                  AND sf.status IN ('approved', 'approved_main', 'approved_server')
            ) AS approved_cnt
        FROM users u
        LEFT JOIN user_businesses ub ON ub.user_id = u.user_id
        ORDER BY u.user_id, ub.biz_id
        """
    ).fetchall()


def build_users_dataframe(conn: sqlite3.Connection) -> pd.DataFrame:
    """Лист «Пользователи»: только инфо о пользователях бота (без спонсоров)."""
    rows_out = []
    for uid, username, reg_date, last_act, biz_id, days_left, total_s, approved_s in _fetch_users_base_rows(conn):
        rows_out.append({
            "Telegram ID": uid,
            "Юзернейм": username,
            "Дата регистрации": reg_date,
            "Статус пользователя": classify_user_activity_status(last_act, reg_date),
            "Номер бизнеса": biz_id if biz_id is not None else "",
            "Дней до слёта": days_left,
            "Предложек всего": total_s,
            "Предложек одобрено": approved_s,
        })
    cols = [
        "Telegram ID",
        "Юзернейм",
        "Дата регистрации",
        "Статус пользователя",
        "Номер бизнеса",
        "Дней до слёта",
        "Предложек всего",
        "Предложек одобрено",
    ]
    df = pd.DataFrame(rows_out)
    return df.reindex(columns=cols) if not df.empty else pd.DataFrame(columns=cols)


def build_subscriptions_dataframe(conn: sqlite3.Connection) -> pd.DataFrame:
    """
    Лист «Подписки»: пользователи × спонсор-каналы + итоговый спонсорский статус.
    Частичная подписка только если подписан не на все, но хотя бы на один канал.
    """
    users = conn.execute(
        """
        SELECT DISTINCT
            u.user_id,
            COALESCE(u.username, '') AS username,
            COALESCE(u.registration_date, '') AS reg_date
        FROM users u
        ORDER BY u.user_id
        """
    ).fetchall()
    sponsors = conn.execute(
        "SELECT channel_id, title FROM sponsors ORDER BY title"
    ).fetchall()

    sub_map: dict[tuple[int, str], tuple[int, int | None]] = {}
    for uid, cid, st, sat in conn.execute(
        "SELECT user_id, channel_id, status, subscribed_at FROM user_subscriptions"
    ):
        sub_map[(int(uid), str(cid))] = (int(st or 0), sat)

    rows_out = []
    for uid, username, reg_date in users:
        row = {
            "Telegram ID": uid,
            "Юзернейм": username,
            "Дата регистрации": reg_date,
        }
        flags: list[bool] = []
        for cid, title in sponsors:
            st, sat = sub_map.get((int(uid), str(cid)), (0, None))
            row[str(title)] = format_subscription_cell(st, sat)
            flags.append(int(st or 0) == 1)
        row["Спонсорский статус"] = summarize_sponsor_status(flags, bool(sponsors))
        rows_out.append(row)

    base_cols = ["Telegram ID", "Юзернейм", "Дата регистрации", "Спонсорский статус"]
    channel_cols = [str(t) for _cid, t in sponsors]
    # статус сразу после базовых, затем каналы
    ordered = ["Telegram ID", "Юзернейм", "Дата регистрации"] + channel_cols + ["Спонсорский статус"]
    df = pd.DataFrame(rows_out)
    if not df.empty:
        df = df.reindex(columns=[c for c in ordered if c in df.columns or c == "Спонсорский статус"])
        # гарантируем все колонки
        for c in ordered:
            if c not in df.columns:
                df[c] = ""
        df = df.reindex(columns=ordered)
    else:
        df = pd.DataFrame(columns=ordered)
    return df


def build_users_sponsor_dataframe(conn: sqlite3.Connection) -> pd.DataFrame:
    """Совместимость: раньше был один лист — теперь отдаём пользовательский."""
    return build_users_dataframe(conn)


@dp.message(Command("start"))
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    await dbl.ensure_user(message.from_user.id, message.from_user.username)
    # Нижнее меню через reply_markup на приветствии — без лишнего служебного сообщения
    await message.answer(WELCOME_TEXT, reply_markup=get_main_reply_kb(), parse_mode="HTML")

@dp.callback_query(F.data == "to_main")
async def back_to_main(callback: CallbackQuery, state: FSMContext):
    await dbl.ensure_user(callback.from_user.id, callback.from_user.username)
    # Чистим навигационный мусор; фото-карты/финки не удаляем
    await cleanup_temp_nav_messages(
        callback.message.chat.id, state, keep_message_id=callback.message.message_id
    )
    await state.clear()
    if callback.message.photo or callback.message.video or callback.message.document:
        await callback.message.answer(
            WELCOME_TEXT, reply_markup=get_main_reply_kb(), parse_mode="HTML"
        )
    else:
        try:
            await callback.message.edit_text(
                WELCOME_TEXT, reply_markup=welcome_kb(), parse_mode="HTML"
            )
        except Exception:
            await callback.message.answer(
                WELCOME_TEXT, reply_markup=get_main_reply_kb(), parse_mode="HTML"
            )
    await callback.answer()

@dp.callback_query(F.data == "open_instruction")
async def process_instruction(c: CallbackQuery, state: FSMContext):
    await c.message.answer(
        INSTRUCTION_TEXT,
        reply_markup=instruction_inline_kb(),
        parse_mode="HTML",
    )
    await c.answer()

@dp.callback_query(F.data == "open_categories")
async def process_open_categories(c: CallbackQuery, state: FSMContext):
    """Бесшовный возврат к сетке категорий + чистка промежуточного текстового мусора."""
    if not await ensure_user_subscribed(c.from_user.id, c.message):
        await c.answer()
        return
    user_data = await state.get_data()
    msg_ids_to_delete = [
        user_data.get("last_list_msg_id"),
        user_data.get("last_err_msg_id"),
        user_data.get("last_prompt_msg_id"),
        user_data.get("last_nums_box_id"),
        user_data.get("last_battle_prompt_id"),
    ]
    current_mid = c.message.message_id
    for msg_id in msg_ids_to_delete:
        if msg_id and msg_id != current_mid:
            try:
                await bot.delete_message(chat_id=c.message.chat.id, message_id=msg_id)
            except Exception:
                pass
    await state.update_data(
        last_list_msg_id=None,
        last_err_msg_id=None,
        last_prompt_msg_id=None,
        last_nums_box_id=None,
        last_battle_prompt_id=None,
    )
    await show_categories_menu_on_message(c.message, state)
    await c.answer()

@dp.callback_query(F.data == "open_categories_from_info")
async def process_open_categories_from_info(c: CallbackQuery, state: FSMContext):
    await cleanup_temp_nav_messages(c.message.chat.id, state, keep_message_id=c.message.message_id)
    # Инструкция — промежуточный текст, можно заменить сеткой категорий
    if not c.message.photo:
        try:
            await c.message.delete()
        except Exception:
            pass
        await send_category_menu(c.message, state, user_id=c.from_user.id)
    else:
        await show_categories_menu_on_message(c.message, state)
    await c.answer()

@dp.callback_query(F.data.startswith("cat_"))
async def process_category_click(c: CallbackQuery, state: FSMContext):
    category = c.data.replace("cat_", "")
    await state.update_data(current_category=category)
    await state.set_state(BotStates.entering_number)

    # Чистим старый мусор, но НЕ удаляем текущее сообщение (особенно фото-карту)
    await cleanup_temp_nav_messages(
        c.message.chat.id, state, keep_message_id=c.message.message_id
    )

    total_count = await dbl.count_by_category(category)

    text = (
        f"🛒 <b>ПОИСК: {category.upper()}</b>\n\n"
        f"Вы перешли в раздел {category.lower()}.\n"
        f"На интерактивной карте проекта доступно {total_count} точек разного класса.\n\n"
        f"👇 Нажмите на инлайн-кнопку ниже, чтобы открыть весь список доступных номеров предприятий:"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔢 Показать номера", callback_data=f"show_nums_{category}")],
        [InlineKeyboardButton(text="🔙 К категориям", callback_data="open_categories")]
    ])

    # Фото-карта/финка — навсегда в истории: только новое текстовое сообщение
    # (АЗС — то же меню «ПОИСК», что и у остальных категорий)
    if c.message.photo or c.message.video or c.message.document:
        sent_msg = await c.message.answer(text, reply_markup=kb, parse_mode="HTML")
        await state.update_data(last_list_msg_id=sent_msg.message_id)
    else:
        try:
            await c.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
            await state.update_data(last_list_msg_id=c.message.message_id)
        except Exception:
            sent_msg = await c.message.answer(text, reply_markup=kb, parse_mode="HTML")
            await state.update_data(last_list_msg_id=sent_msg.message_id)
    await c.answer()

@dp.callback_query(F.data.startswith("show_nums_"))
async def process_show_numbers_box(c: CallbackQuery, state: FSMContext):
    category = c.data.replace("show_nums_", "")
    rows = await dbl.list_ids_by_category(category)

    # Удаляем предыдущий список номеров / подсказку (фото карт не трогаем)
    user_data = await state.get_data()
    for key in ("last_prompt_msg_id", "last_nums_box_id"):
        old_id = user_data.get(key)
        if old_id:
            try:
                await bot.delete_message(chat_id=c.message.chat.id, message_id=old_id)
            except Exception:
                pass

    if not rows:
        ids_str = "Точки отсутствуют"
    elif category == AZS_CATEGORY:
        ids_str = ", ".join(
            f"<code>{disp}</code>"
            for disp in display_ids_for_category(category, rows)
        )
    elif category == "🚗 Автосалоны":
        parts = []
        for biz_id in AUTO_NUM_ORDER:
            if biz_id in rows:
                parts.append(f"<code>{biz_id}</code>")
        for biz_id in rows:
            if biz_id not in AUTO_NUM_ORDER:
                parts.append(f"<code>{biz_id}</code>")
        ids_str = ", ".join(parts)
    else:
        ids_str = ", ".join(f"<code>{biz_id}</code>" for biz_id in rows)

    text = (
        f"ℹ️ Нажмите на нужный номер, чтобы скопировать его, вставьте в чат и отправьте боту для получения карты.\n\n"
        f"📌 <b>НОМЕРА БИЗНЕСА</b> ({category}):\n{ids_str}"
    )
    sent_box = await c.message.answer(text, parse_mode="HTML")
    await state.update_data(last_prompt_msg_id=sent_box.message_id, last_nums_box_id=None)
    await c.answer()


# ============================================================
# ПРОФИЛЬ + ПРЕДЛОЖКИ ФИНОК + АДМИН-ПАНЕЛЬ
# ============================================================

@dp.callback_query(F.data == "open_profile")
async def open_profile(callback: CallbackQuery, state: FSMContext):
    await dbl.ensure_user(callback.from_user.id, callback.from_user.username)
    try:
        await state.set_state(None)
    except Exception:
        pass
    text, kb = await build_profile_view_async(callback.from_user.id)
    try:
        await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        await callback.message.answer(text, reply_markup=kb, parse_mode="HTML")
    await callback.answer()


@dp.callback_query(F.data.in_({"suggest_fin", "suggest_finance"}))
async def start_suggest_finance(callback: CallbackQuery, state: FSMContext):
    await dbl.ensure_user(callback.from_user.id, callback.from_user.username)
    await state.set_state(BotStates.waiting_suggest_biz_id)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="❌ Отмена", callback_data="open_profile")],
    ])
    text = (
        "📸 <b>ПРЕДЛОЖКА ФИНАНСОВОЙ КАРТЫ</b>\n\n"
        "Шаг 1/3: отправьте <b>игровой номер бизнеса</b> (только цифры).\n\n"
        "Далее бот спросит <b>сервер латиницей</b>, и только потом — скриншот."
    )
    try:
        await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        await callback.message.answer(text, reply_markup=kb, parse_mode="HTML")
    await callback.answer()


@dp.callback_query(F.data == "add_my_biz")
async def start_add_my_biz(callback: CallbackQuery, state: FSMContext):
    await dbl.ensure_user(callback.from_user.id, callback.from_user.username)
    await state.set_state(BotStates.waiting_add_biz_id)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="❌ Отмена", callback_data="open_profile")],
    ])
    text = (
        "➕ <b>ДОБАВЛЕНИЕ БИЗНЕСА В ANTI-SLET</b>\n\n"
        "Отправьте <b>игровой номер</b> вашего предприятия (только цифры)."
    )
    try:
        await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        await callback.message.answer(text, reply_markup=kb, parse_mode="HTML")
    await callback.answer()


@dp.message(StateFilter(BotStates.waiting_add_biz_id), F.text)
async def process_add_biz_id(message: Message, state: FSMContext):
    if await handle_reply_menu_text(message, state):
        return
    raw = (message.text or "").strip()
    if not raw.isdigit():
        await message.answer("⚠️ Нужен числовой номер бизнеса. Попробуйте ещё раз:")
        return
    biz_id = int(raw)
    biz = await get_biz_card_data_async(biz_id)
    if not biz:
        await message.answer(f"❌ Бизнес №{biz_id} не найден в базе. Укажите другой номер:")
        return
    await state.update_data(add_biz_id=biz_id, add_sub_type=biz[0])
    await state.set_state(BotStates.waiting_add_paid_days)
    await message.answer(
        f"✅ Объект «{biz[0]}» №{biz_id} найден.\n\n"
        "Теперь укажите, на сколько <b>дней</b> оплачена гос. аренда (число):",
        parse_mode="HTML",
    )


@dp.message(StateFilter(BotStates.waiting_add_paid_days), F.text)
async def process_add_paid_days(message: Message, state: FSMContext):
    if await handle_reply_menu_text(message, state):
        return
    raw = (message.text or "").strip()
    if not raw.isdigit() or int(raw) <= 0:
        await message.answer("⚠️ Введите положительное число дней оплаты:")
        return
    paid_days = int(raw)
    data = await state.get_data()
    biz_id = data.get("add_biz_id")
    if biz_id is None:
        await state.clear()
        await message.answer("⚠️ Сессия сброшена. Откройте профиль и добавьте бизнес заново.")
        return
    now = datetime.now()
    ts = now.isoformat(timespec="seconds")
    conn = get_db_connection()
    cur = conn.cursor()
    # Один активный трекер на пользователя
    cur.execute("DELETE FROM user_businesses WHERE user_id=?", (message.from_user.id,))
    cur.execute(
        """
        INSERT INTO user_businesses (user_id, biz_id, paid_days, added_timestamp, days_left)
        VALUES (?, ?, ?, ?, ?)
        """,
        (message.from_user.id, int(biz_id), paid_days, ts, paid_days),
    )
    conn.commit()
    conn.close()
    await state.clear()
    slet_str = format_slet_datetime(now + timedelta(days=paid_days))
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="👤 Открыть профиль", callback_data="open_profile")],
    ])
    await message.answer(
        f"✅ <b>Трекер активирован!</b>\n\n"
        f"Бизнес №{biz_id} на {paid_days} дн.\n"
        f"🚨 Слёт: <code>{slet_str}</code>",
        reply_markup=kb,
        parse_mode="HTML",
    )


@dp.callback_query(F.data == "del_my_biz")
async def del_my_biz(callback: CallbackQuery, state: FSMContext):
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("DELETE FROM user_businesses WHERE user_id=?", (callback.from_user.id,))
    conn.commit()
    conn.close()
    await callback.answer("Трекер сброшен")
    await open_profile(callback, state)


@dp.message(F.text.in_(REPLY_MENU_BUTTONS))
async def process_reply_menu(message: Message, state: FSMContext):
    """Наивысший приоритет: нижнее меню поверх любого FSM."""
    await handle_reply_menu_text(message, state)


@dp.message(StateFilter(BotStates.waiting_suggest_biz_id), F.photo)
async def process_suggest_biz_id_got_photo(message: Message, state: FSMContext):
    await message.answer(
        "⚠️ Сначала отправьте <b>номер бизнеса цифрами</b>, затем сервер, и только потом фото.",
        parse_mode="HTML",
    )


@dp.message(StateFilter(BotStates.waiting_suggest_biz_id), F.text)
async def process_suggest_biz_id(message: Message, state: FSMContext):
    if await handle_reply_menu_text(message, state):
        return
    raw = (message.text or "").strip()
    if not raw.isdigit():
        await message.answer("⚠️ Нужен числовой номер бизнеса. Попробуйте ещё раз:")
        return
    biz_id = int(raw)
    biz = get_biz_card_data(biz_id)
    if not biz:
        await message.answer(f"❌ Бизнес №{biz_id} не найден в базе. Укажите другой номер:")
        return
    _, _, cat_name, _ = biz
    await state.update_data(suggest_biz_id=biz_id, suggest_cat_name=cat_name)
    await state.set_state(BotStates.waiting_suggest_server)
    await message.answer(SERVER_ASK_TEXT, parse_mode="HTML")


@dp.message(StateFilter(BotStates.waiting_suggest_server), F.photo)
async def process_suggest_server_got_photo(message: Message, state: FSMContext):
    await message.answer(
        "⚠️ Фото пока рано.\n\nСначала укажите <b>игровой сервер латиницей</b>, "
        "как в примерах ниже — и только после подтверждения сервера присылайте скрин.\n\n"
        f"{SERVER_ASK_TEXT}",
        parse_mode="HTML",
    )


@dp.message(StateFilter(BotStates.waiting_suggest_server), F.text)
async def process_suggest_server(message: Message, state: FSMContext):
    if await handle_reply_menu_text(message, state):
        return
    raw = (message.text or "").strip()
    # Кириллица почти наверняка ошибка ввода
    if any("\u0400" <= ch <= "\u04FF" for ch in raw):
        await message.answer(
            "❌ Обнаружена <b>кириллица</b>. Название сервера нужно писать <b>латиницей</b>.\n\n"
            f"{SERVER_INPUT_HINT}",
            parse_mode="HTML",
        )
        return
    server = normalize_server_name(raw)
    if not server:
        logger.info(f"[suggest] invalid server input from {message.from_user.id}: {raw!r}")
        await message.answer(SERVER_INPUT_HINT, parse_mode="HTML")
        return
    await state.update_data(suggest_server=server)
    await state.set_state(BotStates.waiting_suggest_photo)
    await message.answer(
        f"✅ <b>Сервер принят: {server}</b>\n\n"
        "📸 Теперь отправьте один скриншот финансовой статистики вашего бизнеса:",
        parse_mode="HTML",
    )


@dp.message(StateFilter(BotStates.waiting_suggest_photo), F.photo)
async def process_suggest_photo(message: Message, state: FSMContext):
    data = await state.get_data()
    biz_id = data.get("suggest_biz_id")
    cat_name = data.get("suggest_cat_name")
    server_name = data.get("suggest_server")
    if biz_id is None or not cat_name:
        await state.clear()
        await message.answer("⚠️ Сессия предложки сброшена. Откройте профиль и начните заново.")
        return
    if not server_name or server_name not in SERVERS_SET:
        await state.set_state(BotStates.waiting_suggest_server)
        await message.answer(
            "⚠️ Сервер не был указан или указан неверно. Сначала введите сервер.\n\n"
            f"{SERVER_ASK_TEXT}",
            parse_mode="HTML",
        )
        return
    photo = message.photo[-1]
    os.makedirs(TEMP_FINANCES_DIR, exist_ok=True)
    file_path = os.path.join(
        TEMP_FINANCES_DIR, f"{message.from_user.id}_{biz_id}_{server_name}.png"
    )
    try:
        file = await bot.get_file(photo.file_id)
        await bot.download_file(file.file_path, destination=file_path)
    except Exception as e:
        logger.error(f"Не удалось скачать предложку: {e}")
        await message.answer("❌ Не удалось сохранить фото. Пришлите скрин ещё раз.")
        return

    username = (message.from_user.username or "").lstrip("@") or str(message.from_user.id)
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO suggested_finances
            (user_id, username, biz_id, cat_name, file_path, status, server_name)
        VALUES (?, ?, ?, ?, ?, 'pending', ?)
        """,
        (message.from_user.id, username, int(biz_id), cat_name, file_path, server_name),
    )
    conn.commit()
    conn.close()
    await state.clear()
    ensure_user(message.from_user.id, message.from_user.username)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="👤 В профиль", callback_data="open_profile")],
        [InlineKeyboardButton(text="📱 В главное меню", callback_data="to_main")],
    ])
    await message.answer(
        "🚀 <b>УСПЕШНО ОТПРАВЛЕНО НА МОДЕРАЦИЮ!</b>\n\n"
        "📋 <b>ИНФОРМАЦИЯ О ВАШЕЙ ЗАЯВКЕ:</b>\n"
        f"• Объект: Финка бизнеса №{biz_id}\n"
        f"• Выбранный сервер: 🌍 {server_name}\n"
        "• Статус: ⏳ Ожидает проверки модератором\n\n"
        "<i>Как только администрация рассмотрит ваш скриншот, "
        "вы мгновенно получите уведомление в этот чат!</i>",
        reply_markup=kb,
        parse_mode="HTML",
    )


@dp.message(StateFilter(BotStates.waiting_suggest_photo))
async def process_suggest_photo_not_photo(message: Message, state: FSMContext):
    if await handle_reply_menu_text(message, state):
        return
    await message.answer(
        "⚠️ Нужен именно <b>скриншот-фото</b> (не текст и не документ).\n"
        "Пришлите изображение финки из галереи как фото.",
        parse_mode="HTML",
    )


def _admin_home_text(user_id: int) -> str:
    if is_admin(user_id):
        owner_note = (
            "\n• Вы — <b>владелец</b> бота (постоянные админы — в «Управление штатом»)."
            if is_owner(user_id)
            else ""
        )
        return (
            "👨‍💻 <b>ПАНЕЛЬ АДМИНИСТРАТОРА IZNANKA</b>\n\n"
            "Кнопки ниже — выгрузка, модерация, рассылка, штат, подписки, "
            "стоп/старт бота и проверка кода.\n"
            "Временная и постоянная админка — в «👥 Управление штатом».\n"
            "Жалобы OCR появляются в меню при наличии заявок."
            f"{owner_note}\n\n"
            "<b>Команды управления ботом:</b>\n"
            "• <code>/admin</code> — открыть эту панель\n"
            "• <code>/mute</code> — ограничить доступ пользователя к боту\n"
            "• <code>/unmute</code> — снять ограничение "
            "(можно сразу: <code>/unmute @user</code>)\n"
            "• <code>/stopbot</code> — экстренная остановка для пользователей\n"
            "• <code>/startbot</code> — возобновить работу после остановки\n"
            "• <code>/healthcheck</code> — быстрая проверка кода и файлов\n"
            "• <code>/fullcheck</code> — полная принудительная проверка кода\n"
            "• <code>/txt</code> — текстовые справки по механикам бота\n\n"
            "<i>Плановые техработы ежедневно 00:00–00:30 (автопроверка).</i>"
        )
    return (
        "👨‍💻 <b>Меню модератора IZNANKA</b>\n\n"
        "Доступны модерация предложек и жалобы на OCR.\n\n"
        "<b>Команды:</b>\n"
        "• <code>/admin</code> — это меню\n"
        "• <code>/mute</code> — ограничить доступ пользователя\n"
        "• <code>/unmute</code> — снять ограничение "
        "(можно: <code>/unmute @user</code>)\n"
        "• <code>/txt</code> — текстовые справки по механикам бота"
    )


@dp.message(Command("admin"))
async def cmd_admin(message: Message, state: FSMContext):
    uid = message.from_user.id
    if not is_staff(uid):
        return
    await state.clear()
    await state.set_state(BotStates.waiting_admin_cmd)
    # снести прошлый чат, затем чистое меню админки
    await wipe_private_chat(message.chat.id, message.message_id)
    await message.answer(
        _admin_home_text(uid),
        reply_markup=admin_panel_kb(uid),
        parse_mode="HTML",
    )


async def _do_stopbot(message: Message, state: FSMContext | None = None) -> None:
    set_emergency_stop(True)
    if state is not None:
        await state.clear()
    await message.answer(
        "🛑 <b>Экстренная остановка включена</b>\n\n"
        "Пользователи получают сообщение о технических работах "
        "(без указания времени).\n"
        "Админы по-прежнему могут управлять ботом.\n"
        "Возобновить: <code>/startbot</code>",
        parse_mode="HTML",
    )
    logger.warning("EMERGENCY STOP enabled by admin %s", message.from_user.id)


async def _do_startbot(message: Message, state: FSMContext | None = None) -> None:
    was = is_emergency_stop()
    set_emergency_stop(False)
    if state is not None:
        await state.clear()
    if was:
        await message.answer(
            "✅ <b>Бот снова доступен пользователям</b>\n\n"
            "Экстренная остановка снята.",
            parse_mode="HTML",
        )
        logger.warning("EMERGENCY STOP disabled by admin %s", message.from_user.id)
    else:
        await message.answer(
            "ℹ️ Экстренная остановка и так была выключена.\n"
            "Плановое окно 00:00–00:30 по расписанию действует отдельно.",
            parse_mode="HTML",
        )


@dp.message(Command("stopbot"))
async def cmd_stopbot(message: Message, state: FSMContext):
    """Экстренная остановка бота для пользователей (админы)."""
    if not is_admin(message.from_user.id):
        return
    await _do_stopbot(message, state)


@dp.message(Command("startbot"))
async def cmd_startbot(message: Message, state: FSMContext):
    """Снятие экстренной остановки (админы)."""
    if not is_admin(message.from_user.id):
        return
    await _do_startbot(message, state)


# Справки для /txt (имя файла на диске → имя при отправке + подпись)
_ADMIN_TXT_DOCS: tuple[tuple[str, str, str], ...] = (
    (
        "механики_бота.txt",
        "mehaniki_bota.txt",
        "📖 Все механики бота (без техники)",
    ),
    (
        "механики_бота_технически.txt",
        "mehaniki_bota_tehnicheski.txt",
        "🛠 Механики + папки и техническая схема",
    ),
)


@dp.message(Command("txt"))
async def cmd_txt_docs(message: Message):
    """Выдача текстовых справок по боту (staff / админ-панель)."""
    if not is_staff(message.from_user.id):
        return
    await message.answer(
        "📄 Отправляю текстовые справки по механикам бота…"
    )
    sent = 0
    missing: list[str] = []
    for disk_name, send_name, caption in _ADMIN_TXT_DOCS:
        path = os.path.join(BASE_DIR, disk_name)
        if not os.path.isfile(path):
            missing.append(disk_name)
            continue
        try:
            await message.answer_document(
                FSInputFile(path, filename=send_name),
                caption=caption,
            )
            sent += 1
        except Exception as e:
            logger.warning(f"/txt send {disk_name}: {e}")
            missing.append(disk_name)
    if sent == 0:
        await message.answer(
            "❌ Файлы справок не найдены в папке бота.\n"
            "Ожидаются: <code>механики_бота.txt</code>, "
            "<code>механики_бота_технически.txt</code>",
            parse_mode="HTML",
        )
    elif missing:
        await message.answer(
            "⚠️ Не удалось отправить: " + ", ".join(f"<code>{m}</code>" for m in missing),
            parse_mode="HTML",
        )


async def _run_healthcheck_for_message(message: Message, *, full: bool) -> None:
    if full:
        status = await message.answer(
            "🛠 <b>Полная принудительная проверка кода</b>\n\n"
            "Проверяю все модули, БД, карты, финки, хендлеры и импорт bot.py.\n"
            "Обычно до нескольких минут — отчёт придёт сюда.",
            parse_mode="HTML",
        )
    else:
        status = await message.answer(
            "🔍 <b>Быстрая проверка</b> запущена…\n"
            "Обычно 5–30 сек. Сейчас крутится скрипт <code>health_check.py</code>.\n"
            "Полная проверка: <code>/fullcheck</code>",
            parse_mode="HTML",
        )
    report = await run_nightly_health_check(full=full)
    try:
        await message.answer(
            _format_health_report_html(report),
            parse_mode="HTML",
        )
    except Exception:
        await send_maintenance_report_to_admin(report)
    await _send_health_report_txt(message, report)
    err_n = int(report.get("errors_count") or 0)
    if full:
        summary = (
            f"✅ Полная проверка: ошибок нет "
            f"({report.get('checks_total', 0)} проверок, "
            f"{report.get('duration_sec', 0)} сек)."
            if report.get("ok")
            else (
                f"❌ Полная проверка: ошибок — <b>{err_n}</b>.\n"
                "Смотрите отчёт выше и файл <code>polnaya_proverka_otchet.txt</code>."
            )
        )
    else:
        summary = (
            f"✅ Быстрая проверка: ошибок нет "
            f"({report.get('checks_total', 0)} проверок, "
            f"{report.get('duration_sec', 0)} сек)."
            if report.get("ok")
            else (
                f"❌ Быстрая проверка: ошибок — <b>{err_n}</b> "
                f"({report.get('duration_sec', 0)} сек)."
            )
        )
    try:
        await status.edit_text(summary, parse_mode="HTML")
    except Exception:
        await message.answer(summary, parse_mode="HTML")


@dp.message(Command("healthcheck"))
async def cmd_healthcheck(message: Message):
    """Быстрая проверка кода (админы)."""
    if not is_admin(message.from_user.id):
        await message.answer("⛔ Команда доступна администраторам.")
        return
    await _run_healthcheck_for_message(message, full=False)


@dp.message(Command("fullcheck"))
async def cmd_fullcheck(message: Message):
    """
    Полная принудительная проверка кода (админы).
    Работает даже при /stopbot и в окне 00:00–00:30 (владелец bypass;
    админы — если не в maintenance, либо через панель после /startbot).
    """
    if not is_admin(message.from_user.id):
        await message.answer("⛔ Команда доступна администраторам.")
        return
    await _run_healthcheck_for_message(message, full=True)


@dp.callback_query(F.data == "admin_exit")
async def admin_exit(callback: CallbackQuery, state: FSMContext):
    """Выход из админки: очистка чата + приветствие как /start."""
    if not is_staff(callback.from_user.id):
        await callback.answer()
        return
    await callback.answer()
    chat_id = callback.message.chat.id
    last_id = callback.message.message_id
    await state.clear()
    await wipe_private_chat(chat_id, last_id)
    await bot.send_message(
        chat_id,
        WELCOME_TEXT,
        reply_markup=get_main_reply_kb(),
        parse_mode="HTML",
    )


@dp.callback_query(F.data == "admin_stopbot")
async def admin_stopbot_cb(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("Только админ", show_alert=True)
        return
    await callback.answer()
    await _do_stopbot(callback.message, state)


@dp.callback_query(F.data == "admin_startbot")
async def admin_startbot_cb(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("Только админ", show_alert=True)
        return
    await callback.answer()
    await _do_startbot(callback.message, state)


@dp.callback_query(F.data == "admin_healthcheck")
async def admin_healthcheck_cb(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Только админ", show_alert=True)
        return
    await callback.answer()
    await _run_healthcheck_for_message(callback.message, full=False)


@dp.callback_query(F.data == "admin_fullcheck")
async def admin_fullcheck_cb(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Только админ", show_alert=True)
        return
    await callback.answer()
    await _run_healthcheck_for_message(callback.message, full=True)


async def notify_staff_owner_changed(
    new_owner_id: int,
    old_owner_id: int,
    *,
    via: str,
) -> None:
    """Уведомляет всех админов и модераторов о смене владельца."""
    uname = ""
    try:
        chat = await bot.get_chat(new_owner_id)
        if getattr(chat, "username", None):
            uname = f" @{chat.username}"
    except Exception:
        pass
    text = (
        "⚠️ <b>Смена владельца бота</b>\n\n"
        f"Новый владелец: <code>{new_owner_id}</code>{uname}\n"
        f"Предыдущий: <code>{old_owner_id}</code>\n"
        f"Способ: {via}\n\n"
        "Если вы не ожидали эту смену — срочно проверьте доступ к боту."
    )
    for sid in get_admins_and_mods_ids():
        try:
            await bot.send_message(sid, text, parse_mode="HTML")
        except Exception as e:
            logger.warning(f"owner-change notify {sid}: {e}")


@dp.message(Command("adminpass"))
async def cmd_adminpass(message: Message, state: FSMContext):
    """
    Восстановление / смена владельца с любого аккаунта:
    /adminpass <OWNER_RECOVERY_PASSWORD из .env>
    """
    parts = (message.text or "").strip().split(maxsplit=1)
    if (
        not OWNER_RECOVERY_PASSWORD
        or len(parts) < 2
        or parts[1].strip() != OWNER_RECOVERY_PASSWORD
    ):
        # не светим пароль и не подтверждаем формат чужим
        await message.answer("❌ Неверный пароль.")
        return
    new_id = int(message.from_user.id)
    old_id = get_owner_id()
    if new_id == old_id:
        await message.answer("ℹ️ Вы уже являетесь владельцем бота.")
        return
    set_owner_id(new_id)
    # новый владелец не должен числиться как мод/врем/пост. админ
    try:
        conn = get_db_connection()
        conn.execute("DELETE FROM moderators WHERE mod_id=?", (new_id,))
        conn.execute("DELETE FROM temp_admins WHERE user_id=?", (new_id,))
        conn.execute("DELETE FROM permanent_admins WHERE user_id=?", (new_id,))
        conn.commit()
        conn.close()
    except Exception as e:
        logger.warning(f"adminpass cleanup: {e}")
    await state.clear()
    await message.answer(
        "✅ <b>Вы назначены владельцем бота</b>\n\n"
        f"ID: <code>{new_id}</code>\n"
        "Откройте панель: /admin",
        parse_mode="HTML",
    )
    logger.warning(
        "OWNER CHANGED via /adminpass: %s → %s", old_id, new_id
    )
    await notify_staff_owner_changed(
        new_id,
        old_id,
        via="<code>/adminpass</code>",
    )


# ─── Рассылка всем / временная админка /mute ───────────────────────────────


@dp.callback_query(F.data == "admin_broadcast")
async def admin_broadcast_start(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("Только для админа", show_alert=True)
        return
    await callback.answer()
    await state.set_state(BotStates.waiting_broadcast_content)
    await callback.message.answer(
        "📢 <b>Рассылка всем пользователям</b>\n\n"
        "Отправьте текст или медиа (фото/видео/документ) с подписью — "
        "сообщение будет скопировано всем, кто когда-либо писал боту.\n\n"
        "После рассылки появится кнопка удаления у всех получателей.\n"
        "Отмена: /admin",
        parse_mode="HTML",
    )


@dp.message(StateFilter(BotStates.waiting_broadcast_content), Command("admin"))
async def broadcast_cancel_via_admin(message: Message, state: FSMContext):
    await cmd_admin(message, state)


@dp.message(StateFilter(BotStates.waiting_broadcast_content))
async def admin_broadcast_send(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        await state.clear()
        return
    if message.text and message.text.startswith("/"):
        await message.answer(
            "Сейчас нужна рассылка (текст/медиа), не команда.\n"
            "Отмена меню: /admin"
        )
        return
    admin_id = message.from_user.id
    preview = (message.text or message.caption or "[медиа]")[:120]
    user_ids = [uid for uid in iter_all_user_ids() if uid != admin_id]
    if not user_ids:
        await state.clear()
        await state.set_state(BotStates.waiting_admin_cmd)
        await message.answer(
            "⚠️ В базе нет пользователей для рассылки.",
            reply_markup=admin_panel_kb(admin_id),
        )
        return

    status = await message.answer(
        f"⏳ Рассылка… 0/{len(user_ids)}",
        parse_mode="HTML",
    )
    bid = create_broadcast_record(admin_id, preview)
    deliveries: list[tuple[int, int]] = []
    ok = 0
    fail = 0
    src_chat = message.chat.id
    src_mid = message.message_id

    for i, uid in enumerate(user_ids, 1):
        try:
            copied = await bot.copy_message(
                chat_id=uid,
                from_chat_id=src_chat,
                message_id=src_mid,
            )
            deliveries.append((uid, int(copied.message_id)))
            ok += 1
        except Exception as e:
            fail += 1
            logger.warning(f"broadcast to {uid} failed: {e}")
        if i % 25 == 0 or i == len(user_ids):
            try:
                await status.edit_text(
                    f"⏳ Рассылка… {i}/{len(user_ids)} (✅{ok} ❌{fail})",
                    parse_mode="HTML",
                )
            except Exception:
                pass
        await asyncio.sleep(0.035)

    save_broadcast_deliveries(bid, deliveries)
    await state.clear()
    await state.set_state(BotStates.waiting_admin_cmd)

    del_kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🗑 Удалить это сообщение у всех",
                    callback_data=f"bcast_del_{bid}",
                )
            ]
        ]
    )
    try:
        await status.delete()
    except Exception:
        pass
    await message.answer(
        f"✅ <b>Рассылка #{bid} завершена</b>\n"
        f"Доставлено: <b>{ok}</b>\n"
        f"Ошибок: <b>{fail}</b>\n\n"
        f"Превью: <i>{preview}</i>\n\n"
        "Кнопкой ниже можно удалить это сообщение у всех, кому оно ушло.",
        reply_markup=del_kb,
        parse_mode="HTML",
    )
    await message.answer(
        _admin_home_text(admin_id),
        reply_markup=admin_panel_kb(admin_id),
        parse_mode="HTML",
    )


@dp.callback_query(F.data.startswith("bcast_del_"))
async def admin_broadcast_delete(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Только для админа", show_alert=True)
        return
    raw = (callback.data or "").replace("bcast_del_", "", 1)
    if not raw.isdigit():
        await callback.answer("Некорректный id", show_alert=True)
        return
    bid = int(raw)
    rows = load_broadcast_deliveries(bid)
    if not rows:
        await callback.answer("Нечего удалять / уже удалено", show_alert=True)
        return
    await callback.answer("Удаляю…")
    deleted = 0
    for uid, mid in rows:
        try:
            await bot.delete_message(uid, mid)
            deleted += 1
        except Exception:
            pass
        await asyncio.sleep(0.025)
    conn = get_db_connection()
    conn.execute(
        "DELETE FROM broadcast_deliveries WHERE broadcast_id=?", (bid,)
    )
    conn.commit()
    conn.close()
    try:
        await callback.message.edit_text(
            f"🗑 Рассылка #{bid}: удалено у <b>{deleted}</b> из {len(rows)} получателей.",
            parse_mode="HTML",
        )
    except Exception:
        await callback.message.answer(
            f"🗑 Рассылка #{bid}: удалено у {deleted} из {len(rows)}.",
        )


@dp.callback_query(F.data == "admin_temp_admin")
async def admin_temp_admin_start(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("Только для админа", show_alert=True)
        return
    await callback.answer()
    await state.set_state(BotStates.waiting_temp_admin_user)
    await callback.message.answer(
        "⏱ <b>Временная админка</b>\n\n"
        "Отправьте @username или числовой ID пользователя.\n"
        "Отмена: /admin",
        parse_mode="HTML",
    )


@dp.message(StateFilter(BotStates.waiting_temp_admin_user), Command("admin"))
@dp.message(StateFilter(BotStates.waiting_temp_admin_minutes), Command("admin"))
async def temp_admin_cancel_via_admin(message: Message, state: FSMContext):
    await cmd_admin(message, state)


@dp.message(StateFilter(BotStates.waiting_temp_admin_user), F.text)
async def admin_temp_admin_user(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        await state.clear()
        return
    uid, uname = await resolve_user_ref(message.text or "")
    if uid is None:
        await message.answer(
            "❌ Пользователь не найден. Пришлите @username или ID ещё раз."
        )
        return
    if is_owner(uid):
        await message.answer("❌ Нельзя выдать временную админку владельцу.")
        return
    if is_permanent_admin(uid):
        await message.answer("❌ У пользователя уже постоянная админка.")
        return
    await state.update_data(temp_admin_uid=uid, temp_admin_uname=uname)
    await state.set_state(BotStates.waiting_temp_admin_minutes)
    tag = f"@{uname}" if uname else str(uid)
    await message.answer(
        f"Пользователь: <b>{tag}</b> (<code>{uid}</code>)\n\n"
        "На сколько <b>минут</b> выдать полную админку? (число)",
        parse_mode="HTML",
    )


@dp.message(StateFilter(BotStates.waiting_temp_admin_minutes), F.text)
async def admin_temp_admin_minutes(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        await state.clear()
        return
    raw = (message.text or "").strip()
    if not raw.isdigit() or int(raw) < 1:
        await message.answer("❌ Введите целое число минут (≥ 1).")
        return
    minutes = int(raw)
    if minutes > 60 * 24 * 30:
        await message.answer("❌ Максимум 43200 минут (30 суток).")
        return
    data = await state.get_data()
    uid = data.get("temp_admin_uid")
    uname = data.get("temp_admin_uname")
    if not uid:
        await state.clear()
        await message.answer("⚠️ Сессия сброшена. Откройте /admin заново.")
        return
    expires_at = grant_temp_admin(
        int(uid), minutes, message.from_user.id, uname
    )
    await state.clear()
    await state.set_state(BotStates.waiting_admin_cmd)
    until = datetime.fromtimestamp(expires_at).strftime("%d.%m.%Y %H:%M")
    tag = f"@{uname}" if uname else str(uid)
    await message.answer(
        f"✅ Временная админка выдана <b>{tag}</b> "
        f"(<code>{uid}</code>) на <b>{minutes}</b> мин.\n"
        f"До: <b>{until}</b>\n"
        f"Команда: /admin",
        parse_mode="HTML",
        reply_markup=admin_panel_kb(message.from_user.id),
    )
    try:
        await bot.send_message(
            int(uid),
            f"⏱ Вам выдана <b>временная админка</b> на <b>{minutes}</b> мин "
            f"(до {until}).\nКоманда: /admin",
            parse_mode="HTML",
        )
    except Exception:
        pass


@dp.message(Command("mute"))
async def cmd_mute_start(message: Message, state: FSMContext):
    """Короткое ограничение доступа к боту (мод + админ)."""
    if not is_staff(message.from_user.id):
        return
    await state.set_state(BotStates.waiting_mute_user)
    await message.answer(
        "🚫 <b>/mute</b> — ограничение бота\n\n"
        "Отправьте @username или ID пользователя.\n"
        "Отмена: /admin",
        parse_mode="HTML",
    )


@dp.message(StateFilter(BotStates.waiting_mute_user), Command("admin"))
@dp.message(StateFilter(BotStates.waiting_mute_minutes), Command("admin"))
@dp.message(StateFilter(BotStates.waiting_mute_reason), Command("admin"))
async def mute_cancel_via_admin(message: Message, state: FSMContext):
    await cmd_admin(message, state)


@dp.message(StateFilter(BotStates.waiting_mute_user), F.text)
async def mute_got_user(message: Message, state: FSMContext):
    if not is_staff(message.from_user.id):
        await state.clear()
        return
    uid, uname = await resolve_user_ref(message.text or "")
    if uid is None:
        await message.answer("❌ Пользователь не найден. @username или ID.")
        return
    if is_owner(uid):
        await message.answer("❌ Нельзя ограничить создателя бота.")
        return
    if is_admin(uid) and not is_owner(message.from_user.id):
        await message.answer("❌ Модератор не может ограничить админа.")
        return
    if uid == message.from_user.id:
        await message.answer("❌ Нельзя ограничить самого себя.")
        return
    await state.update_data(mute_uid=uid, mute_uname=uname)
    await state.set_state(BotStates.waiting_mute_minutes)
    tag = f"@{uname}" if uname else str(uid)
    await message.answer(
        f"Цель: <b>{tag}</b> (<code>{uid}</code>)\n\n"
        "На сколько <b>минут</b> ограничить доступ к боту?",
        parse_mode="HTML",
    )


@dp.message(StateFilter(BotStates.waiting_mute_minutes), F.text)
async def mute_got_minutes(message: Message, state: FSMContext):
    if not is_staff(message.from_user.id):
        await state.clear()
        return
    raw = (message.text or "").strip()
    if not raw.isdigit() or int(raw) < 1:
        await message.answer("❌ Введите целое число минут (≥ 1).")
        return
    minutes = int(raw)
    if minutes > 60 * 24 * 30:
        await message.answer("❌ Максимум 43200 минут (30 суток).")
        return
    await state.update_data(mute_minutes=minutes)
    await state.set_state(BotStates.waiting_mute_reason)
    skip_kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Без причины",
                    callback_data="mute_skip_reason",
                )
            ]
        ]
    )
    await message.answer(
        f"Минут: <b>{minutes}</b>\n\n"
        "Напишите причину ограничения или нажмите кнопку:",
        reply_markup=skip_kb,
        parse_mode="HTML",
    )


async def _apply_mute(
    actor_id: int,
    target_uid: int,
    target_uname: str | None,
    minutes: int,
    reason: str | None,
    reply_target: Message,
) -> None:
    expires_at = set_user_mute(target_uid, minutes, actor_id, reason)
    until = datetime.fromtimestamp(expires_at).strftime("%d.%m.%Y %H:%M")
    tag = f"@{target_uname}" if target_uname else str(target_uid)
    reason_s = (reason or "").strip() or "не указана"
    dur = format_mute_duration(minutes * 60)
    await reply_target.answer(
        f"🚫 Ограничение для <b>{tag}</b> (<code>{target_uid}</code>)\n"
        f"На <b>{dur}</b> (до {until}).\n"
        f"Причина: <b>{reason_s}</b>",
        parse_mode="HTML",
    )
    try:
        await bot.send_message(
            target_uid,
            format_mute_block_text(minutes * 60, reason),
            parse_mode="HTML",
        )
    except Exception:
        pass


async def _do_unmute(
    actor_id: int,
    target_uid: int,
    target_uname: str | None,
    reply_target: Message,
) -> None:
    had = clear_user_mute(target_uid, cancel_task=True)
    tag = f"@{target_uname}" if target_uname else str(target_uid)
    if not had:
        await reply_target.answer(
            f"ℹ️ У <b>{tag}</b> (<code>{target_uid}</code>) нет активного ограничения.",
            parse_mode="HTML",
        )
        return
    await reply_target.answer(
        f"✅ Мут снят с <b>{tag}</b> (<code>{target_uid}</code>).",
        parse_mode="HTML",
    )
    await notify_mute_lifted(target_uid, by_staff=True)


@dp.callback_query(F.data == "mute_skip_reason")
async def mute_skip_reason(callback: CallbackQuery, state: FSMContext):
    if not is_staff(callback.from_user.id):
        await callback.answer()
        return
    if await state.get_state() != BotStates.waiting_mute_reason.state:
        await callback.answer("Сессия устарела", show_alert=True)
        return
    data = await state.get_data()
    uid = data.get("mute_uid")
    uname = data.get("mute_uname")
    minutes = data.get("mute_minutes")
    if not uid or not minutes:
        await state.clear()
        await callback.answer("Сессия сброшена", show_alert=True)
        return
    await callback.answer()
    await state.clear()
    await _apply_mute(
        callback.from_user.id,
        int(uid),
        uname,
        int(minutes),
        None,
        callback.message,
    )


@dp.message(StateFilter(BotStates.waiting_mute_reason), F.text)
async def mute_got_reason(message: Message, state: FSMContext):
    if not is_staff(message.from_user.id):
        await state.clear()
        return
    reason = (message.text or "").strip()
    if len(reason) > 400:
        await message.answer("❌ Причина слишком длинная (макс. 400).")
        return
    data = await state.get_data()
    uid = data.get("mute_uid")
    uname = data.get("mute_uname")
    minutes = data.get("mute_minutes")
    if not uid or not minutes:
        await state.clear()
        await message.answer("⚠️ Сессия сброшена.")
        return
    await state.clear()
    await _apply_mute(
        message.from_user.id,
        int(uid),
        uname,
        int(minutes),
        reason,
        message,
    )


@dp.message(Command("unmute"))
async def cmd_unmute(message: Message, state: FSMContext):
    """Снятие ограничения /mute (мод + админ)."""
    if not is_staff(message.from_user.id):
        return
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) >= 2:
        uid, uname = await resolve_user_ref(parts[1])
        if uid is None:
            await message.answer("❌ Пользователь не найден. @username или ID.")
            return
        await state.clear()
        await _do_unmute(message.from_user.id, uid, uname, message)
        return
    await state.set_state(BotStates.waiting_unmute_user)
    await message.answer(
        "✅ <b>/unmute</b> — снятие ограничения\n\n"
        "Отправьте @username или ID (или сразу: <code>/unmute @user</code>).\n"
        "Отмена: /admin",
        parse_mode="HTML",
    )


@dp.message(StateFilter(BotStates.waiting_unmute_user), Command("admin"))
async def unmute_cancel_via_admin(message: Message, state: FSMContext):
    await cmd_admin(message, state)


@dp.message(StateFilter(BotStates.waiting_unmute_user), F.text)
async def unmute_got_user(message: Message, state: FSMContext):
    if not is_staff(message.from_user.id):
        await state.clear()
        return
    uid, uname = await resolve_user_ref(message.text or "")
    if uid is None:
        await message.answer("❌ Пользователь не найден. @username или ID.")
        return
    await state.clear()
    await _do_unmute(message.from_user.id, uid, uname, message)


def _build_users_report_xlsx(report_path: str) -> None:
    """Sync: собирает DataFrame'ы и пишет xlsx (вызывать через run_cpu / to_thread)."""
    conn = get_db_connection()
    sponsors_q = """
        SELECT channel_id, title, channel_url, clicks_count
        FROM sponsors
        ORDER BY clicks_count DESC, title
    """
    mods_q = "SELECT mod_id FROM moderators ORDER BY mod_id"
    try:
        df_users = build_users_dataframe(conn)
        df_subs = build_subscriptions_dataframe(conn)
        df_sp = pd.read_sql_query(sponsors_q, conn)
        df_mods = pd.read_sql_query(mods_q, conn)
    finally:
        conn.close()
    df_sp.columns = ["Channel ID", "Название", "URL", "Клики / подписки"]
    df_mods.columns = ["Moderator Telegram ID"]
    with pd.ExcelWriter(report_path, engine="openpyxl") as writer:
        df_users.to_excel(writer, sheet_name="Пользователи", index=False)
        df_subs.to_excel(writer, sheet_name="Подписки", index=False)
        df_sp.to_excel(writer, sheet_name="Каналы", index=False)
        df_mods.to_excel(writer, sheet_name="Модераторы", index=False)


@dp.callback_query(F.data == "admin_export_excel")
async def admin_export_excel(callback: CallbackQuery):
    if not is_owner(callback.from_user.id):
        await callback.answer("Только для владельца", show_alert=True)
        return
    await callback.answer("Формирую отчёт…")

    # Живая перепроверка подписок перед выгрузкой (актуальный get_chat_member)
    async with db_pool.acquire() as conn_pre:
        cur_pre = await conn_pre.execute("SELECT user_id FROM users")
        user_ids = [int(r[0]) for r in await cur_pre.fetchall()]
        await cur_pre.close()
    for uid in user_ids:
        try:
            await sync_user_subscriptions(uid)
        except Exception as e:
            logger.warning(f"export sync subscriptions user={uid}: {e}")

    report_path = os.path.join(BASE_DIR, "users_report.xlsx")
    try:
        # pandas + openpyxl (to_excel) — тяжёлые, уходят в thread pool со своим sqlite-соединением
        await run_cpu(_build_users_report_xlsx, report_path)
        await callback.message.answer_document(
            document=FSInputFile(report_path, filename="users_report.xlsx"),
            caption=(
                "📄 Выгрузка IZNANKA:\n"
                "• «Пользователи» — активность и бизнесы\n"
                "• «Подписки» — статус по каждому спонсор-каналу"
            ),
        )
    except Exception as e:
        logger.error(f"Excel export failed: {e}", exc_info=True)
        await callback.message.answer(f"❌ Ошибка выгрузки Excel: {e}")
    finally:
        if os.path.exists(report_path):
            try:
                os.remove(report_path)
            except OSError:
                pass


async def _send_next_pending_suggestion(target_message: Message, staff_id: int) -> None:
    """Показывает следующую pending-предложку или пишет, что очередь пуста."""
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute(
        """
        SELECT id, user_id, username, biz_id, cat_name, file_path, server_name
        FROM suggested_finances
        WHERE status='pending'
        ORDER BY id ASC
        LIMIT 1
        """
    )
    row = cur.fetchone()
    conn.close()
    if not row:
        await target_message.answer(
            "Пакет предложек пуст!",
            reply_markup=admin_panel_kb(staff_id),
        )
        return
    sug_id, user_id, username, biz_id, cat_name, file_path, server_name = row
    server_label = server_name or "—"
    caption = (
        "🚀 <b>НОВАЯ ПРЕДЛОЖКА ОТ ИГРОКА</b>\n\n"
        f"• Отправитель: @{username}\n"
        f"• Категория: {cat_name}\n"
        f"• Бизнес: №{biz_id}\n"
        f"• Игровой сервер: 🌍 <b>{server_label}</b>"
    )
    # Предупреждение, если в основной базе финки на этот ID ещё нет
    if cat_name and not has_finance_stats(int(biz_id), cat_name):
        caption += (
            "\n\n"
            "<b>⚠️ Внимание: в базе данных на этот бизнес финки нет!</b>"
        )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="✅ Добавить финку", callback_data=f"approve_main_{sug_id}"),
            InlineKeyboardButton(text="💾 Сохранить по серверам", callback_data=f"approve_server_{sug_id}"),
            InlineKeyboardButton(text="❌ Удалить предложку", callback_data=f"reject_fin_{sug_id}"),
        ],
        [InlineKeyboardButton(text="🔙 В админ-панель", callback_data="admin_panel_back")],
    ])
    if file_path and os.path.exists(file_path):
        await target_message.answer_photo(
            photo=FSInputFile(file_path),
            caption=caption,
            reply_markup=kb,
            parse_mode="HTML",
        )
    else:
        await target_message.answer(
            caption + "\n\n⚠️ Файл предложки не найден на диске.",
            reply_markup=kb,
            parse_mode="HTML",
        )


@dp.callback_query(F.data == "admin_panel_back")
async def admin_panel_back(callback: CallbackQuery, state: FSMContext):
    if not is_staff(callback.from_user.id):
        await callback.answer()
        return
    await state.set_state(BotStates.waiting_admin_cmd)
    try:
        await callback.message.delete()
    except Exception:
        pass
    uid = callback.from_user.id
    await callback.message.answer(
        _admin_home_text(uid),
        reply_markup=admin_panel_kb(uid),
        parse_mode="HTML",
    )
    await callback.answer()


@dp.callback_query(F.data == "admin_moderation")
async def admin_moderation(callback: CallbackQuery):
    if not is_staff(callback.from_user.id):
        await callback.answer()
        return
    await callback.answer()
    await _send_next_pending_suggestion(callback.message, callback.from_user.id)


async def _send_next_ocr_report(target_message: Message, staff_id: int) -> None:
    """Следующая pending OCR-жалоба или сообщение, что очередь пуста."""
    conn = get_db_connection()
    row = conn.execute(
        """
        SELECT id, user_id, username, biz_id, cat_name, location, sub_type,
               best, worst, avg, recalc_count, status, created_at
        FROM finance_ocr_reports
        WHERE status='pending'
        ORDER BY id ASC
        LIMIT 1
        """
    ).fetchone()
    pending_n = conn.execute(
        "SELECT COUNT(*) FROM finance_ocr_reports WHERE status='pending'"
    ).fetchone()[0]
    conn.close()
    if not row:
        await target_message.answer(
            "✅ Очередь жалоб на OCR пуста.",
            reply_markup=admin_panel_kb(staff_id),
        )
        return
    caption = _format_ocr_report_caption(row) + f"\n\n📂 В очереди: <b>{pending_n}</b>"
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Закрыть (сбросить счётчик)",
                    callback_data=f"ocr_resolve_{row[0]}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="➡️ Следующая",
                    callback_data="admin_ocr_reports",
                )
            ],
            [
                InlineKeyboardButton(
                    text="🔙 В админ-панель",
                    callback_data="admin_panel_back",
                )
            ],
        ]
    )
    await target_message.answer(caption, reply_markup=kb, parse_mode="HTML")


@dp.callback_query(F.data == "admin_ocr_reports")
async def admin_ocr_reports(callback: CallbackQuery):
    if not is_staff(callback.from_user.id):
        await callback.answer()
        return
    await callback.answer()
    await _send_next_ocr_report(callback.message, callback.from_user.id)


@dp.callback_query(F.data.startswith("ocr_resolve_"))
async def admin_ocr_resolve(callback: CallbackQuery):
    if not is_staff(callback.from_user.id):
        await callback.answer()
        return
    report_id = int(callback.data.replace("ocr_resolve_", ""))
    ok = resolve_ocr_report(report_id)
    if not ok:
        await callback.answer("Уже закрыто или не найдено", show_alert=True)
        return
    await callback.answer("Закрыто, счётчик сброшен")
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    try:
        await callback.message.reply(
            f"✅ Жалоба <code>{report_id}</code> закрыта. Счётчик перерасчётов сброшен.",
            parse_mode="HTML",
        )
    except Exception:
        pass
    await _send_next_ocr_report(callback.message, callback.from_user.id)


def _load_pending_suggestion(sug_id: int):
    """Возвращает (conn, cur, row) или (None, None, None). row: user_id, biz_id, cat_name, file_path, status, server_name."""
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute(
        """
        SELECT user_id, biz_id, cat_name, file_path, status, server_name
        FROM suggested_finances WHERE id=?
        """,
        (sug_id,),
    )
    row = cur.fetchone()
    if not row:
        conn.close()
        return None, None, None
    return conn, cur, row


@dp.callback_query(F.data.startswith("approve_main_"))
async def approve_main_fin(callback: CallbackQuery):
    """В основную базу finances/{sub}/{biz_id}.png."""
    if not is_staff(callback.from_user.id):
        await callback.answer()
        return
    sug_id = int(callback.data.replace("approve_main_", ""))
    conn, cur, row = _load_pending_suggestion(sug_id)
    if not row:
        await callback.answer("Запись не найдена", show_alert=True)
        return
    user_id, biz_id, cat_name, file_path, status, server_name = row
    if status != "pending":
        conn.close()
        await callback.answer("Уже обработано", show_alert=True)
        return

    sub_folder = SUBDIRS_MAP.get(cat_name, "")
    dest_dir = os.path.join(FINANCES_DIR, sub_folder) if sub_folder else FINANCES_DIR
    os.makedirs(dest_dir, exist_ok=True)
    dest_path = os.path.join(dest_dir, f"{biz_id}.png")
    try:
        if file_path and os.path.exists(file_path):
            if os.path.exists(dest_path):
                os.remove(dest_path)
            shutil.move(file_path, dest_path)
        else:
            conn.close()
            await callback.answer("Файл предложки отсутствует", show_alert=True)
            return
    except Exception as e:
        conn.close()
        logger.error(f"approve_main move failed: {e}", exc_info=True)
        await callback.answer(f"Ошибка переноса: {e}", show_alert=True)
        return

    cur.execute(
        "UPDATE suggested_finances SET status='approved_main', file_path=? WHERE id=?",
        (dest_path, sug_id),
    )
    conn.commit()
    conn.close()

    try:
        await bot.send_message(
            user_id,
            "🎉 <b>ОТЛИЧНЫЕ НОВОСТИ! ФИНКА ОБНОВЛЕНА В БОТЕ!</b>\n\n"
            f"Ваша предложенная финка для бизнеса №{biz_id} успешно прошла модерацию "
            "и внесена в общую базу навигатора. Вы можете прямо сейчас проверить её "
            "актуальность через поиск или калькулятор 🧮! Спасибо за ваш вклад!",
            parse_mode="HTML",
        )
    except Exception as e:
        logger.warning(f"Не удалось уведомить user {user_id}: {e}")

    try:
        await callback.message.delete()
    except Exception:
        pass
    await callback.answer("Добавлено в основную базу")
    await _send_next_pending_suggestion(callback.message, callback.from_user.id)


@dp.callback_query(F.data.startswith("approve_server_"))
async def approve_server_fin(callback: CallbackQuery):
    """Копия в servera/{SERVER}/{biz_id}.png."""
    if not is_staff(callback.from_user.id):
        await callback.answer()
        return
    sug_id = int(callback.data.replace("approve_server_", ""))
    conn, cur, row = _load_pending_suggestion(sug_id)
    if not row:
        await callback.answer("Запись не найдена", show_alert=True)
        return
    user_id, biz_id, cat_name, file_path, status, server_name = row
    if status != "pending":
        conn.close()
        await callback.answer("Уже обработано", show_alert=True)
        return
    if not server_name or str(server_name).upper() not in SERVERS_SET:
        conn.close()
        await callback.answer(
            "Не указан сервер в заявке — попросите игрока отправить предложку заново с сервером",
            show_alert=True,
        )
        return
    server_name = str(server_name).upper()
    src = os.path.abspath(file_path) if file_path else ""
    if not src or not os.path.exists(src):
        conn.close()
        await callback.answer("Файл предложки отсутствует на диске", show_alert=True)
        return

    dest_dir = os.path.join(BASE_DIR, SERVERS_DIR, server_name)
    os.makedirs(dest_dir, exist_ok=True)
    dest_path = os.path.join(dest_dir, f"{biz_id}.png")
    try:
        if os.path.exists(dest_path):
            os.remove(dest_path)
        try:
            img = Image.open(src).convert("RGB")
            img.save(dest_path, format="PNG")
        except Exception:
            shutil.copy2(src, dest_path)
        try:
            os.remove(src)
        except OSError:
            pass
        if not os.path.exists(dest_path):
            raise RuntimeError("файл не появился после копирования")
        logger.info(f"[approve_server] saved {dest_path}")
    except Exception as e:
        conn.close()
        logger.error(f"approve_server copy failed: {e}", exc_info=True)
        await callback.answer(f"Ошибка сохранения: {e}", show_alert=True)
        return

    cur.execute(
        "UPDATE suggested_finances SET status='approved_server', file_path=? WHERE id=?",
        (dest_path, sug_id),
    )
    conn.commit()
    conn.close()

    try:
        await bot.send_message(
            user_id,
            "📸 <b>УВЕДОМЛЕНИЕ: ФОТО ПОПАЛО В АРХИВ СЕРВЕРОВ!</b>\n\n"
            f"Ваш скриншот финки бизнеса №{biz_id} для сервера 🌍 <b>{server_name}</b> "
            "успешно одобрен администрацией и помещен в официальный архив серверов "
            "Нижегородской области. Благодарим за помощь в развитии проекта!",
            parse_mode="HTML",
        )
    except Exception as e:
        logger.warning(f"Не удалось уведомить user {user_id}: {e}")

    try:
        await callback.message.delete()
    except Exception:
        pass
    await callback.answer(f"Сохранено в {server_name}")
    await _send_next_pending_suggestion(callback.message, callback.from_user.id)


@dp.callback_query(F.data.startswith("reject_fin_"))
async def reject_fin(callback: CallbackQuery, state: FSMContext):
    """Не удаляет сразу — запрашивает причину отказа у модератора."""
    if not is_staff(callback.from_user.id):
        await callback.answer()
        return
    sug_id = int(callback.data.replace("reject_fin_", ""))
    conn, cur, row = _load_pending_suggestion(sug_id)
    if not row:
        await callback.answer("Запись не найдена", show_alert=True)
        return
    user_id, biz_id, cat_name, file_path, status, server_name = row
    conn.close()
    if status != "pending":
        await callback.answer("Уже обработано", show_alert=True)
        return

    await state.set_state(BotStates.waiting_reject_reason)
    await state.update_data(
        reject_suggest_id=sug_id,
        reject_user_id=user_id,
        reject_biz_id=biz_id,
        reject_file_path=file_path,
        reject_admin_chat_id=callback.message.chat.id,
        reject_admin_suggest_msg_id=callback.message.message_id,
    )
    silent_kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🗑️ Удалить без причины",
                    callback_data=f"reject_silent_{sug_id}",
                )
            ]
        ]
    )
    await callback.message.answer(
        "📝 <b>УКАЖИТЕ ПРИЧИНУ ОТКЛОНЕНИЯ:</b>\n\n"
        "Введите текст причины, почему данный скриншот отклонен "
        "(например: 'Скриншот обрезан', 'Не видно номер бизнеса', 'Старая дата финки'):",
        reply_markup=silent_kb,
        parse_mode="HTML",
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("reject_silent_"))
async def reject_fin_silent(callback: CallbackQuery, state: FSMContext):
    """Мгновенное отклонение без причины и без уведомления пользователю."""
    if not is_staff(callback.from_user.id):
        await callback.answer()
        return
    sug_id = int(callback.data.replace("reject_silent_", ""))
    data = await state.get_data()
    # защита: кнопка только для текущей сессии отказа
    if data.get("reject_suggest_id") is not None and int(data["reject_suggest_id"]) != sug_id:
        await callback.answer("Это не текущая заявка", show_alert=True)
        return

    conn, cur, row = _load_pending_suggestion(sug_id)
    if not row:
        await callback.answer("Запись не найдена", show_alert=True)
        await state.set_state(BotStates.waiting_admin_cmd)
        return
    _user_id, _biz_id, _cat_name, file_path, status, _server_name = row
    if status != "pending":
        conn.close()
        await callback.answer("Уже обработано", show_alert=True)
        await state.set_state(BotStates.waiting_admin_cmd)
        return

    cur.execute("UPDATE suggested_finances SET status='rejected' WHERE id=?", (sug_id,))
    conn.commit()
    conn.close()

    if file_path and os.path.exists(file_path):
        try:
            os.remove(file_path)
        except OSError:
            pass

    chat_id = data.get("reject_admin_chat_id") or callback.message.chat.id
    suggest_msg_id = data.get("reject_admin_suggest_msg_id")
    # убираем карточку предложки и сообщение с запросом причины
    for mid in (suggest_msg_id, callback.message.message_id):
        if mid is None:
            continue
        try:
            await bot.delete_message(chat_id=chat_id, message_id=int(mid))
        except Exception:
            pass

    await state.set_state(BotStates.waiting_admin_cmd)
    await state.update_data(
        reject_suggest_id=None,
        reject_user_id=None,
        reject_biz_id=None,
        reject_file_path=None,
        reject_admin_chat_id=None,
        reject_admin_suggest_msg_id=None,
    )
    await callback.answer("Удалено без уведомления")

    # callback.message удалён — шлём следующую предложку напрямую в чат
    class _ChatTarget:
        async def answer(self, *args, **kwargs):
            return await bot.send_message(chat_id, *args, **kwargs)

        async def answer_photo(self, *args, **kwargs):
            return await bot.send_photo(chat_id, *args, **kwargs)

    await _send_next_pending_suggestion(_ChatTarget(), callback.from_user.id)


@dp.message(StateFilter(BotStates.waiting_reject_reason), F.text)
async def process_reject_reason(message: Message, state: FSMContext):
    if not is_staff(message.from_user.id):
        return
    if await handle_reply_menu_text(message, state):
        return
    reason = (message.text or "").strip()
    if not reason:
        await message.answer("⚠️ Причина не может быть пустой. Введите текст отказа:")
        return
    if len(reason) > 500:
        await message.answer("⚠️ Слишком длинный текст. Сократите причину до 500 символов:")
        return

    data = await state.get_data()
    sug_id = data.get("reject_suggest_id")
    user_id = data.get("reject_user_id")
    biz_id = data.get("reject_biz_id")
    file_path = data.get("reject_file_path")
    if sug_id is None or user_id is None or biz_id is None:
        await state.set_state(BotStates.waiting_admin_cmd)
        await message.answer("⚠️ Сессия отказа сброшена. Откройте модерацию заново.")
        return

    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute(
        "SELECT status, file_path FROM suggested_finances WHERE id=?",
        (int(sug_id),),
    )
    row = cur.fetchone()
    if not row or row[0] != "pending":
        conn.close()
        await state.set_state(BotStates.waiting_admin_cmd)
        await message.answer("⚠️ Заявка уже обработана.")
        await _send_next_pending_suggestion(message, message.from_user.id)
        return

    file_path = file_path or row[1]
    cur.execute("UPDATE suggested_finances SET status='rejected' WHERE id=?", (int(sug_id),))
    conn.commit()
    conn.close()

    if file_path and os.path.exists(file_path):
        try:
            os.remove(file_path)
        except OSError:
            pass

    try:
        await bot.send_message(
            int(user_id),
            f"❌ <b>Ваша предложка финки бизнеса №{biz_id} была отклонена модератором!</b>\n\n"
            f"⚠️ <b>Причина отказа:</b> {reason}\n\n"
            "💡 <i>Вы можете сделать новый, четкий скриншот и предложить его заново "
            "через Личный Профиль.</i>",
            parse_mode="HTML",
        )
    except Exception as e:
        logger.warning(f"Не удалось уведомить user {user_id}: {e}")

    await state.set_state(BotStates.waiting_admin_cmd)
    await state.update_data(
        reject_suggest_id=None,
        reject_user_id=None,
        reject_biz_id=None,
        reject_file_path=None,
        reject_admin_chat_id=None,
        reject_admin_suggest_msg_id=None,
    )
    await message.answer("✅ Заявка успешно отклонена!")
    await _send_next_pending_suggestion(message, message.from_user.id)


# ----- Управление штатом / спонсорами / проверка подписки -----

def _staff_list_text_and_kb(viewer_id: int | None = None) -> tuple[str, InlineKeyboardMarkup]:
    owner_id = get_owner_id()
    perm = list_permanent_admins()
    temps = list_temp_admins()
    conn = get_db_connection()
    mods = [r[0] for r in conn.execute("SELECT mod_id FROM moderators ORDER BY mod_id").fetchall()]
    conn.close()

    lines = [f"👑 <b>Владелец:</b> <code>{owner_id}</code>", ""]
    if perm:
        lines.append("<b>Постоянные админы:</b>")
        for uid, uname in perm:
            tag = f" @{uname}" if uname else ""
            lines.append(f"• <code>{uid}</code>{tag}")
        lines.append("")
    else:
        lines.append("<b>Постоянные админы:</b> нет\n")
    if temps:
        lines.append("<b>Временные админы:</b>")
        for uid, uname, exp in temps:
            until = datetime.fromtimestamp(exp).strftime("%d.%m %H:%M")
            tag = f" @{uname}" if uname else ""
            lines.append(f"• <code>{uid}</code>{tag} (до {until})")
        lines.append("")
    else:
        lines.append("<b>Временные админы:</b> нет\n")
    if mods:
        lines.append("<b>Модераторы:</b>")
        lines.extend(f"• <code>{mid}</code>" for mid in mods)
    else:
        lines.append("<b>Модераторы:</b> нет")

    text = "👥 <b>УПРАВЛЕНИЕ ШТАТОМ</b>\n\n" + "\n".join(lines)

    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(text="⏱ Выдать временную админку", callback_data="admin_temp_admin")],
        [InlineKeyboardButton(text="➕ Добавить модератора", callback_data="add_mod")],
    ]
    if viewer_id is not None and is_owner(viewer_id):
        rows.insert(
            1,
            [
                InlineKeyboardButton(
                    text="👑 Добавить постоянного админа",
                    callback_data="admin_add_perm",
                )
            ],
        )
        for uid, _uname in perm:
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"Снять пост. админа [{uid}]",
                        callback_data=f"del_perm_{uid}",
                    )
                ]
            )
    for uid, _uname, _exp in temps:
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"Снять врем. админа [{uid}]",
                    callback_data=f"del_temp_{uid}",
                )
            ]
        )
    for mid in mods:
        rows.append(
            [InlineKeyboardButton(text=f"Удалить модератора [{mid}]", callback_data=f"del_mod_{mid}")]
        )
    rows.append([InlineKeyboardButton(text="🔙 Назад", callback_data="admin_panel_back")])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def _sponsors_list_text_and_kb() -> tuple[str, InlineKeyboardMarkup]:
    rows_db = get_all_sponsors()
    if rows_db:
        lines = "\n".join(
            f"• <b>{title}</b> (<code>{cid}</code>) — кликов: <b>{clicks}</b>"
            for cid, _url, title, clicks in rows_db
        )
        text = f"💰 <b>НАСТРОЙКА ПОДПИСОК И ТРЕКЕР</b>\n\n{lines}"
    else:
        text = (
            "💰 <b>НАСТРОЙКА ПОДПИСОК И ТРЕКЕР</b>\n\n"
            "Спонсорских каналов нет. Добавьте канал для обязательной подписки."
        )
    rows = [[InlineKeyboardButton(text="➕ Добавить канал", callback_data="add_sponsor")]]
    for cid, _url, title, _clicks in rows_db:
        rows.append([InlineKeyboardButton(text=f"Удалить [{cid}]", callback_data=f"del_sponsor_{cid}")])
    rows.append([InlineKeyboardButton(text="🔙 Назад", callback_data="admin_panel_back")])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


@dp.callback_query(F.data == "admin_staff")
async def admin_staff(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("Только для админа", show_alert=True)
        return
    text, kb = _staff_list_text_and_kb(callback.from_user.id)
    try:
        await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        await callback.message.answer(text, reply_markup=kb, parse_mode="HTML")
    await callback.answer()


@dp.callback_query(F.data == "add_mod")
async def add_mod_start(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer()
        return
    await state.set_state(BotStates.waiting_add_mod)
    await callback.message.answer(
        "➕ Отправьте <b>числовой Telegram ID</b> нового модератора:",
        parse_mode="HTML",
    )
    await callback.answer()


@dp.message(StateFilter(BotStates.waiting_add_mod), F.text)
async def add_mod_save(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    if await handle_reply_menu_text(message, state):
        return
    raw = (message.text or "").strip()
    if not raw.lstrip("-").isdigit():
        await message.answer("⚠️ Нужен числовой Telegram ID:")
        return
    mod_id = int(raw)
    if is_owner(mod_id) or is_admin(mod_id):
        await message.answer("⚠️ У этого пользователя уже есть админ-доступ.")
        return
    conn = get_db_connection()
    conn.execute("INSERT OR IGNORE INTO moderators (mod_id) VALUES (?)", (mod_id,))
    conn.commit()
    conn.close()
    await state.set_state(BotStates.waiting_admin_cmd)
    text, kb = _staff_list_text_and_kb(message.from_user.id)
    await message.answer(f"✅ Модератор <code>{mod_id}</code> добавлен.", parse_mode="HTML")
    await message.answer(text, reply_markup=kb, parse_mode="HTML")


@dp.callback_query(F.data.startswith("del_mod_"))
async def del_mod(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer()
        return
    mod_id = int(callback.data.replace("del_mod_", ""))
    conn = get_db_connection()
    conn.execute("DELETE FROM moderators WHERE mod_id=?", (mod_id,))
    conn.commit()
    conn.close()
    text, kb = _staff_list_text_and_kb(callback.from_user.id)
    try:
        await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        await callback.message.answer(text, reply_markup=kb, parse_mode="HTML")
    await callback.answer("Удалён")


@dp.callback_query(F.data == "admin_add_perm")
async def admin_add_perm_start(callback: CallbackQuery, state: FSMContext):
    if not is_owner(callback.from_user.id):
        await callback.answer("Только владелец", show_alert=True)
        return
    await callback.answer()
    await state.set_state(BotStates.waiting_perm_admin_user)
    await callback.message.answer(
        "👑 <b>Постоянный админ</b>\n\n"
        "Отправьте @username или числовой ID.\n"
        "Выдать может только владелец. Отмена: /admin",
        parse_mode="HTML",
    )


@dp.message(StateFilter(BotStates.waiting_perm_admin_user), Command("admin"))
async def perm_admin_cancel_via_admin(message: Message, state: FSMContext):
    await cmd_admin(message, state)


@dp.message(StateFilter(BotStates.waiting_perm_admin_user), F.text)
async def admin_add_perm_save(message: Message, state: FSMContext):
    if not is_owner(message.from_user.id):
        await state.clear()
        return
    if await handle_reply_menu_text(message, state):
        return
    uid, uname = await resolve_user_ref(message.text or "")
    if uid is None:
        await message.answer("❌ Пользователь не найден. Пришлите @username или ID.")
        return
    if is_owner(uid):
        await message.answer("❌ Это уже владелец бота.")
        return
    grant_permanent_admin(uid, message.from_user.id, uname)
    # убрать из модераторов — админ выше
    conn = get_db_connection()
    conn.execute("DELETE FROM moderators WHERE mod_id=?", (int(uid),))
    conn.commit()
    conn.close()
    await state.set_state(BotStates.waiting_admin_cmd)
    tag = f"@{uname}" if uname else str(uid)
    await message.answer(
        f"✅ Постоянный админ: <b>{tag}</b> (<code>{uid}</code>)\n"
        f"Команда: /admin",
        parse_mode="HTML",
    )
    text, kb = _staff_list_text_and_kb(message.from_user.id)
    await message.answer(text, reply_markup=kb, parse_mode="HTML")
    try:
        await bot.send_message(
            int(uid),
            "👑 Вам выдан статус <b>постоянного администратора</b>.\n"
            "Команда: /admin",
            parse_mode="HTML",
        )
    except Exception:
        pass


@dp.callback_query(F.data.startswith("del_perm_"))
async def del_perm_admin(callback: CallbackQuery):
    if not is_owner(callback.from_user.id):
        await callback.answer("Только владелец", show_alert=True)
        return
    uid = int(callback.data.replace("del_perm_", ""))
    revoke_permanent_admin(uid)
    text, kb = _staff_list_text_and_kb(callback.from_user.id)
    try:
        await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        await callback.message.answer(text, reply_markup=kb, parse_mode="HTML")
    await callback.answer("Снят")
    try:
        await bot.send_message(
            uid,
            "ℹ️ Статус постоянного администратора снят владельцем бота.",
        )
    except Exception:
        pass


@dp.callback_query(F.data.startswith("del_temp_"))
async def del_temp_admin_cb(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer()
        return
    uid = int(callback.data.replace("del_temp_", ""))
    revoke_temp_admin(uid)
    text, kb = _staff_list_text_and_kb(callback.from_user.id)
    try:
        await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        await callback.message.answer(text, reply_markup=kb, parse_mode="HTML")
    await callback.answer("Снят")
    try:
        await bot.send_message(uid, "ℹ️ Временная админка досрочно снята.")
    except Exception:
        pass


@dp.callback_query(F.data == "admin_sponsors")
async def admin_sponsors(callback: CallbackQuery, state: FSMContext):
    if not is_owner(callback.from_user.id):
        await callback.answer("Только для владельца", show_alert=True)
        return
    text, kb = _sponsors_list_text_and_kb()
    try:
        await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        await callback.message.answer(text, reply_markup=kb, parse_mode="HTML")
    await callback.answer()


@dp.callback_query(F.data == "add_sponsor")
async def add_sponsor_start(callback: CallbackQuery, state: FSMContext):
    if not is_owner(callback.from_user.id):
        await callback.answer("Только для владельца", show_alert=True)
        return
    await state.set_state(BotStates.waiting_add_sponsor_id)
    await callback.message.answer(
        "💰 <b>Шаг 1/3:</b> отправьте <b>ID канала</b> (например <code>-1001234567890</code>). "
        "Бот должен быть админом канала.",
        parse_mode="HTML",
    )
    await callback.answer()


@dp.message(StateFilter(BotStates.waiting_add_sponsor_id), F.text)
async def add_sponsor_id(message: Message, state: FSMContext):
    if not is_owner(message.from_user.id):
        return
    if await handle_reply_menu_text(message, state):
        return
    raw = (message.text or "").strip()
    if not raw.lstrip("-").isdigit():
        await message.answer("⚠️ ID канала должен быть числом, например -100…:")
        return
    await state.update_data(sponsor_channel_id=raw)
    await state.set_state(BotStates.waiting_add_sponsor_url)
    await message.answer("💰 <b>Шаг 2/3:</b> отправьте ссылку на канал (https://t.me/…):", parse_mode="HTML")


@dp.message(StateFilter(BotStates.waiting_add_sponsor_url), F.text)
async def add_sponsor_url(message: Message, state: FSMContext):
    if not is_owner(message.from_user.id):
        return
    if await handle_reply_menu_text(message, state):
        return
    url = (message.text or "").strip()
    if not (url.startswith("http://") or url.startswith("https://") or url.startswith("t.me/")):
        await message.answer("⚠️ Нужна ссылка вида https://t.me/…:")
        return
    if url.startswith("t.me/"):
        url = "https://" + url
    await state.update_data(sponsor_url=url)
    await state.set_state(BotStates.waiting_add_sponsor_title)
    await message.answer("💰 <b>Шаг 3/3:</b> отправьте название кнопки для пользователей:", parse_mode="HTML")


@dp.message(StateFilter(BotStates.waiting_add_sponsor_title), F.text)
async def add_sponsor_title(message: Message, state: FSMContext):
    if not is_owner(message.from_user.id):
        return
    if await handle_reply_menu_text(message, state):
        return
    title = (message.text or "").strip()
    if not title:
        await message.answer("⚠️ Название не может быть пустым:")
        return
    data = await state.get_data()
    channel_id = str(data.get("sponsor_channel_id") or "")
    url = data.get("sponsor_url") or ""
    conn = get_db_connection()
    conn.execute(
        """
        INSERT INTO sponsors (channel_id, channel_url, title, clicks_count)
        VALUES (?, ?, ?, 0)
        ON CONFLICT(channel_id) DO UPDATE SET
            channel_url=excluded.channel_url,
            title=excluded.title
        """,
        (channel_id, url, title),
    )
    conn.commit()
    conn.close()
    await state.set_state(BotStates.waiting_admin_cmd)
    text, kb = _sponsors_list_text_and_kb()
    await message.answer(f"✅ Канал <b>{title}</b> сохранён.", parse_mode="HTML")
    await message.answer(text, reply_markup=kb, parse_mode="HTML")


@dp.callback_query(F.data.startswith("del_sponsor_"))
async def del_sponsor(callback: CallbackQuery):
    if not is_owner(callback.from_user.id):
        await callback.answer("Только для владельца", show_alert=True)
        return
    channel_id = callback.data.replace("del_sponsor_", "", 1)
    conn = get_db_connection()
    conn.execute("DELETE FROM sponsors WHERE channel_id=?", (channel_id,))
    conn.commit()
    conn.close()
    text, kb = _sponsors_list_text_and_kb()
    try:
        await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        await callback.message.answer(text, reply_markup=kb, parse_mode="HTML")
    await callback.answer("Канал удалён")


@dp.callback_query(F.data == "check_subscription")
async def check_subscription(callback: CallbackQuery, state: FSMContext):
    uid = callback.from_user.id
    ensure_user(uid, callback.from_user.username)
    was_missing = set(_sub_gate_missing.get(uid, set()))
    # Полный аудит: get_chat_member по каждому каналу → user_subscriptions
    still_missing = await sync_user_subscriptions(uid)
    still_ids = {str(m[0]) for m in still_missing}
    newly_ok = was_missing - still_ids
    if newly_ok:
        conn = get_db_connection()
        for cid in newly_ok:
            conn.execute(
                "UPDATE sponsors SET clicks_count = COALESCE(clicks_count, 0) + 1 WHERE channel_id=?",
                (cid,),
            )
        conn.commit()
        conn.close()
    if still_missing:
        _sub_gate_missing[uid] = still_ids
        try:
            await callback.message.edit_text(
                "🔒 <b>Подписка ещё не найдена</b>\n\n"
                "Подпишитесь на все каналы ниже и нажмите «🔄 Проверить подписку» снова.",
                reply_markup=build_subscribe_kb(still_missing),
                parse_mode="HTML",
            )
        except Exception:
            await callback.message.answer(
                "🔒 Подписка ещё не подтверждена. Проверьте каналы ниже.",
                reply_markup=build_subscribe_kb(still_missing),
                parse_mode="HTML",
            )
        await callback.answer("Есть неподписанные каналы", show_alert=True)
        return
    _sub_gate_missing.pop(uid, None)
    await callback.answer("Подписка подтверждена ✅", show_alert=True)
    try:
        await callback.message.edit_text(
            "✅ <b>Спасибо за подписку!</b>\n\nДоступ открыт. Нажмите «🔍 Начать поиск» в нижнем меню.",
            parse_mode="HTML",
        )
    except Exception:
        await callback.message.answer(
            "✅ <b>Спасибо за подписку!</b>\n\nДоступ открыт. Нажмите «🔍 Начать поиск».",
            parse_mode="HTML",
        )


@dp.message(F.text, ~F.text.startswith("/"))
async def handle_id_input(message: Message, state: FSMContext):
    # Не перехватывать /admin (и прочие команды) валидатором номеров
    if (message.text or "").strip() == "/admin":
        return

    # Нижнее меню — всегда выше FSM и валидатора номеров
    if message.text in ["🔍 Начать поиск", "👤 Профиль", "📖 Инструкция"]:
        if message.text == "🔍 Начать поиск":
            await state.clear()
            await send_category_menu(message, state)
        elif message.text == "👤 Профиль":
            await state.clear()
            await dbl.ensure_user(message.from_user.id, message.from_user.username)
            profile_text, profile_kb = await build_profile_view_async(message.from_user.id)
            await message.answer(profile_text, reply_markup=profile_kb, parse_mode="HTML")
        elif message.text == "📖 Инструкция":
            await state.clear()
            await message.answer(
                INSTRUCTION_TEXT,
                reply_markup=instruction_inline_kb(),
                parse_mode="HTML",
            )
        return

    current_state = await state.get_state()
    if current_state == BotStates.waiting_suggest_biz_id.state:
        await process_suggest_biz_id(message, state)
        return
    if current_state == BotStates.waiting_suggest_server.state:
        await process_suggest_server(message, state)
        return
    if current_state == BotStates.waiting_suggest_photo.state:
        await process_suggest_photo_not_photo(message, state)
        return
    if current_state == BotStates.waiting_add_biz_id.state:
        await process_add_biz_id(message, state)
        return
    if current_state == BotStates.waiting_add_paid_days.state:
        await process_add_paid_days(message, state)
        return
    if current_state == BotStates.waiting_reject_reason.state:
        await process_reject_reason(message, state)
        return
    if current_state == BotStates.waiting_admin_cmd.state and is_staff(message.from_user.id):
        return
    if current_state in {
        BotStates.waiting_add_mod.state,
        BotStates.waiting_add_sponsor_id.state,
        BotStates.waiting_add_sponsor_url.state,
        BotStates.waiting_add_sponsor_title.state,
        BotStates.waiting_reject_reason.state,
        BotStates.waiting_broadcast_content.state,
        BotStates.waiting_temp_admin_user.state,
        BotStates.waiting_temp_admin_minutes.state,
        BotStates.waiting_perm_admin_user.state,
        BotStates.waiting_mute_user.state,
        BotStates.waiting_mute_minutes.state,
        BotStates.waiting_mute_reason.state,
        BotStates.waiting_unmute_user.state,
    }:
        return

    user_data = await state.get_data()
    category = user_data.get("current_category")
    last_err_msg_id = user_data.get("last_err_msg_id")

    if current_state == BotStates.waiting_compare_id.state:
        await execute_battle(message, state)
        return

    async def _category_nums_html() -> str:
        raw = await dbl.list_ids_by_category(category)
        return ", ".join(
            f"<code>{i}</code>" for i in display_ids_for_category(category, raw)
        )

    if not message.text.strip().isdigit():
        try:
            await message.delete()
            if last_err_msg_id:
                await bot.delete_message(chat_id=message.chat.id, message_id=last_err_msg_id)
        except Exception:
            pass
        ids_str = await _category_nums_html()
        err_msg = await message.answer(
            f"⚠️ Ошибка ввода! Укажите числовой номер.\n📌 НОМЕРА БИЗНЕСА: {ids_str}",
            parse_mode="HTML",
        )
        await state.update_data(last_err_msg_id=err_msg.message_id)
        return

    entered_num = int(message.text.strip())
    biz_id = resolve_entered_biz_id(category, entered_num)

    res_data = await get_biz_card_data_async(biz_id)
    if res_data and res_data[2] != category:
        try:
            await message.delete()
            if last_err_msg_id:
                await bot.delete_message(chat_id=message.chat.id, message_id=last_err_msg_id)
        except Exception:
            pass
        ids_str = await _category_nums_html()
        show_num = format_biz_number(category, entered_num)
        real_cat_name = res_data[2]
        err_msg = await message.answer(
            f"❌ Номер <b>{show_num}</b> не входит в категорию {category}!\n\n"
            f"💡 Этот номер относится к категории: <b>{real_cat_name}</b>.\n\n"
            f"📌 НОМЕРА БИЗНЕСА текущей группы: {ids_str}",
            parse_mode="HTML",
        )
        await state.update_data(last_err_msg_id=err_msg.message_id)
        return

    if not res_data:
        try:
            await message.delete()
            if last_err_msg_id:
                await bot.delete_message(chat_id=message.chat.id, message_id=last_err_msg_id)
        except Exception:
            pass
        ids_str = await _category_nums_html()
        err_msg = await message.answer(
            f"❌ Номер {entered_num} не найден в базе Нижегородской области. Сверьтесь со списком:\n"
            f"📌 НОМЕРА БИЗНЕСА: {ids_str}",
            parse_mode="HTML",
        )
        await state.update_data(last_err_msg_id=err_msg.message_id)
        return

    # Верный ID: чистим списки/ошибки/подсказки, затем шлём карту (карта не удаляется никогда)
    try:
        await message.delete()
    except Exception:
        pass
    await cleanup_temp_nav_messages(message.chat.id, state)

    sub_type, location, cat_name, _ = res_data
    clean_cat = strip_category_emoji(cat_name)
    show_num = format_biz_number(cat_name, biz_id)
    caption = (
        f"🗺️ <b>КАРТА БИЗНЕСА: {clean_cat} (№ {show_num})</b>\n\n"
        f"Объект успешно найден на интерактивной карте проекта Black Russia! 🚀\n\n"
        f"📍 <b>ИНФОРМАЦИЯ О БИЗНЕСЕ:</b>\n\n"
        f"• Тип бизнеса: {sub_type}\n"
        f"• Игровой номер: {show_num}\n"
        f"• Местоположение: {location}"
    )

    try:
        if cat_name == AZS_CATEGORY:
            protected_photo = await run_cpu(
                build_azs_ready_photo, format_biz_number(cat_name, biz_id)
            )
        else:
            pos = await get_biz_map_position_async(biz_id)
            if not pos:
                await message.answer(
                    "⚠️ Координаты этой точки ещё не размечены. "
                    "Администратору нужно запустить <code>map_indexer.py</code>.",
                    parse_mode="HTML",
                )
                return
            protected_photo = await run_cpu(
                build_live_map_photo, biz_id, cat_name, pos[0], pos[1]
            )
    except Exception as e:
        logger.error(f"generate_live_biz_map #{biz_id}: {e}", exc_info=True)
        await message.answer("❌ Не удалось сгенерировать карту. Попробуйте позже.")
        return
    await message.answer_photo(
        photo=protected_photo,
        caption=caption,
        reply_markup=get_card_kb(cat_name, biz_id),
        parse_mode="HTML",
    )

async def run_ai_animation(callback: CallbackQuery):
    """Один статус без искусственных sleep — расчёт и так занимает время."""
    try:
        await callback.message.edit_caption(
            caption="⚡ Считаем финку…", parse_mode="HTML"
        )
    except Exception:
        pass


def _format_calc_caption(
    biz_id: int,
    best_day: int,
    worst_day: int,
    real_avg: int,
    *,
    rescanned: bool = False,
) -> str:
    tax, prod = int(real_avg * 0.05), int(real_avg * 0.20)
    net_profit = int(real_avg - tax - prod)
    head = (
        f"🔄 <b>ПЕРЕРАСЧЁТ ФИНАНСОВОЙ КАРТЫ №{biz_id}</b>\n"
        f"<i>Кэш сброшен · повторное сканирование с проверкой ошибок</i>\n\n"
        if rescanned
        else f"🧮 <b>ЭКОНОМИЧЕСКИЙ РАСЧЕТ ПО ФИНАНСОВОЙ КАРТЕ №{biz_id}:</b>\n\n"
    )
    return (
        f"{head}"
        f"📈 Лучший день: {best_day:,.0f} руб.\n"
        f"📉 Худший день: {worst_day:,.0f} руб.\n"
        f"💰 Средняя прибыль: {real_avg:,.0f} руб.\n"
        f"⚖️ Налог государства (5%): {tax:,.0f} руб.\n"
        f"📦 Расходы на материалы (20%): {prod:,.0f} руб.\n\n"
        f"****\n"
        f"🏆 <b>ЧИСТАЯ ПРИБЫЛЬ: {net_profit:,.0f} руб./день</b>\n\n"
        f"****\n"
        f"⚠️ <b>ВАЖНО:</b> Данная финансовая статистика может иметь расхождения "
        f"с реальностью. Это может быть связано периодом года и экономикой сервера."
    )


async def _run_calculator_for_biz(
    callback: CallbackQuery,
    state: FSMContext,
    biz_id: int,
    *,
    force_rescan: bool = False,
) -> None:
    """Общий путь калькулятора / перерасчёта."""
    biz_data = await get_biz_card_data_async(biz_id)
    if not biz_data:
        await callback.answer()
        return
    sub_type, location, cat_name, base_income = biz_data

    if not await ensure_user_subscribed(callback.from_user.id, callback.message):
        await callback.answer("Требуется подписка на каналы", show_alert=True)
        return

    if not has_finance_stats(biz_id, cat_name):
        await reply_no_finance_stats(callback, biz_id)
        return

    user_data = await state.get_data()
    current_category = user_data.get("current_category") or cat_name
    fin_img_path = finance_image_path(biz_id, cat_name)

    try:
        if force_rescan:
            await callback.answer("🔄 Пересканируем финку…")
        else:
            await callback.answer()
    except Exception:
        pass

    msg_key = (callback.message.chat.id, callback.message.message_id)
    if force_rescan:
        _rescan_cancelled.discard(msg_key)

    try:
        if force_rescan:
            await callback.message.edit_caption(
                caption=(
                    "🔄 <b>Пересканирование…</b>\n"
                    "Сбрасываю кэш и заново читаю суммы с фото для устранения ошибок OCR.\n\n"
                    "Можно отменить и вернуться к карте:"
                ),
                reply_markup=get_rescan_progress_kb(biz_id),
                parse_mode="HTML",
            )
        else:
            await callback.message.edit_caption(
                caption="⚡ Считаем финку…",
                parse_mode="HTML",
            )
    except Exception:
        if not force_rescan:
            await run_ai_animation(callback)

    (best_day, worst_day, real_avg), protected_photo = await asyncio.gather(
        run_cpu(
            extract_real_finance_data,
            fin_img_path,
            base_income,
            force_rescan=force_rescan,
        ),
        run_cpu(apply_watermark, fin_img_path),
    )

    # отмена во время OCR — не перезаписываем карту/результат
    if force_rescan and msg_key in _rescan_cancelled:
        _rescan_cancelled.discard(msg_key)
        return

    calc_result = _format_calc_caption(
        biz_id, best_day, worst_day, real_avg, rescanned=force_rescan
    )
    try:
        await callback.message.edit_media(
            media=InputMediaPhoto(
                media=protected_photo, caption=calc_result, parse_mode="HTML"
            ),
            reply_markup=get_calc_kb(cat_name, biz_id),
        )
    except Exception:
        pass

    # Перерасчёт: жалоба с 3-го раза (видна в /admin с 1-й);
    # push staff — только на порогах 10 и 25 pending
    if force_rescan:
        try:
            _count, complaint_created = register_finance_recalc(
                callback.from_user.id,
                callback.from_user.username,
                biz_id,
                cat_name,
                location or "",
                sub_type or "",
                best_day,
                worst_day,
                real_avg,
            )
            if complaint_created:
                await callback.message.answer(
                    "ℹ️ <b>Информация о неверной финансовой статистике передана администрации.</b>\n"
                    "Приносим извинения за доставленные неудобства.",
                    parse_mode="HTML",
                )
            # без per-report push: только maybe_notify на 10 / 25
            await maybe_notify_staff_ocr_queue()
        except Exception as e:
            logger.error(f"finance recalc report #{biz_id}: {e}", exc_info=True)

    await state.set_state(BotStates.entering_number)
    await state.update_data(current_category=current_category)


@dp.callback_query(F.data.startswith("recalc_"))
async def process_recalculate(callback: CallbackQuery, state: FSMContext):
    """Принудительный перерасчёт: сброс OCR-кэша + EasyOCR + новый результат."""
    biz_id = int(callback.data.split("_")[1])
    await _run_calculator_for_biz(callback, state, biz_id, force_rescan=True)


@dp.callback_query(F.data.startswith("calc_"))
async def process_calculator(callback: CallbackQuery, state: FSMContext):
    biz_id = int(callback.data.split("_")[1])
    await _run_calculator_for_biz(callback, state, biz_id, force_rescan=False)


async def _show_biz_map_on_message(callback: CallbackQuery, biz_id: int) -> bool:
    """Показывает карточку бизнеса с картой (edit_media). True при успехе."""
    biz_data = await get_biz_card_data_async(biz_id)
    if not biz_data:
        return False
    sub_type, location, cat_name, _ = biz_data

    clean_cat = strip_category_emoji(cat_name)
    show_num = format_biz_number(cat_name, biz_id)
    caption = (
        f"🗺️ <b>КАРТА БИЗНЕСА: {clean_cat} (№ {show_num})</b>\n\n"
        f"Объект успешно найден на интерактивной карте проекта Black Russia! 🚀\n\n"
        f"📍 <b>ИНФОРМАЦИЯ О БИЗНЕСЕ:</b>\n\n"
        f"• Тип бизнеса: {sub_type}\n"
        f"• Игровой номер: {show_num}\n"
        f"• Местоположение: {location}"
    )
    try:
        if cat_name == AZS_CATEGORY:
            protected_photo = await run_cpu(
                build_azs_ready_photo, format_biz_number(cat_name, biz_id)
            )
        else:
            pos = await get_biz_map_position_async(biz_id)
            if not pos:
                await callback.answer("Координаты не размечены", show_alert=True)
                return False
            protected_photo = await run_cpu(
                build_live_map_photo, biz_id, cat_name, pos[0], pos[1]
            )
        await callback.message.edit_media(
            media=InputMediaPhoto(
                media=protected_photo, caption=caption, parse_mode="HTML"
            ),
            reply_markup=get_card_kb(cat_name, biz_id),
        )
        return True
    except Exception as e:
        logger.error(f"show_map_back #{biz_id}: {e}", exc_info=True)
        return False


@dp.callback_query(F.data.startswith("cancel_rescan_"))
async def process_cancel_rescan(callback: CallbackQuery, state: FSMContext):
    """Отмена пересканирования → карточка бизнеса с картой."""
    biz_id = int(callback.data.replace("cancel_rescan_", ""))
    msg_key = (callback.message.chat.id, callback.message.message_id)
    _rescan_cancelled.add(msg_key)
    try:
        await callback.answer("Отменено")
    except Exception:
        pass
    ok = await _show_biz_map_on_message(callback, biz_id)
    if not ok:
        try:
            await callback.answer("Не удалось открыть карту", show_alert=True)
        except Exception:
            pass
        return
    biz_data = await get_biz_card_data_async(biz_id)
    if biz_data:
        await state.set_state(BotStates.entering_number)
        await state.update_data(current_category=biz_data[2])


@dp.callback_query(F.data.startswith("show_map_back_"))
async def process_show_map_back(callback: CallbackQuery):
    biz_id = int(callback.data.replace("show_map_back_", ""))
    try:
        await callback.answer()
    except Exception:
        pass
    ok = await _show_biz_map_on_message(callback, biz_id)
    if not ok:
        try:
            await callback.answer("Ошибка генерации карты", show_alert=True)
        except Exception:
            pass


@dp.callback_query(F.data.startswith("fin_"))
async def process_finance_card(callback: CallbackQuery):
    biz_id = int(callback.data.split("_")[1])
    biz_data = await get_biz_card_data_async(biz_id)
    if not biz_data:
        await callback.answer()
        return
    _, _, cat_name, _ = biz_data
    if not has_finance_stats(biz_id, cat_name):
        await reply_no_finance_stats(callback, biz_id)
        return

    fin_img_path = finance_image_path(biz_id, cat_name)
    caption = (
        f"📊 <b>ФИНАНСОВАЯ СТАТИСТИКА:</b>\n\n"
        f"Официальная выписка по счетам предприятия №{biz_id}.\n\n"
        f"⚠️ <b>ВАЖНО:</b> Данная финансовая статистика может иметь расхождения "
        f"с реальностью. Это может быть связано периодом года и экономикой сервера."
    )
    try:
        await callback.answer()
    except Exception:
        pass
    fin_photo = await run_cpu(apply_watermark, fin_img_path)
    try:
        await callback.message.edit_media(
            media=InputMediaPhoto(media=fin_photo, caption=caption, parse_mode="HTML"),
            reply_markup=get_card_kb(cat_name, biz_id),
        )
    except Exception:
        pass


@dp.callback_query(F.data.startswith("battle_"))
async def start_battle_mode(callback: CallbackQuery, state: FSMContext):
    biz_id = int(callback.data.split("_")[1])
    biz_data = await get_biz_card_data_async(biz_id)
    if not biz_data:
        await callback.answer()
        return
    _, _, cat_name, _ = biz_data
    if not has_finance_stats(biz_id, cat_name):
        await reply_no_finance_stats(callback, biz_id)
        return

    await state.update_data(f1_id=biz_id)
    await state.set_state(BotStates.waiting_compare_id)
    # Старую подсказку баттла убираем; фото-карту не трогаем
    user_data = await state.get_data()
    old_prompt = user_data.get("last_prompt_msg_id") or user_data.get("last_battle_prompt_id")
    if old_prompt:
        try:
            await bot.delete_message(chat_id=callback.message.chat.id, message_id=old_prompt)
        except Exception:
            pass
    sent_bat = await callback.message.answer(
        "⚔️ <b>АКТИВИРОВАН БАТТЛ!</b>\n\n"
        "🔢 Отправьте в чат <b>номер (ID) второго бизнеса</b> для сравнения:",
        parse_mode="HTML",
    )
    await state.update_data(last_prompt_msg_id=sent_bat.message_id, last_battle_prompt_id=None)
    await callback.answer()


async def execute_battle(message: Message, state: FSMContext):
    user_data = await state.get_data()
    first_id = user_data.get("f1_id")
    last_prompt_msg_id = user_data.get("last_prompt_msg_id") or user_data.get("last_battle_prompt_id")
    try:
        await message.delete()
        if last_prompt_msg_id:
            await bot.delete_message(chat_id=message.chat.id, message_id=last_prompt_msg_id)
    except Exception:
        pass
    await state.update_data(last_prompt_msg_id=None, last_battle_prompt_id=None)
    if not message.text or not message.text.strip().isdigit():
        return
    second_id = int(message.text.strip())
    b1_data, b2_data = await get_biz_card_data_async(first_id), await get_biz_card_data_async(second_id)
    if not b1_data or not b2_data:
        return

    missing_id = None
    if not has_finance_stats(first_id, b1_data[2]):
        missing_id = first_id
    elif not has_finance_stats(second_id, b2_data[2]):
        missing_id = second_id
    if missing_id is not None:
        await message.answer(NO_FINANCE_TEXT, reply_markup=no_finance_kb(missing_id))
        current_category = user_data.get("current_category") or b1_data[2]
        await state.set_state(BotStates.entering_number)
        await state.update_data(current_category=current_category)
        return

    p1 = finance_image_path(first_id, b1_data[2])
    p2 = finance_image_path(second_id, b2_data[2])

    battle_msg = await message.answer("⚡ Сравниваем показатели…")
    # Оба OCR + оба watermark параллельно
    (best1, worst1, avg1), (best2, worst2, avg2), wm1, wm2 = await asyncio.gather(
        run_cpu(extract_real_finance_data, p1, b1_data[3]),
        run_cpu(extract_real_finance_data, p2, b2_data[3]),
        run_cpu(apply_watermark, p1),
        run_cpu(apply_watermark, p2),
    )
    # Чистая прибыль = средняя прибыль − налог 5% − материалы 20%
    net1 = int(avg1 - avg1 * 0.05 - avg1 * 0.20)
    net2 = int(avg2 - avg2 * 0.05 - avg2 * 0.20)
    try:
        await battle_msg.delete()
    except Exception:
        pass
    verdict = f"🏆 <b>ВЕРДИКТ:</b> Точка «{b1_data[2]} №{first_id}» прибыльнее!" if net1 > net2 else f"🏆 <b>ВЕРДИКТ:</b> Точка «{b2_data[2]} №{second_id}» прибыльнее!"
    summary_text = (
        f"⚔️ <b>РЕЗУЛЬТАТЫ СРАВНЕНИЯ БИЗНЕСОВ:</b>\n\n"
        f"****\n"
        f"1️⃣ {b1_data[2]} (№{first_id}):\n"
        f"• Лучший день: {best1:,.0f} руб. | Худший день: {worst1:,.0f} руб.\n"
        f"💰 Средняя прибыль: {avg1:,.0f} руб.\n"
        f"🔥 Чистая прибыль: {net1:,.0f} руб./день\n\n"
        f"****\n"
        f"2️⃣ {b2_data[2]} (№{second_id}):\n"
        f"• Лучший день: {best2:,.0f} руб. | Худший день: {worst2:,.0f} руб.\n"
        f"💰 Средняя прибыль: {avg2:,.0f} руб.\n"
        f"🔥 Чистая прибыль: {net2:,.0f} руб./день\n\n"
        f"****\n"
        f"{verdict}"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔙 Назад к объекту", callback_data=f"fin_{first_id}")]])
    
    await message.answer_media_group(media=[InputMediaPhoto(media=wm1, caption=summary_text, parse_mode="HTML"), InputMediaPhoto(media=wm2)])
    await message.answer("👇 Управление баттлом:", reply_markup=kb)
    # Сохраняем категорию первого объекта — иначе следующий ID валится как «чужая категория»
    current_category = user_data.get("current_category") or b1_data[2]
    await state.set_state(BotStates.entering_number)
    await state.update_data(current_category=current_category)

async def main():
    """
    Точка входа бота с retry-механизмом и graceful shutdown.
    Решает типичную проблему WinError 121 (таймаут семафора) на Windows + RKN-блокировки:
      • TCPConnector настраивается ЧЕРЕЗ ВНУТРЕННИЙ API AiohttpSession (_connector_init),
        это исправляет RuntimeError: no running event loop при импорте bot.py,
        и 100% совместимо с любой версией aiogram 3.
      • Увеличен ClientTimeout: connect=30s, sock_read=60s, total=120s
      • 3 попытки сброса webhook с backoff 3/6/9 сек
      • При ошибке сети понятно пишет ЧТО ДЕЛАТЬ + корректно закрывает сессию без Unclosed client session
    """
    if not BOT_TOKEN:
        logger.error(
            "BOT_TOKEN не задан. Скопируйте .env.example → .env и заполните токен."
        )
        return
    if not ADMIN_ID:
        logger.error(
            "ADMIN_ID не задан. Укажите Telegram user id владельца в .env."
        )
        return

    # =====================================================================
    # ШАГ 0: Ленивое создание AiohttpSession с кастомным TCPConnector
    # =====================================================================
    # ВАЖНО: session.timeout должен быть ЦЕЛОЙ (секунды), а не ClientTimeout-объект!
    # Потому что внутри aiogram dispatcher.py:217 делает: request_timeout = int(bot.session.timeout + polling_timeout)
    # Поэтому кастом ClientTimeout мы задаём ТОЛЬКО через create_session override ниже (через таймаут ClientSession).
    custom_session = AiohttpSession(
        proxy=TELEGRAM_PROXY,
        limit=TG_CONN_LIMIT,
    )
    # 1) Кастомные параметры TCPConnector (распаковываются в **_connector_init внутри create_session)
    custom_session._connector_init.update({
        "limit_per_host": TG_CONN_LIMIT_PER_HOST,
        "ttl_dns_cache": 300,
        "enable_cleanup_closed": True,
        "force_close": False,
    })
    # 2) Глобальный request_timeout как ЧИСЛО (секунды) — требуется именно int/float для внутреннего math aiogram
    custom_session.timeout = float(TELEGRAM_TOTAL_TIMEOUT_S)  # 120 секунд (число, а не ClientTimeout объект!)

    # 3) Сохраняем ссылку на оригинальный create_session
    _orig_create_session = custom_session.create_session

    # 4) Патчим create_session, чтобы при создании ClientSession подставлялся именно наш ClientTimeout
    #    (а не дефолтный 300s aiohttp).
    async def _patched_create_session():
        # Вызываем оригинал (он создаст self._session с нашим TCPConnector из _connector_init)
        session = await _orig_create_session()
        # После создания переопределяем timeout именно у aiohttp.ClientSession объекта
        if hasattr(session, "_timeout"):
            client_timeout = ClientTimeout(
                total=TELEGRAM_TOTAL_TIMEOUT_S,
                connect=TELEGRAM_CONNECT_TIMEOUT_S,
                sock_connect=TELEGRAM_CONNECT_TIMEOUT_S,
                sock_read=TELEGRAM_TOTAL_TIMEOUT_S // 2,
            )
            session._timeout = client_timeout
        return session

    custom_session.create_session = _patched_create_session
    custom_session._should_reset_connector = True  # гарантируем пере-создание ClientSession при первом запросе

    # Подменяем session у глобального bot
    old_session = getattr(bot, "session", None)
    bot.session = custom_session

    # Async DB pool (aiosqlite, WAL)
    await db_pool.start()

    logger.info("=" * 70)
    logger.info("🚀 Запуск Black Russia AI-бота...")
    logger.info(
        f"⚙️ CPU_WORKERS={CPU_WORKERS} | FINANCE_EASYOCR={FINANCE_EASYOCR} "
        f"(0=off, lastresort, auto, full)"
    )
    logger.info(
        f"📁 BASE_DIR={BASE_DIR} | MAPS_BR_DIR={MAPS_BR_DIR} | DB_PATH={DB_PATH}"
    )
    try:
        logger.info(f"👤 seed ADMIN_ID={ADMIN_ID} | owner={get_owner_id()}")
    except Exception as e:
        logger.info(f"👤 seed ADMIN_ID={ADMIN_ID} | owner=? ({e})")
    if TELEGRAM_PROXY:
        logger.info(f"🌐 Используется ПРОКСИ: {TELEGRAM_PROXY[:20]}...")
    logger.info("=" * 70)
    # Прогрев osnova в фоне — первая карта пользователю без decode 2560² PNG
    try:
        await asyncio.to_thread(_load_osnova_rgba)
    except Exception as e:
        logger.warning(f"osnova warmup skip: {e}")
    # АЗС: coords из готовой папки (без OCR)
    try:
        n = apply_azs_coords_to_db()
        if n:
            logger.info("[azs] coords.json → БД: %s точек", n)
        ready_n = sum(
            1 for d in AZS_DISPLAY_IDS if os.path.isfile(azs_ready_path(d))
        )
        logger.info("[azs] готовых карт: %s/%s", ready_n, len(AZS_DISPLAY_IDS))
    except Exception as e:
        logger.warning("[azs] startup skip: %s", e)

    # ===== Шаг 1: Сброс вебхука (до 3 попыток с экспоненциальной задержкой) =====
    max_retries = 3
    last_error = None
    webhook_reset_ok = False
    for attempt in range(1, max_retries + 1):
        try:
            logger.info(f"[{attempt}/{max_retries}] Сброс webhook...")
            await bot.delete_webhook(drop_pending_updates=True, request_timeout=40)
            webhook_reset_ok = True
            logger.info("✅ Webhook сброшен успешно.")
            break
        except Exception as _e:
            last_error = _e
            wait_s = attempt * 3
            logger.warning(
                f"⚠️  Попытка {attempt}/{max_retries} не удалась: {type(_e).__name__}: {str(_e)[:160]}."
                f" Повтор через {wait_s} сек..."
            )
            await asyncio.sleep(wait_s)

    if not webhook_reset_ok:
        logger.error("=" * 70)
        logger.error("❌ НЕ УДАЛОСЬ ПОДКЛЮЧИТЬСЯ К TELEGRAM API (3 попытки подряд).")
        logger.error("=" * 70)
        logger.error(f"   Последняя ошибка: {type(last_error).__name__}: {last_error}")
        logger.error("")
        logger.error("🛠️  ЧТО ДЕЛАТЬ:")
        logger.error("  1) Проверь интернет — открой в браузере https://api.telegram.org и убедись, что страница отвечает.")
        logger.error("  2) Если в РФ или у провайдера RKN-блокировка — запусти бота через прокси:")
        logger.error('         set TELEGRAM_PROXY=http://логин:пароль@хост:порт')
        logger.error('         .\\запуск_бота.cmd')
        logger.error("  3) Выключи временно антивирус/фаервол/Защитник Windows (проверка блокировки).")
        logger.error("  4) Пропингуй api.telegram.org: ping api.telegram.org")
        logger.error("  5) Проверь, что токен бота в BOT_TOKEN верный.")
        logger.error("=" * 70)
        # Обязательно аккуратно закрываем сессию, чтобы не было Unclosed client session
        try:
            await custom_session.close()
            await db_pool.close()
            logger.info("🧹 HTTP-сессия закрыта корректно.")
        except Exception:
            pass
        # Восстанавливаем старую сессию если была
        if old_session is not None:
            bot.session = old_session
        return

    # ===== Шаг 2: Запуск polling =====
    logger.info("🤖 Бот подключён. Начинаем polling (нажми Ctrl+C для остановки)...")
    try:
        _load_emergency_stop_flag()
        if is_emergency_stop():
            logger.warning("⚠ Экстренная остановка активна (/startbot чтобы снять)")
    except Exception as e:
        logger.warning(f"load emergency_stop: {e}")
    try:
        await restore_mute_expiry_tasks()
        logger.info("⏱ Таймеры /mute восстановлены.")
    except Exception as e:
        logger.warning(f"restore mute timers: {e}")
    global _maintenance_task
    try:
        if _maintenance_task is None or _maintenance_task.done():
            _maintenance_task = asyncio.create_task(
                scheduled_maintenance_loop(),
                name="scheduled_maintenance",
            )
            logger.info("🛠 Плановые техработы 00:00–00:30: планировщик запущен")
    except Exception as e:
        logger.warning(f"maintenance scheduler: {e}")
    logger.info("=" * 70)
    try:
        await dp.start_polling(
            bot,
            handle_signals=True,
            close_bot_session=False,  # мы закроем вручную ниже
            request_timeout=POLL_REQUEST_TIMEOUT_S,
            poll_timeout=POLL_TIMEOUT_S,
        )
    except KeyboardInterrupt:
        logger.info("\n🛑 Получен сигнал остановки (Ctrl+C).")
    except Exception as _run_err:
        logger.error(f"💥 Ошибка во время polling: {type(_run_err).__name__}: {_run_err}")
        traceback.print_exc()
    finally:
        # ================ GRACEFUL SHUTDOWN ================
        logger.info("🧹 Корректное завершение работы бота...")
        try:
            # 1. Закрываем Dispatcher storage
            if dp.storage and hasattr(dp.storage, "close"):
                try:
                    await dp.storage.close()
                except Exception:
                    pass
            # 2. Закрываем HTTP-сессию бота (устраняет "Unclosed client session")
            #    (закрываем именно custom_session, т.к. он владеет TCPConnector)
            await custom_session.close()
            logger.info("✅ HTTP-сессия закрыта.")
            await db_pool.close()
        except Exception as _close_err:
            logger.warning(f"⚠️  Ошибка при закрытии сессии: {_close_err}")
        logger.info("👋 Бот остановлен.")

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n🛑 Бот остановлен пользователем (KeyboardInterrupt в точке входа).")
        # Финальный try-close на случай если asyncio.run сам не успел
        try:
            if "bot_session" in globals() and bot_session:
                loop = asyncio.new_event_loop()
                try:
                    loop.run_until_complete(bot_session.close())
                finally:
                    loop.close()
        except Exception:
            pass
    except Exception as _fatal:
        print(f"\n💥 ФАТАЛЬНАЯ ОШИБКА В ТОЧКЕ ВХОДА: {type(_fatal).__name__}: {_fatal}")
        traceback.print_exc()
        sys.exit(1)
