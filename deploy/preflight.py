#!/usr/bin/env python3
"""Проверка готовности проекта к запуску на VPS (без старта polling)."""
from __future__ import annotations

import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from dotenv import load_dotenv

load_dotenv(os.path.join(BASE, ".env"))


def _ok(msg: str) -> None:
    print(f"  OK  {msg}")


def _fail(msg: str) -> None:
    print(f" FAIL {msg}")


def main() -> int:
    print("=== Preflight: Black Russia bot ===")
    print(f"BASE={BASE}")
    errors: list[str] = []

    env_path = os.path.join(BASE, ".env")
    if not os.path.isfile(env_path):
        errors.append("Нет .env — скопируйте .env.example → .env и заполните")
        _fail(".env отсутствует")
    else:
        _ok(".env найден")

    token = (os.getenv("BOT_TOKEN") or "").strip()
    admin = (os.getenv("ADMIN_ID") or "").strip()
    pwd = (os.getenv("OWNER_RECOVERY_PASSWORD") or "").strip()

    if not token or token.startswith("0:"):
        errors.append("BOT_TOKEN пуст")
        _fail("BOT_TOKEN")
    else:
        _ok(f"BOT_TOKEN задан (len={len(token)})")

    if not admin.isdigit() or int(admin) <= 0:
        errors.append("ADMIN_ID должен быть числовым Telegram user id")
        _fail("ADMIN_ID")
    else:
        _ok(f"ADMIN_ID={admin}")

    if not pwd:
        errors.append("OWNER_RECOVERY_PASSWORD пуст")
        _fail("OWNER_RECOVERY_PASSWORD")
    else:
        _ok("OWNER_RECOVERY_PASSWORD задан")

    # Критичные ассеты
    maps_candidates = []
    try:
        for name in os.listdir(BASE):
            if name.lower() == "maps_br" and os.path.isdir(os.path.join(BASE, name)):
                maps_candidates.append(os.path.join(BASE, name))
    except OSError as e:
        errors.append(f"listdir: {e}")

    if not maps_candidates:
        errors.append("Нет папки maps_BR / maps_br")
        _fail("maps_BR")
    else:
        maps_dir = maps_candidates[0]
        _ok(f"maps dir = {os.path.basename(maps_dir)}")
        osnova = os.path.join(maps_dir, "osnova.png")
        if os.path.isfile(osnova):
            _ok("osnova.png")
        else:
            errors.append(f"Нет {osnova}")
            _fail("osnova.png")
        azs = os.path.join(maps_dir, "azs_ready")
        if os.path.isdir(azs):
            n = len([f for f in os.listdir(azs) if f.endswith(".png")])
            _ok(f"azs_ready/*.png = {n}")
        else:
            _fail("azs_ready/ (бот сможет жить, но АЗС-карты slow-path)")

    metka = os.path.join(BASE, "Metka.png")
    if os.path.isfile(metka):
        _ok("Metka.png")
    else:
        errors.append("Нет Metka.png в корне")
        _fail("Metka.png")

    finances = os.path.join(BASE, "finances")
    if os.path.isdir(finances):
        _ok("finances/")
    else:
        errors.append("Нет finances/")
        _fail("finances/")

    gt = os.path.join(BASE, "finance_confirmed_gt.json")
    if os.path.isfile(gt):
        _ok("finance_confirmed_gt.json")
    else:
        _fail("finance_confirmed_gt.json (желательно)")

    # Импорт бота (после .env)
    try:
        import bot  # noqa: F401

        _ok("import bot")
        if not getattr(bot, "BOT_TOKEN", None):
            errors.append("bot.BOT_TOKEN пуст после импорта")
        if not getattr(bot, "ADMIN_ID", 0):
            errors.append("bot.ADMIN_ID пуст после импорта")
        if not os.path.isdir(bot.MAPS_BR_DIR):
            errors.append(f"bot.MAPS_BR_DIR не существует: {bot.MAPS_BR_DIR}")
            _fail(f"MAPS_BR_DIR={bot.MAPS_BR_DIR}")
        else:
            _ok(f"MAPS_BR_DIR={bot.MAPS_BR_DIR}")
    except Exception as e:
        errors.append(f"import bot: {e}")
        _fail(f"import bot: {e}")

    print("---")
    if errors:
        print("RESULT: FAIL")
        for e in errors:
            print(f"  - {e}")
        return 1
    print("RESULT: OK — можно запускать бота / systemd")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
