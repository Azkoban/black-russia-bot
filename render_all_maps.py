#!/usr/bin/env python3
"""
Служебный пакетный пред-рендер карт бизнесов → render_check/.

Изолирован от Telegram-бота: хендлеры bot.py эту папку не читают.
Запуск: python render_all_maps.py
"""
from __future__ import annotations

import io
import os
import sqlite3
import sys

from PIL import Image

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)

from bot import (  # noqa: E402
    DB_PATH,
    SUBDIRS_MAP,
    apply_watermark,
    generate_live_biz_map,
)

RENDER_ROOT = os.path.join(BASE_DIR, "render_check")

# Имена подпапок для визуальной проверки (aksi → aksessuari, как в maps_BR)
RENDER_SUBDIR_ALIASES = {
    "aksi": "aksessuari",
}

RENDER_SUBDIRS = [
    RENDER_SUBDIR_ALIASES.get(sub, sub) for sub in SUBDIRS_MAP.values()
]


def render_subdir_for_category(cat_name: str) -> str:
    raw = SUBDIRS_MAP.get(cat_name, "unknown")
    return RENDER_SUBDIR_ALIASES.get(raw, raw)


def ensure_render_tree() -> None:
    os.makedirs(RENDER_ROOT, exist_ok=True)
    for sub in RENDER_SUBDIRS:
        os.makedirs(os.path.join(RENDER_ROOT, sub), exist_ok=True)


def load_businesses_with_coords() -> list[tuple[int, str, int, int]]:
    conn = sqlite3.connect(DB_PATH)
    rows = conn.execute(
        """
        SELECT id, category, pos_x, pos_y
        FROM businesses
        WHERE pos_x IS NOT NULL AND pos_y IS NOT NULL
        ORDER BY category, id
        """
    ).fetchall()
    conn.close()
    return [(int(r[0]), str(r[1]), int(r[2]), int(r[3])) for r in rows]


def save_watermarked_png(source_path: str, dest_path: str) -> None:
    """apply_watermark → JPEG-байты → сохраняем как PNG на диск."""
    protected = apply_watermark(source_path)
    data = getattr(protected, "data", None)
    if data is None:
        raise RuntimeError("apply_watermark не вернул данные изображения")
    img = Image.open(io.BytesIO(data)).convert("RGB")
    img.save(dest_path, "PNG", optimize=True)


def render_one(biz_id: int, cat_name: str, pos_x: int, pos_y: int) -> str:
    sub = render_subdir_for_category(cat_name)
    dest_dir = os.path.join(RENDER_ROOT, sub)
    os.makedirs(dest_dir, exist_ok=True)
    dest_path = os.path.join(dest_dir, f"{biz_id}.png")

    temp_path = generate_live_biz_map(biz_id, pos_x, pos_y, cat_name)
    try:
        # Копируем temp во временный файл вне maps_BR, затем ватермарка → dest
        # (generate_live_biz_map пишет maps_BR/temp_{id}.png)
        save_watermarked_png(temp_path, dest_path)
    finally:
        try:
            if os.path.isfile(temp_path):
                os.remove(temp_path)
        except OSError:
            pass

    return dest_path


def main() -> int:
    print(f"📂 RENDER_ROOT: {RENDER_ROOT}")
    print(f"🗄 DB: {DB_PATH}")
    ensure_render_tree()
    print(f"✅ Подпапки: {', '.join(RENDER_SUBDIRS)}")

    rows = load_businesses_with_coords()
    total = len(rows)
    if not total:
        print("⚠ Нет бизнесов с заполненными pos_x/pos_y.")
        return 1

    print(f"🗺 К рендеру: {total} бизнесов\n")
    ok = 0
    errors = 0
    for i, (biz_id, cat_name, pos_x, pos_y) in enumerate(rows, 1):
        sub = render_subdir_for_category(cat_name)
        try:
            dest = render_one(biz_id, cat_name, pos_x, pos_y)
            rel = os.path.relpath(dest, BASE_DIR).replace("\\", "/")
            print(
                f"[РЕНДЕР] ({i}/{total}) Сгенерирована карта для Бизнеса №{biz_id} "
                f"({cat_name}) -> {rel}"
            )
            ok += 1
        except Exception as e:
            errors += 1
            print(
                f"[ОШИБКА] ({i}/{total}) Бизнес №{biz_id} ({cat_name}): {e}",
                file=sys.stderr,
            )

    print(f"\n✅ Готово: {ok}/{total}, ошибок: {errors}")
    print(f"📁 Результат: {RENDER_ROOT}")
    return 0 if errors == 0 else 2


if __name__ == "__main__":
    raise SystemExit(main())
