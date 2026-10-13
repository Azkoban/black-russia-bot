#!/usr/bin/env python3
"""Сверка pos_x/pos_y в БД с ID на метках карт (детект + EasyOCR)."""
from __future__ import annotations

import sqlite3
import sys

import cv2
import easyocr

from bot import BUSINESS_SEED_IDS, DB_PATH, SUBDIRS_MAP
from map_indexer import (
    OSNOVA_PATH,
    apply_src_to_osnova,
    detect_pin_bboxes,
    estimate_src_to_osnova,
    map_file_for_subdir,
    read_ids_for_pins,
)


def main() -> int:
    osnova = cv2.imread(OSNOVA_PATH)
    oh, ow = osnova.shape[:2]
    print("Loading EasyOCR...")
    reader = easyocr.Reader(["en"], gpu=False, verbose=False)
    conn = sqlite3.connect(DB_PATH)

    summary = []
    for cat, sub in SUBDIRS_MAP.items():
        ids = set(BUSINESS_SEED_IDS[cat])
        path = map_file_for_subdir(sub)
        img = cv2.imread(path)
        if img is None:
            print(f"NO FILE {cat}")
            continue
        sh, sw = img.shape[:2]
        affine = estimate_src_to_osnova(img, osnova) if (sw != ow or sh != oh) else None
        pins = detect_pin_bboxes(img, len(ids))
        ocr_map = read_ids_for_pins(img, pins, ids, reader)

        db = {
            r[0]: (r[1], r[2])
            for r in conn.execute(
                "SELECT id, pos_x, pos_y FROM businesses WHERE category=?", (cat,)
            )
        }

        ok = bad = miss_ocr = miss_db = 0
        mismatches = []
        for bid in sorted(ids):
            dbpos = db.get(bid)
            if not dbpos or dbpos[0] is None:
                miss_db += 1
                continue
            if bid not in ocr_map:
                miss_ocr += 1
                continue
            tx, ty, cf = ocr_map[bid]
            ox, oy = apply_src_to_osnova(tx, ty, sw, sh, ow, oh, affine)
            dist = ((ox - dbpos[0]) ** 2 + (oy - dbpos[1]) ** 2) ** 0.5
            if dist <= 30:
                ok += 1
            else:
                bad += 1
                mismatches.append(
                    f"  ID {bid}: DB=({dbpos[0]},{dbpos[1]}) OCR→osnova=({ox},{oy}) "
                    f"dist={dist:.0f}px conf={cf:.2f}"
                )

        status = "OK" if bad == 0 and miss_db == 0 else ("PARTIAL" if bad == 0 else "BAD")
        print(
            f"\n=== {status} {cat} | pins={len(pins)} ocr={len(ocr_map)}/{len(ids)} | "
            f"match={ok} mismatch={bad} no_ocr={miss_ocr} no_db={miss_db}"
        )
        for line in mismatches:
            print(line)
        summary.append((status, cat, ok, bad, miss_ocr, miss_db, len(ids)))

    print("\n==== SUMMARY ====")
    total_bad = 0
    for status, cat, ok, bad, miss_ocr, miss_db, n in summary:
        mark = {"OK": "✅", "PARTIAL": "⚠️", "BAD": "❌"}.get(status, "?")
        print(
            f"{mark} {cat}: verified_ok={ok}/{n}, mismatch={bad}, "
            f"unverifiable_ocr={miss_ocr}, no_db={miss_db}"
        )
        total_bad += bad
    conn.close()
    return 1 if total_bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
