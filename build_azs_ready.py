#!/usr/bin/env python3
"""
Офлайн-сборка карт АЗС → maps_BR/azs_ready/{0..9}.png
Кончик: жёлтое кольцо СТРОГО НАД бейджем номера на AZC.png,
stretch 2800→2560 → osnova, Metka tip в эту точку.
Запуск: python build_azs_ready.py
"""
from __future__ import annotations

import json
import os
import sys

import cv2
import numpy as np
from PIL import Image

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)

from bot import (  # noqa: E402
    AZS_CATEGORY,
    AZS_DISPLAY_IDS,
    METKA_DRAW_HEIGHT,
    OSNOVA_MAP_PATH,
    azs_db_id,
    _load_metka_scaled,
    _draw_biz_title_on_map,
    get_db_connection,
)
import map_indexer as mi  # noqa: E402

AZC_PATH = os.path.join(BASE, "maps_BR", "AZC.png")
OUT_DIR = os.path.join(BASE, "maps_BR", "azs_ready")
COORDS_JSON = os.path.join(OUT_DIR, "coords.json")


def find_tip_strictly_above_badge(
    img: np.ndarray, bx: int, by: int
) -> tuple[int, int]:
    """
    Низ жёлтого кольца в окне над бейджем (не на самом бейдже).
    by — центр/позиция цифры на бейдже; tip всегда выше (меньший Y).
    """
    H, W = img.shape[:2]
    x0 = max(0, bx - 55)
    x1 = min(W, bx + 55)
    y0 = max(0, by - 160)
    y1 = max(0, by - 12)  # не захватываем сам бейдж
    if y1 <= y0 + 8:
        return bx, max(0, by - 55)

    roi = img[y0:y1, x0:x1]
    hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
    mask = cv2.bitwise_or(
        cv2.inRange(hsv, (15, 70, 120), (40, 255, 255)),
        cv2.inRange(hsv, (18, 40, 150), (45, 255, 255)),
    )
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8), iterations=1)
    cnts, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    cands: list[tuple[int, int, float]] = []
    for c in cnts:
        area = float(cv2.contourArea(c))
        if area < 18 or area > 4500:
            continue
        x, y, w, h = cv2.boundingRect(c)
        if w < 6 or h < 3:
            continue
        aspect = w / float(max(h, 1))
        if aspect < 0.7:
            continue
        tip_x = x0 + x + w // 2
        tip_y = y0 + y + h - 1  # низ кольца
        if tip_y >= by - 10:
            continue
        dist_x = abs(tip_x - bx)
        if dist_x > 50:
            continue
        # предпочитаем кольцо ближе к бейджу снизу окна (самое нижнее над бейджем)
        cands.append((tip_x, tip_y, area))
    if not cands:
        return bx, max(0, by - 55)
    # самое нижнее (max tip_y), при равенстве — большее кольцо и ближе к bx
    cands.sort(key=lambda t: (t[1], t[2], -abs(t[0] - bx)), reverse=True)
    return cands[0][0], cands[0][1]


def badge_under_tip(
    img: np.ndarray, tip_x: int, tip_y: int, expect_id: int, reader
) -> tuple[int, int]:
    """Центр бейджа с номером под остриём пина."""
    H, W = img.shape[:2]
    x0 = max(0, tip_x - 70)
    x1 = min(W, tip_x + 70)
    y0 = max(0, tip_y - 15)
    y1 = min(H, tip_y + 130)
    crop = img[y0:y1, x0:x1]
    if crop.size == 0:
        return tip_x, tip_y + 45
    scale = 3.0
    big = cv2.resize(crop, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
    hits = mi._ids_with_pos_from_texts(
        mi._readtext(big, reader), {expect_id}, x0, y0, scale
    )
    # если exact id не прочитался — любой валидный 0–9 в зоне
    if not hits:
        hits = mi._ids_with_pos_from_texts(
            mi._readtext(big, reader), set(AZS_DISPLAY_IDS), x0, y0, scale
        )
    if not hits:
        return tip_x, tip_y + 45
    # предпочитаем expect_id, иначе ближайший по X под tip
    hits.sort(key=lambda t: (0 if t[0] == expect_id else 1, abs(t[2] - tip_x), -t[1]))
    return hits[0][2], hits[0][3]


def build_ready_png(
    osnova_pil: Image.Image, disp: int, ox: int, oy: int
) -> str:
    """
    Кроп osnova; кончик Metka ровно в (ox, oy) =
    stretch(кончик метки с AZC.png).
    """
    W, H = osnova_pil.size
    crop_size = 600
    half = crop_size // 2
    left = max(0, min(ox - half, W - crop_size))
    top = max(0, min(oy - half, H - crop_size))
    right = min(W, left + crop_size)
    bottom = min(H, top + crop_size)
    crop = osnova_pil.crop((left, top, right, bottom)).convert("RGBA")
    cx, cy = ox - left, oy - top
    metka, tip_mx, tip_my = _load_metka_scaled(METKA_DRAW_HEIGHT)
    mw, mh = metka.size
    mx = int(round(cx - tip_mx))
    my = int(round(cy - tip_my))
    sx1, sy1 = max(0, -mx), max(0, -my)
    dx1, dy1 = max(0, mx), max(0, my)
    sx2 = min(mw, crop.width - dx1)
    sy2 = min(mh, crop.height - dy1)
    if sx2 > sx1 and sy2 > sy1:
        crop.alpha_composite(metka.crop((sx1, sy1, sx2, sy2)), (dx1, dy1))
    _draw_biz_title_on_map(crop, f"Бизнес №{disp}", cx=cx, cy=cy)
    out = os.path.join(OUT_DIR, f"{disp}.png")
    crop.convert("RGB").save(out, "PNG", optimize=True)
    return out


def main() -> int:
    import easyocr

    if not os.path.isfile(AZC_PATH):
        print("нет AZC.png")
        return 1
    azc = cv2.imread(AZC_PATH)
    sh, sw = azc.shape[:2]
    osv = cv2.imread(OSNOVA_MAP_PATH)
    oh, ow = osv.shape[:2]
    print(f"AZC {sw}x{sh} → osnova {ow}x{oh}")
    print("EasyOCR…")
    reader = easyocr.Reader(["en"], gpu=False, verbose=False)
    pins = mi.detect_pin_bboxes(azc, 10)
    labeled = mi.read_ids_for_pins(azc, pins, set(AZS_DISPLAY_IDS), reader)
    print("labeled", sorted(labeled.keys()))

    os.makedirs(OUT_DIR, exist_ok=True)
    vis = azc.copy()
    tips: dict[int, tuple[int, int, int, int]] = {}
    for disp in AZS_DISPLAY_IDS:
        if disp not in labeled:
            print(f"❌ нет метки #{disp}")
            continue
        # tip из detect_pin_bboxes = низ жёлтого кольца игровой метки на AZC
        tx, ty, conf = labeled[disp]
        bx, by = badge_under_tip(azc, tx, ty, disp, reader)
        # только если tip явно НИЖЕ бейджа (сорвался) — искать кольцо над цифрой
        if ty > by + 12:
            tx2, ty2 = find_tip_strictly_above_badge(azc, bx, by)
            if ty2 < by - 8:
                tx, ty = tx2, ty2
        ox = int(round(tx * ow / sw))
        oy = int(round(ty * oh / sh))
        tips[disp] = (ox, oy, tx, ty)
        cv2.line(vis, (bx, by), (tx, ty), (255, 128, 0), 2)
        cv2.circle(vis, (tx, ty), 9, (0, 255, 255), 2)
        cv2.circle(vis, (bx, by), 5, (255, 0, 0), 2)
        cv2.putText(
            vis, str(disp), (tx + 10, ty - 10),
            cv2.FONT_HERSHEY_SIMPLEX, 0.9, (0, 255, 0), 2,
        )
        print(
            f"#{disp} badge=({bx},{by}) tip_azc=({tx},{ty}) "
            f"osnova=({ox},{oy}) Δy={by - ty}"
        )

    cv2.imwrite(os.path.join(OUT_DIR, "_tips_debug.png"), vis)

    osnova_pil = Image.open(OSNOVA_MAP_PATH).convert("RGBA")
    conn = get_db_connection()
    cur = conn.cursor()
    final: dict[str, list[int]] = {}
    for disp, (px, py, tx, ty) in tips.items():
        final[str(disp)] = [px, py]
        cur.execute(
            "UPDATE businesses SET pos_x=?, pos_y=? WHERE id=? AND category=?",
            (px, py, azs_db_id(disp), AZS_CATEGORY),
        )
        path = build_ready_png(osnova_pil, disp, px, py)
        print("saved", path, f"tip_azc=({tx},{ty}) → osnova=({px},{py})")

    conn.commit()
    conn.close()
    with open(COORDS_JSON, "w", encoding="utf-8") as f:
        json.dump(final, f, ensure_ascii=False, indent=2)
    missing = [d for d in AZS_DISPLAY_IDS if d not in tips]
    if missing:
        print("⚠ missing", missing)
        return 2
    print("✅ ready:", OUT_DIR)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
