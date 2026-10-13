#!/usr/bin/env python3
"""
Утилита / справочник по жалобам на OCR финок (1 заявка на biz, после 3 перерасчётов).

Основной поток — в боте:
  • 3-й «Перерасчёт» → одна жалоба на финку + сообщение пользователю
  • Push staff только при 10 и 25 pending; кнопка в меню — с 10 pending
  • Админ-панель → «⚠️ Жалобы на OCR финок» → просмотр / «Закрыть»

Этот скрипт — ручной просмотр очереди из консоли (без Telegram):
  python report_ocr_finance.py
  python report_ocr_finance.py --all
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import datetime

from bot import DB_PATH


def _fmt_ts(ts) -> str:
    if not ts:
        return "—"
    try:
        return datetime.fromtimestamp(float(ts)).strftime("%d.%m.%Y %H:%M")
    except (TypeError, ValueError, OSError):
        return str(ts)


def main() -> int:
    parser = argparse.ArgumentParser(description="Очередь жалоб OCR финок")
    parser.add_argument(
        "--all",
        action="store_true",
        help="Показать и закрытые (resolved), не только pending",
    )
    args = parser.parse_args()

    conn = sqlite3.connect(DB_PATH)
    try:
        if args.all:
            rows = conn.execute(
                """
                SELECT id, user_id, username, biz_id, cat_name, location,
                       best, worst, avg, recalc_count, status, created_at
                FROM finance_ocr_reports
                ORDER BY id DESC
                LIMIT 100
                """
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT id, user_id, username, biz_id, cat_name, location,
                       best, worst, avg, recalc_count, status, created_at
                FROM finance_ocr_reports
                WHERE status='pending'
                ORDER BY id ASC
                """
            ).fetchall()
    except sqlite3.OperationalError as e:
        print(f"Таблица ещё не создана (запустите бота один раз): {e}", file=sys.stderr)
        return 1
    finally:
        conn.close()

    if not rows:
        print("Очередь пуста." if not args.all else "Записей нет.")
        return 0

    print(f"{'ID':>4} {'uid':>12} {'biz':>4} {'n':>3} {'status':<10} best/worst/avg  location")
    for r in rows:
        rid, uid, uname, biz, cat, loc, best, worst, avg, n, status, created = r
        print(
            f"{rid:4d} {uid:12d} {biz:4d} {n:3d} {status:<10} "
            f"{best or 0}/{worst or 0}/{avg or 0}  {loc or '—'}  "
            f"@{uname or uid}  {_fmt_ts(created)}  {cat or ''}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
