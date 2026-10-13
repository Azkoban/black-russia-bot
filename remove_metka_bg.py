"""
Удаляет чёрный (или почти чёрный) фон у GPS-метки Metka.png.

Примеры:
    python remove_metka_bg.py
    python remove_metka_bg.py --src Metka.png --out Metka.png
    python remove_metka_bg.py --thresh 40 --soft 14

По умолчанию сохраняет бэкап исходника: Metka_with_bg.png
"""
from __future__ import annotations

import argparse
import os
from collections import deque

from PIL import Image

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _is_bg(r: int, g: int, b: int, thresh: int) -> bool:
    """Тёмный фон без «красности» пина (r заметно больше g/b)."""
    if max(r, g, b) > thresh:
        return False
    # края antialias иногда чуть краснее — отсекаем явный пин
    if r >= g + 18 and r >= b + 18 and r > thresh // 2:
        return False
    return True


def remove_dark_background(
    img: Image.Image,
    *,
    thresh: int = 36,
    soft: int = 14,
) -> Image.Image:
    """
    Flood-fill с краёв по тёмным пикселям + мягкая альфа на границе.
    """
    rgba = img.convert("RGBA")
    w, h = rgba.size
    px = rgba.load()

    bg_mask = [[False] * w for _ in range(h)]
    q: deque[tuple[int, int]] = deque()

    def try_seed(x: int, y: int) -> None:
        r, g, b, _a = px[x, y]
        if _is_bg(r, g, b, thresh) and not bg_mask[y][x]:
            bg_mask[y][x] = True
            q.append((x, y))

    for x in range(w):
        try_seed(x, 0)
        try_seed(x, h - 1)
    for y in range(h):
        try_seed(0, y)
        try_seed(w - 1, y)

    while q:
        x, y = q.popleft()
        for nx, ny in ((x - 1, y), (x + 1, y), (x, y - 1), (x, y + 1)):
            if nx < 0 or ny < 0 or nx >= w or ny >= h:
                continue
            if bg_mask[ny][nx]:
                continue
            r, g, b, _a = px[nx, ny]
            if _is_bg(r, g, b, thresh + soft):
                bg_mask[ny][nx] = True
                q.append((nx, ny))

    out = Image.new("RGBA", (w, h))
    out_px = out.load()
    soft_f = float(max(1, soft))

    for y in range(h):
        for x in range(w):
            r, g, b, a = px[x, y]
            if bg_mask[y][x]:
                # мягкий край: чем светлее/краснее, тем меньше прозрачность
                lum = max(r, g, b)
                if lum <= thresh:
                    out_px[x, y] = (r, g, b, 0)
                else:
                    t = (lum - thresh) / soft_f
                    t = 0.0 if t < 0 else (1.0 if t > 1 else t)
                    # на границе фона оставляем слабый альфа только не-фону
                    if _is_bg(r, g, b, thresh):
                        out_px[x, y] = (r, g, b, 0)
                    else:
                        out_px[x, y] = (r, g, b, int(a * t))
            else:
                # подчистка одиночных почти-чёрных пикселей вне заливки
                if max(r, g, b) <= thresh // 2 and r < 25:
                    out_px[x, y] = (r, g, b, 0)
                else:
                    out_px[x, y] = (r, g, b, a)
    return out


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Удаление фона у Metka.png")
    p.add_argument(
        "--src",
        default=os.path.join(BASE_DIR, "Metka.png"),
        help="исходный PNG",
    )
    p.add_argument(
        "--out",
        default=os.path.join(BASE_DIR, "Metka.png"),
        help="куда сохранить результат",
    )
    p.add_argument(
        "--backup",
        default=os.path.join(BASE_DIR, "Metka_with_bg.png"),
        help="бэкап исходника (пустая строка = без бэкапа)",
    )
    p.add_argument("--thresh", type=int, default=36, help="порог «тёмного» фона")
    p.add_argument("--soft", type=int, default=14, help="мягкость края")
    args = p.parse_args(argv)

    if not os.path.isfile(args.src):
        print(f"Нет файла: {args.src}")
        return 1

    src = Image.open(args.src)
    if args.backup:
        # бэкап только если ещё нет (не затираем оригинал при повторном запуске)
        if not os.path.isfile(args.backup):
            src.convert("RGBA").save(args.backup, "PNG")
            print(f"Бэкап: {args.backup}")
        else:
            print(f"Бэкап уже есть: {args.backup}")

    result = remove_dark_background(src, thresh=args.thresh, soft=args.soft)
    result.save(args.out, "PNG")
    # статистика
    zeros = sum(1 for a in result.getdata(3) if a == 0)
    total = result.width * result.height
    print(
        f"Готово: {args.out} ({result.width}x{result.height}), "
        f"прозрачных ≈ {zeros * 100 / total:.1f}%"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
