#!/usr/bin/env python3
"""
Уведомление владельца бота в Telegram: работа готова к проверке.

Использует тот же BOT_TOKEN / ADMIN_ID (.env), что и bot.py.
Владелец: bot_meta.owner_id из БД, иначе ADMIN_ID.

Примеры:
  python notify_creator.py "RBX-7 Design map sketch"
  python notify_creator.py --title "RBX-14 Map sketch v5"
  python notify_creator.py --photo sketch.png "эскиз карты v6"
  python notify_creator.py --dry-run "тест"

Секреты не печатаются. Код выхода: 0 — ок, 1 — ошибка аргументов/конфига, 2 — Telegram API.
"""
from __future__ import annotations

import argparse
import json
import mimetypes
import os
import sqlite3
import sys
import uuid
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


def _opener(proxy: str | None = None) -> urllib.request.OpenerDirector:
    handlers: list[urllib.request.BaseHandler] = []
    if proxy:
        handlers.append(
            urllib.request.ProxyHandler({"http": proxy, "https": proxy})
        )
    return urllib.request.build_opener(*handlers) if handlers else urllib.request.build_opener()


def _read_telegram_response(opener: urllib.request.OpenerDirector, req: urllib.request.Request, timeout_s: float) -> dict:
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
    return _read_telegram_response(_opener(proxy), req, timeout_s)


def send_telegram_photo(
    token: str,
    chat_id: int,
    photo_path: str,
    caption: str,
    *,
    proxy: str | None = None,
    timeout_s: float = 60.0,
) -> dict:
    """Multipart sendPhoto. Caption may be HTML (parse_mode=HTML)."""
    if not photo_path or not os.path.isfile(photo_path):
        raise RuntimeError(f"Photo not found: {photo_path}")

    boundary = f"----cursorbot{uuid.uuid4().hex}"
    filename = os.path.basename(photo_path)
    mime = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    with open(photo_path, "rb") as f:
        photo_bytes = f.read()

    def part(name: str, value: bytes, *, filename: str | None = None, content_type: str | None = None) -> bytes:
        disp = f'Content-Disposition: form-data; name="{name}"'
        if filename is not None:
            disp += f'; filename="{filename}"'
        chunks = [f"--{boundary}\r\n".encode(), f"{disp}\r\n".encode()]
        if content_type:
            chunks.append(f"Content-Type: {content_type}\r\n".encode())
        chunks.append(b"\r\n")
        chunks.append(value)
        chunks.append(b"\r\n")
        return b"".join(chunks)

    body = b"".join(
        [
            part("chat_id", str(int(chat_id)).encode("utf-8")),
            part("caption", caption.encode("utf-8")),
            part("parse_mode", b"HTML"),
            part("photo", photo_bytes, filename=filename, content_type=mime),
            f"--{boundary}--\r\n".encode(),
        ]
    )
    url = f"https://api.telegram.org/bot{token}/sendPhoto"
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    return _read_telegram_response(_opener(proxy), req, timeout_s)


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
        "--photo",
        "-p",
        default="",
        help="Путь к PNG/JPG: отправить sendPhoto с caption вместо sendMessage",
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

    photo_path = (args.photo or "").strip()
    if photo_path and not os.path.isfile(photo_path):
        print(f"Файл фото не найден: {photo_path}", file=sys.stderr)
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
        if photo_path:
            print(f"dry-run photo={photo_path}")
        print(text)
        return 0

    try:
        if photo_path:
            result = send_telegram_photo(token, owner_id, photo_path, text, proxy=proxy)
        else:
            result = send_telegram_message(token, owner_id, text, proxy=proxy)
    except Exception as e:
        print(f"Ошибка отправки: {e}", file=sys.stderr)
        return 2

    msg = (result.get("result") or {}) if isinstance(result, dict) else {}
    mid = msg.get("message_id", "?")
    kind = "photo" if photo_path else "message"
    print(f"ok {kind} message_id={mid} chat_id={owner_id}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
