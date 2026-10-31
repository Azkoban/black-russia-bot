#!/usr/bin/env python3
"""
Уведомление владельца бота в Telegram: работа готова к проверке.

Использует тот же BOT_TOKEN / ADMIN_ID (.env), что и bot.py.
Владелец: bot_meta.owner_id из БД, иначе ADMIN_ID.

Примеры:
  python notify_creator.py "RBX-7 Design map sketch"
  python notify_creator.py --title "RBX-14 Map sketch v5"
  python notify_creator.py --dry-run "тест"

Секреты не печатаются. Код выхода: 0 — ок, 1 — ошибка аргументов/конфига, 2 — Telegram API.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import urllib.error
import urllib.parse
import urllib.request
from html import escape

from dotenv import load_dotenv

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, os.environ.get("DOTENV_FILE", ".env")))


def _env_str(name: str, default: str = "") -> str:
    return (os.getenv(name, default) or default).strip()


def _env_int(name: str, default: int = 0) -> int:
    raw = os.getenv(name)
    if raw is None or str(raw).strip() == "":
        return int(default)
    return int(str(raw).strip())


def resolve_owner_id(db_path: str, seed_admin_id: int) -> int:
    """Как get_owner_id() в bot.py: bot_meta.owner_id, иначе seed ADMIN_ID."""
    if not db_path or not os.path.isfile(db_path):
        return int(seed_admin_id)
    try:
        conn = sqlite3.connect(db_path)
        try:
            row = conn.execute(
                "SELECT value FROM bot_meta WHERE key = ?",
                ("owner_id",),
            ).fetchone()
        finally:
            conn.close()
        if row and str(row[0]).strip():
            return int(str(row[0]).strip())
    except Exception:
        pass
    return int(seed_admin_id)


def format_review_message(title: str) -> str:
    clean = (title or "").strip() or "без названия"
    return f"Работа завершена, жду проверку: {escape(clean)}"


def send_telegram_message(
    token: str,
    chat_id: int,
    text: str,
    *,
    proxy: str | None = None,
    timeout_s: float = 30.0,
) -> dict:
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    body = urllib.parse.urlencode(
        {
            "chat_id": str(int(chat_id)),
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": "1",
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    handlers: list[urllib.request.BaseHandler] = []
    if proxy:
        handlers.append(
            urllib.request.ProxyHandler({"http": proxy, "https": proxy})
        )
    opener = urllib.request.build_opener(*handlers) if handlers else urllib.request.build_opener()
    try:
        with opener.open(req, timeout=timeout_s) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace") if e.fp else str(e)
        raise RuntimeError(f"Telegram HTTP {e.code}: {detail[:500]}") from e
    except urllib.error.URLError as e:
        raise RuntimeError(f"Telegram network error: {e.reason}") from e

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        raise RuntimeError(f"Telegram non-JSON response: {raw[:300]}") from e
    if not data.get("ok"):
        raise RuntimeError(f"Telegram API error: {raw[:500]}")
    return data


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Уведомить владельца бота в Telegram о готовности работы к проверке.",
    )
    p.add_argument(
        "title_pos",
        nargs="?",
        default="",
        help="Краткий заголовок работы (позиционный аргумент)",
    )
    p.add_argument(
        "--title",
        "-t",
        default="",
        help="Заголовок работы (если не передан позиционно)",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Не слать в Telegram: показать chat_id и текст",
    )
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    title = (args.title or args.title_pos or "").strip()
    if not title:
        print("Укажите заголовок: python notify_creator.py \"<title>\"", file=sys.stderr)
        return 1

    token = _env_str("BOT_TOKEN")
    admin_id = _env_int("ADMIN_ID", 0)
    db_path = _env_str("DB_PATH") or os.path.join(BASE_DIR, "database.db")
    proxy = _env_str("TELEGRAM_PROXY") or None

    if not token:
        print("BOT_TOKEN не задан в .env", file=sys.stderr)
        return 1
    if not admin_id and not os.path.isfile(db_path):
        print("ADMIN_ID не задан и БД недоступна", file=sys.stderr)
        return 1

    owner_id = resolve_owner_id(db_path, admin_id)
    if not owner_id:
        print("Не удалось определить owner chat id", file=sys.stderr)
        return 1

    text = format_review_message(title)
    if args.dry_run:
        print(f"dry-run chat_id={owner_id}")
        print(text)
        return 0

    try:
        result = send_telegram_message(token, owner_id, text, proxy=proxy)
    except Exception as e:
        print(f"Ошибка отправки: {e}", file=sys.stderr)
        return 2

    msg = (result.get("result") or {}) if isinstance(result, dict) else {}
    mid = msg.get("message_id", "?")
    print(f"ok message_id={mid} chat_id={owner_id}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
