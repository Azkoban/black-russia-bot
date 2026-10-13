#!/usr/bin/env python3
"""
Авторазметка координат бизнесов по PNG из maps_BR/.
1) OpenCV находит красные пины
2) EasyOCR читает номер на бейдже метки
3) Пишет pos_x/pos_y в database.db (координаты osnova.png)
"""
from __future__ import annotations

import os
import re
import sqlite3
import sys

import cv2
import numpy as np

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)

from bot import (  # noqa: E402
    AZS_CATEGORY,
    AZS_ID_BASE,
    BUSINESS_SEED_IDS,
    DB_PATH,
    SUBDIRS_MAP,
    azs_db_id,
)

MAPS_BR_DIR = os.path.join(BASE_DIR, "maps_BR")
OSNOVA_PATH = os.path.join(MAPS_BR_DIR, "osnova.png")

# Единый размер всех PNG в maps_BR (включая osnova) — координаты 1:1 без искажений
UNIFIED_MAP_SIZE = 2560

MAP_FILE_ALIASES = {
    "aksi": "aksessuari",
    "azc": "AZC",  # maps_BR/AZC.png (заправки)
}


def ensure_pos_columns(conn: sqlite3.Connection) -> None:
    cur = conn.cursor()
    cols = {r[1] for r in cur.execute("PRAGMA table_info(businesses)").fetchall()}
    if "pos_x" not in cols:
        cur.execute("ALTER TABLE businesses ADD COLUMN pos_x INTEGER")
    if "pos_y" not in cols:
        cur.execute("ALTER TABLE businesses ADD COLUMN pos_y INTEGER")
    conn.commit()


def map_file_for_subdir(subdir: str) -> str:
    name = MAP_FILE_ALIASES.get(subdir, subdir)
    return os.path.join(MAPS_BR_DIR, f"{name}.png")


def _red_mask(img: np.ndarray, sat_min: int = 45, val_min: int = 45) -> np.ndarray:
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    mask = cv2.bitwise_or(
        cv2.inRange(hsv, (0, sat_min, val_min), (18, 255, 255)),
        cv2.inRange(hsv, (162, sat_min, val_min), (180, 255, 255)),
    )
    b, g, r = cv2.split(img)
    dom = (
        (r.astype(np.int16) - g.astype(np.int16) > 30)
        & (r.astype(np.int16) - b.astype(np.int16) > 30)
        & (r > 60)
    ).astype(np.uint8) * 255
    return cv2.bitwise_or(mask, dom)


def _yellow_ring_tip(
    img: np.ndarray, x: int, y: int, w: int, h: int
) -> tuple[int, int] | None:
    """
    Низ жёлтого кольца у острия GPS = точка бизнеса.
    Берём САМОЕ НИЖНЕЕ кольцо в нижней половине пина (не блик в головке).
    """
    H, W = img.shape[:2]
    pad = max(8, w // 4)
    x0 = max(0, x - pad)
    y0 = max(0, y)
    x1 = min(W, x + w + pad)
    y1 = min(H, y + h + max(20, h // 5))
    roi = img[y0:y1, x0:x1]
    if roi.size == 0:
        return None
    hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
    mask = cv2.bitwise_or(
        cv2.inRange(hsv, (15, 70, 120), (40, 255, 255)),
        cv2.inRange(hsv, (18, 50, 160), (45, 255, 255)),
    )
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8), iterations=1)
    cnts, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    pin_mid_x = x + w / 2.0
    # только нижние ~55% bbox — отсекаем жёлтое в головке пина
    band_y0 = y + int(h * 0.45)
    band_y1 = y + h + 12
    cands: list[tuple[int, int, float]] = []
    for c in cnts:
        area = float(cv2.contourArea(c))
        if area < 18 or area > 4500:
            continue
        bx, by, bw, bh = cv2.boundingRect(c)
        cx = x0 + bx + bw // 2
        cy = y0 + by + bh - 1  # низ кольца = остриё
        if cy < band_y0 or cy > band_y1:
            continue
        aspect = bw / float(max(bh, 1))
        if aspect < 0.7:
            continue
        dist_x = abs(cx - pin_mid_x)
        if dist_x > w * 0.85:
            continue
        cands.append((cx, cy, area))
    if not cands:
        return None
    # самое нижнее кольцо; при равенстве — большее по площади
    cands.sort(key=lambda t: (t[1], t[2]), reverse=True)
    return cands[0][0], cands[0][1]


def _pin_tip_fallback(x: int, y: int, w: int, h: int) -> tuple[int, int]:
    """Если жёлтого кольца нет: остриё у низа тела пина (над бейджем)."""
    tip_x = x + w // 2
    if h >= int(w * 1.6):
        tip_y = y + int(h * 0.72)
    else:
        # типичный зазор бейдж ~20–35px под остриём внутри bbox
        tip_y = y + max(h - 28, int(h * 0.78))
    return tip_x, tip_y


def detect_yellow_tips(img: np.ndarray, expected: int) -> list[tuple[int, int]]:
    """
    Все жёлтые кольца на карте = острия GPS (точка бизнеса).
    Надёжнее красных контуров: не слипаются с бейджами.
    """
    H, W = img.shape[:2]
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    mask = cv2.bitwise_or(
        cv2.inRange(hsv, (15, 70, 120), (40, 255, 255)),
        cv2.inRange(hsv, (18, 40, 150), (45, 255, 255)),
    )
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8), iterations=2)
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8), iterations=1)
    cnts, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    nms_r = max(18, int(min(W, H) * 0.008))
    cands: list[tuple[float, int, int]] = []
    for c in cnts:
        area = float(cv2.contourArea(c))
        if area < 25 or area > 6000:
            continue
        x, y, w, h = cv2.boundingRect(c)
        if w < 8 or h < 4:
            continue
        aspect = w / float(max(h, 1))
        if aspect < 0.8:  # кольцо обычно шире высоты
            continue
        if w > 120 or h > 80:
            continue
        tip_x = x + w // 2
        tip_y = y + h - 1  # низ кольца
        score = area * (1.0 + min(aspect, 3.0) * 0.3)
        cands.append((score, tip_x, tip_y))
    cands.sort(reverse=True)
    want = max(expected + 15, expected)
    chosen: list[tuple[int, int]] = []
    for _sc, tip_x, tip_y in cands:
        if any((tip_x - cx) ** 2 + (tip_y - cy) ** 2 < nms_r**2 for cx, cy in chosen):
            continue
        chosen.append((tip_x, tip_y))
        if len(chosen) >= want:
            break
    return chosen


def detect_pin_bboxes(
    img: np.ndarray, expected: int
) -> list[tuple[int, int, int, int, int, int]]:
    """
    Список (tip_x, tip_y, x, y, w, h).
    Остриё — из жёлтых колец; bbox — ближайший красный пин (для OCR-кропа).
    """
    H, W = img.shape[:2]
    yellow_tips = detect_yellow_tips(img, expected)

    # красные bbox для кропов вокруг tip
    mask = _red_mask(img, 35, 40)
    k = max(3, int(min(H, W) / 500))
    if k % 2 == 0:
        k += 1
    mask = cv2.GaussianBlur(mask, (5, 5), 0)
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((k, k), np.uint8), iterations=2)
    cnts, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    red_boxes: list[tuple[int, int, int, int]] = []
    for c in cnts:
        area = float(cv2.contourArea(c))
        if area < 40 or area > 80000:
            continue
        x, y, w, h = cv2.boundingRect(c)
        if w < 8 or h < 12:
            continue
        if w > W * 0.25 or h > H * 0.25:
            continue
        red_boxes.append((x, y, w, h))

    out: list[tuple[int, int, int, int, int, int]] = []
    for tip_x, tip_y in yellow_tips:
        # ближайший красный bbox, содержащий tip или рядом
        best_box = None
        best_d = 1e18
        for x, y, w, h in red_boxes:
            cx, cy = x + w // 2, y + h // 2
            # tip должен быть в нижней части пина
            if not (x - 30 <= tip_x <= x + w + 30):
                continue
            if not (y - 10 <= tip_y <= y + h + 50):
                continue
            d = (cx - tip_x) ** 2 + (cy - tip_y) ** 2
            if d < best_d:
                best_d = d
                best_box = (x, y, w, h)
        if best_box is None:
            # синтетический bbox вокруг tip для OCR
            bw, bh = 50, 100
            x = max(0, tip_x - bw // 2)
            y = max(0, tip_y - bh + 20)
            best_box = (x, y, bw, bh)
        x, y, w, h = best_box
        out.append((tip_x, tip_y, x, y, w, h))

    # если жёлтых мало — добираем старым red+yellow способом
    if len(out) < max(3, expected // 2):
        nms_r = max(20, int(min(W, H) * 0.010))
        want = max(expected + 12, expected)
        passes = [
            (55, 55, 100, 12, 22, 0.9, 45000),
            (40, 45, 70, 10, 18, 0.75, 50000),
            (30, 40, 50, 8, 14, 0.55, 55000),
            (25, 35, 35, 6, 12, 0.45, 60000),
        ]
        best: list[tuple[int, int, int, int, int, int]] = []
        for sat, val, min_a, min_w, min_h, min_asp, max_a in passes:
            mask2 = _red_mask(img, sat, val)
            mask2 = cv2.GaussianBlur(mask2, (5, 5), 0)
            mask2 = cv2.morphologyEx(
                mask2, cv2.MORPH_CLOSE, np.ones((k, k), np.uint8), iterations=2
            )
            cnts2, _ = cv2.findContours(mask2, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            cands: list[tuple[float, int, int, int, int, int, int]] = []
            for c in cnts2:
                area = float(cv2.contourArea(c))
                if area < min_a or area > max_a:
                    continue
                x, y, w, h = cv2.boundingRect(c)
                if w < min_w or h < min_h:
                    continue
                aspect = h / float(max(w, 1))
                if aspect < min_asp:
                    continue
                if w > W * 0.18 or h > H * 0.18:
                    continue
                yellow = _yellow_ring_tip(img, x, y, w, h)
                if yellow is not None:
                    tip_x, tip_y = yellow
                else:
                    tip_x, tip_y = _pin_tip_fallback(x, y, w, h)
                score = area * (1.0 + min(aspect, 2.8) * 0.35)
                cands.append((score, tip_x, tip_y, x, y, w, h))
            cands.sort(reverse=True)
            chosen: list[tuple[int, int, int, int, int, int]] = []
            for _sc, tip_x, tip_y, x, y, w, h in cands:
                if any(
                    (tip_x - cx) ** 2 + (tip_y - cy) ** 2 < nms_r**2 for cx, cy, *_ in chosen
                ):
                    continue
                chosen.append((tip_x, tip_y, x, y, w, h))
                if len(chosen) >= want:
                    break
            if len(chosen) > len(best):
                best = chosen
            if len(chosen) >= expected:
                return chosen
        return best if len(best) > len(out) else out

    return out


def parse_id_from_ocr(texts) -> tuple[int | None, float]:
    best = None
    best_conf = -1.0
    for item in texts:
        if len(item) < 3:
            continue
        raw = str(item[1]).strip()
        conf = float(item[2] or 0)
        digits = re.sub(r"\D", "", raw)
        if not digits:
            continue
        val = int(digits)
        if conf >= best_conf:
            best_conf = conf
            best = val
    return best, best_conf


def _hamming(a: str, b: str) -> int:
    if len(a) != len(b):
        return 99
    return sum(ch1 != ch2 for ch1, ch2 in zip(a, b))


def snap_to_valid_id(biz_id: int | None, valid_ids: set[int], conf: float) -> tuple[int | None, float]:
    """Привязка OCR к допустимому ID (опечатка 1 символа только для 2+ цифр: 25→35)."""
    if biz_id is None:
        return None, conf
    if biz_id in valid_ids:
        return biz_id, conf
    s = str(biz_id)
    # однозначные: не снапать 4→2 / 7→2
    if len(s) < 2:
        return None, conf
    same_len = [v for v in valid_ids if len(str(v)) == len(s)]
    if not same_len:
        return None, conf
    ranked = sorted(same_len, key=lambda v: (_hamming(str(v), s), abs(v - biz_id)))
    best = ranked[0]
    if _hamming(str(best), s) <= 1:
        return best, conf * 0.9
    return None, conf


def _readtext(crop: np.ndarray, reader):
    try:
        return reader.readtext(crop, allowlist="0123456789")
    except TypeError:
        try:
            return reader.readtext(crop)
        except Exception:
            return []
    except Exception:
        return []


def _valid_ids_from_digits(digits: str, conf: float, valid_ids: set[int]) -> list[tuple[int, float]]:
    """Полный номер + разбор склеек. Однозначные — только точное совпадение и conf≥0.85."""
    if not digits:
        return []
    full = int(digits)
    if full in valid_ids:
        if len(digits) == 1 and conf < 0.85:
            return []
        return [(full, conf)]
    bid, c = snap_to_valid_id(full, valid_ids, conf)
    if bid is not None and len(str(bid)) >= 2:
        return [(bid, c)]
    if len(digits) < 4:
        return []
    out: list[tuple[int, float]] = []
    for v in sorted(valid_ids, key=lambda x: -len(str(x))):
        s = str(v)
        if len(s) >= 2 and s in digits:
            out.append((v, conf * 0.92))
    return out


def _suppress_substring_ids(hits: dict[int, tuple]) -> None:
    """Если есть 66 и 6 — оставляем только 66."""
    ids = list(hits.keys())
    for short in ids:
        for longer in ids:
            if short == longer:
                continue
            if str(short) in str(longer) and len(str(short)) < len(str(longer)):
                hits.pop(short, None)
                break


def _normalize_ocr_digits(raw: str) -> str:
    """I/l/|/T часто путаются с «1» на бейджах вроде 111."""
    s = raw.upper().replace("I", "1").replace("L", "1").replace("|", "1").replace("T", "1")
    return re.sub(r"\D", "", s)


def _ids_with_pos_from_texts(
    texts, valid_ids: set[int], ox: int, oy: int, scale: float
) -> list[tuple[int, float, int, int]]:
    """(biz_id, conf, badge_cx, badge_cy) — центр OCR-бейджа."""
    found: list[tuple[int, float, int, int]] = []
    for item in texts:
        if len(item) < 3:
            continue
        box, raw, conf = item[0], str(item[1]).strip(), float(item[2] or 0)
        digits = _normalize_ocr_digits(raw)
        if not digits:
            continue
        xs = [p[0] for p in box]
        ys = [p[1] for p in box]
        cx = int(ox + (sum(xs) / len(xs)) / scale)
        cy = int(oy + (sum(ys) / len(ys)) / scale)
        for bid, c in _valid_ids_from_digits(digits, conf, valid_ids):
            # точное 2–3-значное (111): EasyOCR часто даёт conf 0.1–0.2
            exact = bid in valid_ids and str(bid) == digits and len(digits) >= 2
            min_c = 0.08 if exact else 0.30
            if c >= min_c:
                found.append((bid, max(c, 0.35) if exact else c, cx, cy))
    return found


def _nearest_tip_above_badge(
    pins: list[tuple[int, int, int, int, int, int]],
    bx: int,
    by: int,
) -> tuple[int, int] | None:
    """Остриё GPS над бейджем: tip чуть выше/у номера, близко по X."""
    best = None
    best_score = 1e18
    for tip_x, tip_y, *_rest in pins:
        dx = abs(tip_x - bx)
        # tip выше центра бейджа; небольшой запас вниз (центр vs верх бейджа)
        dy = by - tip_y
        if dy < -25:
            continue
        if dy > 100:
            continue
        if dx > 70:
            continue
        score = dx * 3.0 + abs(dy - 25)  # идеально tip ~25px над центром бейджа
        if score < best_score:
            best_score = score
            best = (tip_x, tip_y)
    return best


def _ocr_red_badges_near_tip(
    img: np.ndarray,
    tip_x: int,
    tip_y: int,
    valid_ids: set[int],
    reader,
) -> list[tuple[int, float, int, int]]:
    """Запасной путь: красные бейджи у острия → (id, conf, tip_x, tip_y)."""
    H, W = img.shape[:2]
    x0, x1 = max(0, tip_x - 55), min(W, tip_x + 55)
    y0, y1 = max(0, tip_y - 30), min(H, tip_y + 100)
    roi = img[y0:y1, x0:x1]
    if roi.size == 0:
        return []
    hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
    mask = cv2.bitwise_or(
        cv2.inRange(hsv, (0, 70, 70), (12, 255, 255)),
        cv2.inRange(hsv, (168, 70, 70), (180, 255, 255)),
    )
    cnts, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    found: list[tuple[int, float, int, int]] = []
    for c in cnts:
        area = float(cv2.contourArea(c))
        if area < 60 or area > 5000:
            continue
        x, y, w, h = cv2.boundingRect(c)
        if h < 10 or w < 6 or h > 70 or w > 55:
            continue
        if h < w * 0.7 and w > 35:
            continue
        badge = roi[y : y + h, x : x + w]
        big = cv2.resize(badge, None, fx=8.0, fy=8.0, interpolation=cv2.INTER_CUBIC)
        for im in (big, cv2.cvtColor(255 - cv2.cvtColor(big, cv2.COLOR_BGR2GRAY), cv2.COLOR_GRAY2BGR)):
            for bid, conf, _bx, _by in _ids_with_pos_from_texts(
                _readtext(im, reader), valid_ids, x0 + x, y0 + y, 8.0
            ):
                found.append((bid, conf, tip_x, tip_y))
    return found


def read_ids_for_pins(
    img: np.ndarray,
    pins: list[tuple[int, int, int, int, int, int]],
    valid_ids: set[int],
    reader,
) -> dict[int, tuple[int, int, float]]:
    """
    biz_id -> (tip_x, tip_y, conf).
    Сначала читаем бейдж, затем якорим к острию GPS НАД этим бейджем
    (а не «первый попавшийся пин» — иначе №3 уезжает в другой город).
    """
    H, W = img.shape[:2]
    # bid -> (conf, tip_x, tip_y, badge_x)
    best: dict[int, tuple[float, int, int, int]] = {}

    for tip_x, tip_y, x, y, w, h in pins:
        pad_x = max(55, w // 2 + 25)
        badge_h = max(70, min(140, h // 2 + 55))
        regions = [
            (max(0, tip_x - pad_x), max(0, tip_y - 5), min(W, tip_x + pad_x), min(H, tip_y + badge_h)),
            (max(0, x - 15), max(0, y + int(h * 0.40)), min(W, x + w + 15), min(H, y + h + 12)),
        ]
        local: dict[int, tuple[float, int, int]] = {}  # bid -> conf, bx, by
        for x0, y0, x1, y1 in regions:
            crop = img[y0:y1, x0:x1]
            if crop.size == 0:
                continue
            scale = 3.0
            crop = cv2.resize(crop, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
            for bid, conf, bx, by in _ids_with_pos_from_texts(
                _readtext(crop, reader), valid_ids, x0, y0, scale
            ):
                if bid not in local or conf > local[bid][0]:
                    local[bid] = (conf, bx, by)
        if not local:
            for bid, conf, _px, _py in _ocr_red_badges_near_tip(
                img, tip_x, tip_y, valid_ids, reader
            ):
                if bid not in local or conf > local[bid][0]:
                    local[bid] = (conf, tip_x, tip_y + 20)
        _suppress_substring_ids(local)

        for bid, (conf, bx, by) in local.items():
            tip = _nearest_tip_above_badge(pins, bx, by)
            if tip is None:
                # бейдж у текущего пина — используем его остриё
                if abs(bx - tip_x) <= 90 and -15 <= (by - tip_y) <= 120:
                    tip = (tip_x, tip_y)
                else:
                    continue
            px, py = tip
            if bid not in best or conf > best[bid][0]:
                best[bid] = (conf, px, py, bx)

    # жадно: длинные ID первыми, один tip — один основной ID
    ordered = sorted(
        best.items(),
        key=lambda kv: (len(str(kv[0])), kv[1][0]),
        reverse=True,
    )
    out: dict[int, tuple[int, int, float]] = {}
    claimed: set[tuple[int, int]] = set()
    for bid, (conf, px, py, bx) in ordered:
        key = (px, py)
        if key in claimed:
            # второй номер у того же острия (42/43): сдвиг по X бейджа
            px = int(bx)
            key = (px, py)
            if key in claimed:
                px = px + 16
                key = (px, py)
        out[bid] = (px, py, conf)
        claimed.add(key)
    return out


def scale_to_osnova(
    px: int, py: int, src_w: int, src_h: int, dst_w: int, dst_h: int
) -> tuple[int, int]:
    """Простая растяжка tip → osnova (fallback, если affine недоступен)."""
    if src_w == dst_w and src_h == dst_h:
        return int(px), int(py)
    return int(round(px * dst_w / max(src_w, 1))), int(round(py * dst_h / max(src_h, 1)))


def _ui_mask_inv(img: np.ndarray) -> np.ndarray:
    """Инвертированная маска UI (пины/бейджи/жёлтые кольца) для feature matching."""
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    red = cv2.bitwise_or(
        cv2.inRange(hsv, (0, 80, 80), (12, 255, 255)),
        cv2.inRange(hsv, (165, 80, 80), (180, 255, 255)),
    )
    yellow = cv2.inRange(hsv, (18, 80, 80), (40, 255, 255))
    m = cv2.bitwise_or(red, yellow)
    m = cv2.dilate(m, np.ones((9, 9), np.uint8), iterations=2)
    return cv2.bitwise_not(m)


def estimate_src_to_osnova(
    src: np.ndarray, osnova: np.ndarray, min_inliers: int = 80
) -> np.ndarray | None:
    """
    Affine 2×3: точка на категорийной карте → osnova.
    Нужен, когда кадр/масштаб карты ≠ osnova (auto/sto/razvlecheniya ≈ 2604×2536
    при osnova 2560×2560 — это не stretch, а zoom+offset).
    """
    sh, sw = src.shape[:2]
    oh, ow = osnova.shape[:2]
    if sw == ow and sh == oh:
        return np.array([[1.0, 0.0, 0.0], [0.0, 1.0, 0.0]], dtype=np.float64)

    g1 = cv2.cvtColor(src, cv2.COLOR_BGR2GRAY)
    g2 = cv2.cvtColor(osnova, cv2.COLOR_BGR2GRAY)
    mask1 = _ui_mask_inv(src)
    orb = cv2.ORB_create(8000)
    kp1, des1 = orb.detectAndCompute(g1, mask1)
    kp2, des2 = orb.detectAndCompute(g2, None)
    if des1 is None or des2 is None or len(kp1) < 30 or len(kp2) < 30:
        return None

    bf = cv2.BFMatcher(cv2.NORM_HAMMING, crossCheck=False)
    pairs = bf.knnMatch(des1, des2, k=2)
    good: list = []
    for pair in pairs:
        if len(pair) < 2:
            continue
        m, n = pair
        if m.distance < 0.75 * n.distance:
            good.append(m)
    if len(good) < 30:
        return None

    src_pts = np.float32([kp1[m.queryIdx].pt for m in good]).reshape(-1, 1, 2)
    dst_pts = np.float32([kp2[m.trainIdx].pt for m in good]).reshape(-1, 1, 2)
    A, inl = cv2.estimateAffine2D(
        src_pts, dst_pts, method=cv2.RANSAC, ransacReprojThreshold=5.0
    )
    if A is None or inl is None or int(inl.sum()) < min_inliers:
        return None
    return A.astype(np.float64)


def apply_src_to_osnova(
    px: int,
    py: int,
    src_w: int,
    src_h: int,
    dst_w: int,
    dst_h: int,
    affine: np.ndarray | None,
) -> tuple[int, int]:
    """Tip → osnova через affine (предпочтительно) или stretch-fallback."""
    if affine is not None:
        p = np.array([[[float(px), float(py)]]], dtype=np.float32)
        q = cv2.transform(p, affine.astype(np.float32))[0, 0]
        ox = int(round(float(q[0])))
        oy = int(round(float(q[1])))
        ox = max(0, min(dst_w - 1, ox))
        oy = max(0, min(dst_h - 1, oy))
        return ox, oy
    return scale_to_osnova(px, py, src_w, src_h, dst_w, dst_h)


def ensure_osnova_size(target: int = UNIFIED_MAP_SIZE) -> list[str]:
    """
    Приводит только osnova.png к target×target (равномерно).
    Категорийные карты с иным кадром (auto/sto/razvlecheniya) НЕ растягиваем —
    tip переносится через affine estimate_src_to_osnova.
    """
    changed: list[str] = []
    path = OSNOVA_PATH
    if not os.path.isfile(path):
        return changed
    img = cv2.imread(path, cv2.IMREAD_UNCHANGED)
    if img is None:
        return changed
    h, w = img.shape[:2]
    if w == target and h == target:
        return changed
    interp = cv2.INTER_AREA if (w > target or h > target) else cv2.INTER_CUBIC
    out = cv2.resize(img, (target, target), interpolation=interp)
    cv2.imwrite(path, out, [cv2.IMWRITE_PNG_COMPRESSION, 3])
    changed.append(f"osnova.png: {w}x{h} → {target}x{target}")
    return changed


def index_category(
    conn: sqlite3.Connection,
    category: str,
    subdir: str,
    ids: list[int],
    reader,
    osnova_w: int,
    osnova_h: int,
    osnova_img: np.ndarray | None = None,
) -> tuple[int, list[int]]:
    path = map_file_for_subdir(subdir)
    if not os.path.isfile(path):
        raise FileNotFoundError(f"Нет файла карты: {path}")

    img = cv2.imread(path)
    if img is None:
        raise RuntimeError(f"Не удалось открыть {path}")
    src_h, src_w = img.shape[:2]

    affine: np.ndarray | None = None
    if src_w != osnova_w or src_h != osnova_h:
        if osnova_img is None:
            osnova_img = cv2.imread(OSNOVA_PATH)
        if osnova_img is not None:
            affine = estimate_src_to_osnova(img, osnova_img)
        if affine is not None:
            print(
                f"   ℹ {os.path.basename(path)} {src_w}x{src_h} → affine→osnova "
                f"{osnova_w}x{osnova_h} "
                f"(s≈{affine[0,0]:.4f}/{affine[1,1]:.4f}, "
                f"t≈({affine[0,2]:.0f},{affine[1,2]:.0f}))",
                flush=True,
            )
        else:
            print(
                f"   ⚠ {os.path.basename(path)} {src_w}x{src_h}: affine не найден, "
                f"fallback stretch → {osnova_w}x{osnova_h}",
                flush=True,
            )

    # АЗС: на AZC.png бейджи 0–9, в БД id = 200 + N
    if category == AZS_CATEGORY:
        ocr_ids = [int(i) - AZS_ID_BASE for i in ids]
        ocr_to_db = {d: azs_db_id(d) for d in ocr_ids}
    else:
        ocr_ids = list(ids)
        ocr_to_db = {i: i for i in ocr_ids}

    valid = set(ocr_ids)
    pins = detect_pin_bboxes(img, len(ocr_ids))
    labeled = read_ids_for_pins(img, pins, valid, reader)

    missing = sorted(ocr_to_db[d] for d in (valid - set(labeled.keys())))
    if not labeled:
        raise RuntimeError(
            f"Категория «{category}»: не распознано ни одного ID "
            f"(пинов={len(pins)}). Файл: {os.path.basename(path)}"
        )

    cur = conn.cursor()
    # сбрасываем старые координаты категории, затем пишем только уверенные OCR
    cur.execute(
        "UPDATE businesses SET pos_x=NULL, pos_y=NULL WHERE category=?",
        (category,),
    )
    for ocr_id, (tip_x, tip_y, _conf) in labeled.items():
        biz_id = ocr_to_db[ocr_id]
        ox, oy = apply_src_to_osnova(
            tip_x, tip_y, src_w, src_h, osnova_w, osnova_h, affine
        )
        cur.execute(
            "UPDATE businesses SET pos_x=?, pos_y=? WHERE id=? AND category=?",
            (ox, oy, biz_id, category),
        )
    conn.commit()
    return len(labeled), missing


def main() -> int:
    if not os.path.isfile(OSNOVA_PATH):
        print(f"❌ Нет osnova.png: {OSNOVA_PATH}")
        return 1

    changed = ensure_osnova_size(UNIFIED_MAP_SIZE)
    if changed:
        print("🔧 osnova приведена к единому размеру:", flush=True)
        for line in changed:
            print(f"   {line}", flush=True)
    else:
        print(f"✅ osnova.png: {UNIFIED_MAP_SIZE}x{UNIFIED_MAP_SIZE}", flush=True)

    osnova = cv2.imread(OSNOVA_PATH)
    if osnova is None:
        print("❌ Не удалось прочитать osnova.png")
        return 1
    osnova_h, osnova_w = osnova.shape[:2]
    if osnova_w != UNIFIED_MAP_SIZE or osnova_h != UNIFIED_MAP_SIZE:
        print(
            f"❌ osnova.png должна быть {UNIFIED_MAP_SIZE}x{UNIFIED_MAP_SIZE}, "
            f"сейчас {osnova_w}x{osnova_h}"
        )
        return 1
    print(f"🗺 osnova.png: {osnova_w}x{osnova_h}", flush=True)
    print(f"📂 maps_BR: {MAPS_BR_DIR}", flush=True)
    print(f"🗄 DB: {DB_PATH}", flush=True)
    print("⏳ EasyOCR…", flush=True)

    import easyocr

    reader = easyocr.Reader(["en"], gpu=False, verbose=False)
    print("✅ EasyOCR готов", flush=True)

    conn = sqlite3.connect(DB_PATH)
    ensure_pos_columns(conn)

    errors: list[str] = []
    incomplete: list[str] = []
    for category, subdir in SUBDIRS_MAP.items():
        ids = BUSINESS_SEED_IDS.get(category) or []
        print(f"→ {category} ({len(ids)} id)…", flush=True)
        try:
            n, missing = index_category(
                conn, category, subdir, ids, reader, osnova_w, osnova_h, osnova
            )
            if missing:
                incomplete.append(category)
                print(
                    f"Категория {category}: размещено {n}/{len(ids)} бизнесов в БД. "
                    f"Не найдены ID: {missing}",
                    flush=True,
                )
            else:
                print(
                    f"Категория {category}: успешно размещено {n} бизнесов в БД.",
                    flush=True,
                )
        except Exception as e:
            errors.append(str(e))
            print(f"❌ {e}", flush=True)

    conn.close()
    if errors:
        print(f"\n⚠ Ошибки: {len(errors)}; неполные: {len(incomplete)}")
        return 2
    if incomplete:
        print(f"\n⚠ Частично: {len(incomplete)} категорий без полного набора меток.")
        return 0
    print("\n✅ Все категории размечены полностью.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
