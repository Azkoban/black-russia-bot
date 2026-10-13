#!/usr/bin/env python3
"""
АЗС: сканируем tip на AZC.png → переносим в координаты osnova.png →
готовые карты = кроп osnova + Metka (кончик в перенесённой точке).

Сетки сравнения: maps_BR/azs_ready/_compare/
  grid_azc.png / grid_osnova.png — все tip
  azs_N_compare.png — AZC tip | osnova+Metka tip
"""
from __future__ import annotations

import json
import os
import sys

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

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
COMPARE_DIR = os.path.join(OUT_DIR, "_compare")
COORDS_JSON = os.path.join(OUT_DIR, "coords.json")
TIPS_AZC_JSON = os.path.join(OUT_DIR, "tips_azc.json")
MAPPING_JSON = os.path.join(OUT_DIR, "azc_to_osnova_mapping.json")

# Бейджи на AZC (якорь для поиска tip над номером)
BADGE_XY: dict[int, tuple[int, int]] = {
    0: (2306, 2165),
    1: (2300, 1803),
    2: (2507, 1148),
    3: (1803, 1758),
    4: (2452, 417),
    5: (1185, 976),
    6: (388, 1730),
    7: (2045, 345),
    8: (1405, 1449),
    9: (572, 516),
}

# Ручные tip на AZC = низ жёлтого кольца / остриё игровой метки
MANUAL_TIPS_AZC: dict[int, tuple[int, int]] = {
    0: (2306, 2120),
    1: (2313, 1761),
    2: (2519, 1107),
    3: (1790, 1715),
    4: (2464, 373),
    5: (1197, 883),
    6: (401, 1687),
    7: (2056, 251),
    8: (1418, 1355),
    9: (585, 422),
}

CROP_SIZE = 1100  # шире — видно район


def find_tip_above_badge(img_bgr: np.ndarray, bx: int, by: int) -> tuple[int, int]:
    H, W = img_bgr.shape[:2]
    x0, x1 = max(0, bx - 55), min(W, bx + 55)
    y0, y1 = max(0, by - 110), max(0, by - 16)
    if y1 <= y0 + 8:
        return bx, by - 48
    roi = img_bgr[y0:y1, x0:x1]
    hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
    mask = cv2.bitwise_or(
        cv2.inRange(hsv, (15, 70, 120), (40, 255, 255)),
        cv2.inRange(hsv, (18, 40, 150), (45, 255, 255)),
    )
    cnts, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    cands: list[tuple[int, int, float, int]] = []
    for c in cnts:
        area = float(cv2.contourArea(c))
        if area < 12 or area > 5000:
            continue
        x, y, w, h = cv2.boundingRect(c)
        tip_x = x0 + x + w // 2
        tip_y = y0 + y + h - 1
        gap = by - tip_y
        if gap < 16 or gap > 100:
            continue
        if abs(tip_x - bx) > 50:
            continue
        cands.append((tip_x, tip_y, area, gap))
    if not cands:
        return bx, by - 48
    mid = [c for c in cands if 35 <= c[3] <= 58]
    pool = mid or cands
    pool.sort(key=lambda t: (t[1], t[2]), reverse=True)
    return pool[0][0], pool[0][1]


def build_azc_to_osnova(
    azc_bgr: np.ndarray, osn_bgr: np.ndarray
) -> tuple[np.ndarray | None, str]:
    """Affine AZC→osnova; если ≈ равномерный scale — stretch."""
    sh, sw = azc_bgr.shape[:2]
    oh, ow = osn_bgr.shape[:2]
    affine = mi.estimate_src_to_osnova(azc_bgr, osn_bgr)
    if affine is not None:
        sx, sy = float(affine[0, 0]), float(affine[1, 1])
        tx0, ty0 = float(affine[0, 2]), float(affine[1, 2])
        exp_x, exp_y = ow / sw, oh / sh
        if (
            abs(sx - exp_x) < 0.04
            and abs(sy - exp_y) < 0.04
            and abs(tx0) < 50
            and abs(ty0) < 50
        ):
            return None, "stretch"
        return affine, "affine"
    return None, "stretch"


def map_tip(
    tx: int,
    ty: int,
    sw: int,
    sh: int,
    ow: int,
    oh: int,
    affine: np.ndarray | None,
) -> tuple[int, int]:
    return mi.apply_src_to_osnova(tx, ty, sw, sh, ow, oh, affine)


def place_metka(crop: Image.Image, cx: int, cy: int) -> None:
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


def crop_around(img: Image.Image, px: int, py: int, size: int) -> tuple[Image.Image, int, int]:
    W, H = img.size
    half = size // 2
    left = max(0, min(px - half, max(0, W - size)))
    top = max(0, min(py - half, max(0, H - size)))
    crop = img.crop((left, top, min(W, left + size), min(H, top + size))).convert("RGBA")
    return crop, px - left, py - top


def _font(size: int):
    for p in (r"C:\Windows\Fonts\arialbd.ttf", r"C:\Windows\Fonts\arial.ttf"):
        try:
            return ImageFont.truetype(p, size)
        except OSError:
            continue
    return ImageFont.load_default()


def draw_cross(draw: ImageDraw.ImageDraw, cx: int, cy: int, color, r: int = 14) -> None:
    draw.line((cx - r, cy, cx + r, cy), fill=color, width=2)
    draw.line((cx, cy - r, cx, cy + r), fill=color, width=2)
    draw.ellipse((cx - 3, cy - 3, cx + 3, cy + 3), outline=color, width=2)


def draw_grid_overlay(
    base: Image.Image,
    tips: dict[int, tuple[int, int]],
    title: str,
    out_path: str,
    step: int = 200,
) -> None:
    """Координатная сетка + все tip."""
    img = base.convert("RGBA").copy()
    W, H = img.size
    overlay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    dr = ImageDraw.Draw(overlay)
    font = _font(28)
    font_sm = _font(22)
    # сетка
    for x in range(0, W, step):
        dr.line((x, 0, x, H), fill=(80, 80, 120, 90), width=1)
        dr.text((x + 4, 4), str(x), font=font_sm, fill=(180, 180, 220, 180))
    for y in range(0, H, step):
        dr.line((0, y, W, y), fill=(80, 80, 120, 90), width=1)
        if y > 0:
            dr.text((4, y + 2), str(y), font=font_sm, fill=(180, 180, 220, 180))
    # tips
    for disp, (px, py) in tips.items():
        draw_cross(dr, px, py, (0, 255, 255, 255), 18)
        dr.text((px + 14, py - 28), str(disp), font=font, fill=(0, 255, 100, 255))
    dr.text((20, H - 50), title, font=font, fill=(255, 255, 255, 230))
    out = Image.alpha_composite(img, overlay)
    # уменьшить для просмотра
    preview = out.resize((1280, 1280), Image.Resampling.LANCZOS)
    preview.convert("RGB").save(out_path, "PNG", optimize=True)


def save_pair_compare(
    disp: int,
    azc: Image.Image,
    osn: Image.Image,
    tx: int,
    ty: int,
    ox: int,
    oy: int,
) -> None:
    side = 560
    a_crop, acx, acy = crop_around(azc, tx, ty, side)
    o_crop, ocx, ocy = crop_around(osn, ox, oy, side)
    place_metka(o_crop, ocx, ocy)
    da, do = ImageDraw.Draw(a_crop), ImageDraw.Draw(o_crop)
    draw_cross(da, acx, acy, (0, 255, 255, 255))
    draw_cross(do, ocx, ocy, (0, 255, 255, 255))
    font = _font(20)
    canvas = Image.new("RGB", (side * 2 + 36, side + 56), (18, 18, 22))
    canvas.paste(a_crop.convert("RGB"), (12, 44))
    canvas.paste(o_crop.convert("RGB"), (side + 24, 44))
    dr = ImageDraw.Draw(canvas)
    dr.text((12, 8), f"#{disp} AZC tip ({tx},{ty})", font=font, fill=(230, 230, 230))
    dr.text(
        (side + 24, 8),
        f"osnova+Metka tip ({ox},{oy})",
        font=font,
        fill=(230, 230, 230),
    )
    canvas.save(os.path.join(COMPARE_DIR, f"azs_{disp}_compare.png"), "PNG")


def build_ready_osnova(osn: Image.Image, disp: int, ox: int, oy: int) -> str:
    """Кроп osnova.png + Metka tip в (ox, oy)."""
    crop, cx, cy = crop_around(osn, ox, oy, CROP_SIZE)
    place_metka(crop, cx, cy)
    _draw_biz_title_on_map(crop, f"Бизнес №{disp}", cx=cx, cy=cy)
    path = os.path.join(OUT_DIR, f"{disp}.png")
    crop.convert("RGB").save(path, "PNG", optimize=True)
    return path


def main() -> int:
    azc_bgr = cv2.imread(AZC_PATH)
    osn_bgr = cv2.imread(OSNOVA_MAP_PATH)
    if azc_bgr is None or osn_bgr is None:
        print("нет AZC.png или osnova.png")
        return 1
    sh, sw = azc_bgr.shape[:2]
    oh, ow = osn_bgr.shape[:2]
    print(f"AZC {sw}x{sh}  osnova {ow}x{oh}")

    affine, mode = build_azc_to_osnova(azc_bgr, osn_bgr)
    print(f"transform: {mode}" + (f" {affine.tolist()}" if affine is not None else ""))

    azc = Image.open(AZC_PATH).convert("RGBA")
    osn = Image.open(OSNOVA_MAP_PATH).convert("RGBA")
    os.makedirs(OUT_DIR, exist_ok=True)
    os.makedirs(COMPARE_DIR, exist_ok=True)

    tips_azc: dict[int, tuple[int, int]] = {}
    tips_osn: dict[int, tuple[int, int]] = {}
    mapping: dict[str, dict] = {"mode": mode, "azc_size": [sw, sh], "osnova_size": [ow, oh], "points": {}}

    for disp in AZS_DISPLAY_IDS:
        bx, by = BADGE_XY[disp]
        if disp in MANUAL_TIPS_AZC:
            tx, ty = MANUAL_TIPS_AZC[disp]
        else:
            tx, ty = find_tip_above_badge(azc_bgr, bx, by)
        ox, oy = map_tip(tx, ty, sw, sh, ow, oh, affine)
        tips_azc[disp] = (tx, ty)
        tips_osn[disp] = (ox, oy)
        mapping["points"][str(disp)] = {
            "azc_tip": [tx, ty],
            "osnova_tip": [ox, oy],
            "badge_azc": [bx, by],
        }
        print(f"#{disp} AZC tip=({tx},{ty}) → osnova=({ox},{oy})")

    # сетки
    draw_grid_overlay(
        azc,
        tips_azc,
        f"AZC grid {sw}x{sh} — tip АЗС 0–9",
        os.path.join(COMPARE_DIR, "grid_azc.png"),
    )
    draw_grid_overlay(
        osn,
        tips_osn,
        f"osnova grid {ow}x{oh} — tip после переноса с AZC",
        os.path.join(COMPARE_DIR, "grid_osnova.png"),
    )

    conn = get_db_connection()
    cur = conn.cursor()
    final: dict[str, list[int]] = {}
    for disp in AZS_DISPLAY_IDS:
        ox, oy = tips_osn[disp]
        tx, ty = tips_azc[disp]
        final[str(disp)] = [ox, oy]
        cur.execute(
            "UPDATE businesses SET pos_x=?, pos_y=? WHERE id=? AND category=?",
            (ox, oy, azs_db_id(disp), AZS_CATEGORY),
        )
        path = build_ready_osnova(osn, disp, ox, oy)
        save_pair_compare(disp, azc, osn, tx, ty, ox, oy)
        print(f"  saved {os.path.basename(path)}")

    conn.commit()
    conn.close()

    with open(COORDS_JSON, "w", encoding="utf-8") as f:
        json.dump(final, f, ensure_ascii=False, indent=2)
    with open(TIPS_AZC_JSON, "w", encoding="utf-8") as f:
        json.dump({str(k): list(v) for k, v in tips_azc.items()}, f, ensure_ascii=False, indent=2)
    with open(MAPPING_JSON, "w", encoding="utf-8") as f:
        json.dump(mapping, f, ensure_ascii=False, indent=2)

    print("coords →", COORDS_JSON)
    print("mapping →", MAPPING_JSON)
    print("grids →", COMPARE_DIR)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
