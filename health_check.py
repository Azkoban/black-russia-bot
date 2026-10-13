"""
Проверка целостности и работоспособности IZNANKA-бота.

Запуск:
    python health_check.py
    python health_check.py --full
    python health_check.py --full --out health_check_last.json

Код выхода: 0 — ошибок нет, 1 — есть ошибки, 2 — фатал скрипта.
"""
from __future__ import annotations

import argparse
import ast
import json
import os
import py_compile
import sqlite3
import sys
import tempfile
import time
import traceback
from datetime import datetime
from typing import Any, Callable

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

CRITICAL_PY = ("bot.py", "db.py", "health_check.py")
OPTIONAL_PY = (
    "map_indexer.py",
    "report_ocr_finance.py",
    "render_all_maps.py",
    "build.py",
    "_verify_markers.py",
    "load_test.py",
)
REQUIRED_PATHS = (
    "bot.py",
    "db.py",
    "finances",
    "maps_BR",
    os.path.join("maps_BR", "osnova.png"),
    "finance_confirmed_gt.json",
)
JSON_FILES = (
    "finance_confirmed_gt.json",
)
FULL_EXTRA_SYMBOLS = {
    "is_admin",
    "is_owner",
    "is_staff",
    "admin_panel_kb",
    "register_finance_recalc",
    "set_user_mute",
    "clear_user_mute",
    "grant_temp_admin",
    "wipe_private_chat",
    "MuteGuardMiddleware",
    "MaintenanceGuardMiddleware",
    "run_nightly_health_check",
    "scheduled_maintenance_loop",
    "maybe_notify_staff_ocr_queue",
    "resolve_user_ref",
    "finance_image_path",
    "has_finance_stats",
    "cmd_stopbot",
    "cmd_startbot",
    "cmd_fullcheck",
    "main",
}


class CheckResult:
    __slots__ = ("name", "ok", "detail", "error")

    def __init__(
        self,
        name: str,
        ok: bool,
        detail: str = "",
        error: str = "",
    ):
        self.name = name
        self.ok = ok
        self.detail = detail
        self.error = error

    def as_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"name": self.name, "ok": self.ok}
        if self.detail:
            d["detail"] = self.detail
        if self.error:
            d["error"] = self.error
        return d


def _run(name: str, fn: Callable[[], str | None]) -> CheckResult:
    try:
        detail = fn() or ""
        return CheckResult(name, True, detail=detail)
    except Exception as e:
        return CheckResult(
            name,
            False,
            error=f"{type(e).__name__}: {e}",
        )


def check_py_compile(rel: str) -> str:
    path = os.path.join(BASE_DIR, rel)
    if not os.path.isfile(path):
        raise FileNotFoundError(rel)
    py_compile.compile(path, doraise=True)
    return "OK"


def check_ast_parse(rel: str) -> str:
    path = os.path.join(BASE_DIR, rel)
    with open(path, "r", encoding="utf-8") as f:
        src = f.read()
    ast.parse(src, filename=rel)
    return f"{len(src)} bytes"


def check_path_exists(rel: str) -> str:
    path = os.path.join(BASE_DIR, rel)
    if not os.path.exists(path):
        raise FileNotFoundError(rel)
    if os.path.isdir(path):
        n = sum(1 for _ in os.scandir(path))
        return f"dir, entries≈{n}"
    return f"file, {os.path.getsize(path)} bytes"


def check_json(rel: str) -> str:
    path = os.path.join(BASE_DIR, rel)
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if isinstance(data, dict):
        return f"object keys={len(data)}"
    if isinstance(data, list):
        return f"list len={len(data)}"
    return type(data).__name__


def check_sqlite() -> str:
    db_path = os.environ.get("DB_PATH") or os.path.join(BASE_DIR, "database.db")
    if not os.path.isfile(db_path):
        raise FileNotFoundError(db_path)
    conn = sqlite3.connect(db_path, timeout=30)
    try:
        row = conn.execute("PRAGMA integrity_check").fetchone()
        status = (row[0] if row else "") or ""
        if status.lower() != "ok":
            raise RuntimeError(f"integrity_check={status}")
        tables = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        required = {
            "users",
            "businesses",
            "bot_meta",
            "moderators",
            "finance_ocr_reports",
            "user_mutes",
            "temp_admins",
        }
        missing = sorted(required - tables)
        if missing:
            raise RuntimeError(f"missing tables: {', '.join(missing)}")
        biz_n = conn.execute("SELECT COUNT(*) FROM businesses").fetchone()[0]
        user_n = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        return f"OK; businesses={biz_n}, users={user_n}"
    finally:
        conn.close()


def _finance_png_index() -> dict[int, str]:
    index: dict[int, str] = {}
    fin_root = os.path.join(BASE_DIR, "finances")
    subdirs = [
        d
        for d in os.listdir(fin_root)
        if os.path.isdir(os.path.join(fin_root, d)) and d != "temp"
    ]
    if not subdirs:
        raise RuntimeError("finances/* пусто")
    for sub in subdirs:
        folder = os.path.join(fin_root, sub)
        for name in os.listdir(folder):
            if not name.lower().endswith(".png"):
                continue
            stem = name[:-4]
            if stem.isdigit():
                index[int(stem)] = os.path.join(folder, name)
    return index


def check_finance_assets(sample_limit: int = 80, full: bool = False) -> str:
    """Проверяет PNG финок: выборка или все файлы (--full)."""
    from PIL import Image  # noqa: WPS433

    db_path = os.environ.get("DB_PATH") or os.path.join(BASE_DIR, "database.db")
    if not os.path.isfile(db_path):
        raise FileNotFoundError("database.db")

    index = _finance_png_index()

    conn = sqlite3.connect(db_path, timeout=30)
    try:
        ids = [
            int(r[0])
            for r in conn.execute(
                "SELECT id FROM businesses ORDER BY id"
            ).fetchall()
        ]
    finally:
        conn.close()

    if not ids and not full:
        return "businesses пусто — пропуск выборки PNG"

    if full:
        # все PNG на диске + сверка с businesses
        paths = list(index.values())
        corrupt: list[str] = []
        ok_n = 0
        for path in paths:
            try:
                with Image.open(path) as im:
                    im.verify()
                ok_n += 1
            except Exception:
                corrupt.append(os.path.basename(path))
        missing_biz = [bid for bid in ids if bid not in index]
        detail = (
            f"FULL png={len(paths)}, ok={ok_n}, corrupt={len(corrupt)}, "
            f"biz_without_fin={len(missing_biz)}, businesses={len(ids)}"
        )
        if corrupt:
            raise RuntimeError(detail + f" | битые: {corrupt[:20]}")
        return detail

    step = max(1, len(ids) // sample_limit)
    sample = ids[::step][:sample_limit]
    missing = []
    corrupt = []
    ok_n = 0
    for bid in sample:
        path = index.get(bid)
        if not path or not os.path.isfile(path):
            missing.append(bid)
            continue
        try:
            with Image.open(path) as im:
                im.verify()
            ok_n += 1
        except Exception:
            corrupt.append(bid)

    detail = (
        f"sampled={len(sample)}/{len(ids)}, ok={ok_n}, "
        f"missing={len(missing)}, corrupt={len(corrupt)}, "
        f"index_png={len(index)}"
    )
    # missing — нормально (не у всех бизнесов есть финка); битые PNG — ошибка
    if corrupt:
        raise RuntimeError(detail + f" | битые: {corrupt[:12]}")
    if missing:
        detail += f" | без финки (ок): {missing[:8]}"
    return detail


def check_maps_br(full: bool = False) -> str:
    from PIL import Image  # noqa: WPS433

    root = os.path.join(BASE_DIR, "maps_BR")
    osnova = os.path.join(root, "osnova.png")
    if not os.path.isfile(osnova):
        raise FileNotFoundError("maps_BR/osnova.png")
    with Image.open(osnova) as im:
        w, h = im.size
        im.verify()
    pngs = [
        n for n in os.listdir(root) if n.lower().endswith(".png")
    ]
    names = sorted(pngs) if full else sorted(pngs)[:20]
    checked = 0
    bad = []
    for name in names:
        path = os.path.join(root, name)
        try:
            with Image.open(path) as im:
                im.verify()
            checked += 1
        except Exception:
            bad.append(name)
    if bad:
        raise RuntimeError(f"битые карты: {bad[:12]}")
    mode = "FULL" if full else "sample"
    return f"{mode} osnova={w}x{h}, png_total={len(pngs)}, verified={checked}"


def check_db_module_import() -> str:
    # Импорт db без побочных эффектов polling
    import importlib

    if "db" in sys.modules:
        mod = importlib.reload(sys.modules["db"])
    else:
        # гарантируем путь
        if BASE_DIR not in sys.path:
            sys.path.insert(0, BASE_DIR)
        mod = importlib.import_module("db")
    if not hasattr(mod, "db_pool"):
        raise RuntimeError("db.db_pool отсутствует")
    return "db imported"


def check_bot_helpers_smoke(full: bool = False) -> str:
    """Smoke по AST: ключевые символы bot.py."""
    path = os.path.join(BASE_DIR, "bot.py")
    with open(path, "r", encoding="utf-8") as f:
        tree = ast.parse(f.read(), filename="bot.py")
    names = {
        n.name
        for n in ast.walk(tree)
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    }
    required = {
        "is_admin",
        "is_owner",
        "admin_panel_kb",
        "register_finance_recalc",
        "set_user_mute",
        "grant_temp_admin",
        "wipe_private_chat",
        "MuteGuardMiddleware",
        "main",
    }
    if full:
        required |= FULL_EXTRA_SYMBOLS
    missing = sorted(required - names)
    if missing:
        raise RuntimeError(f"нет символов: {', '.join(missing)}")
    return f"symbols_ok={len(required)} (full={full})"


def check_all_project_py() -> str:
    """Компиляция всех .py в корне проекта."""
    files = sorted(
        n for n in os.listdir(BASE_DIR)
        if n.endswith(".py") and os.path.isfile(os.path.join(BASE_DIR, n))
    )
    if not files:
        raise RuntimeError("нет .py файлов")
    bad = []
    for name in files:
        try:
            py_compile.compile(os.path.join(BASE_DIR, name), doraise=True)
        except Exception as e:
            bad.append(f"{name}: {e}")
    if bad:
        raise RuntimeError("; ".join(bad[:8]))
    return f"compiled={len(files)}"


def check_gt_structure() -> str:
    path = os.path.join(BASE_DIR, "finance_confirmed_gt.json")
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict) or not data:
        raise RuntimeError("GT пуст или не object")
    bad_keys = []
    bad_vals = []
    for k, v in data.items():
        key = str(k)
        # ключи вида "24na7/10.png" или числовой id
        if not key or ("/" not in key and not key.isdigit()):
            bad_keys.append(key[:40])
            continue
        if not isinstance(v, dict):
            bad_vals.append(key[:40])
            continue
        for field in ("best", "worst", "avg"):
            if field not in v:
                bad_vals.append(f"{key}.{field}:missing")
            elif not isinstance(v[field], (int, float)):
                bad_vals.append(f"{key}.{field}")
    if bad_keys or bad_vals:
        raise RuntimeError(
            f"bad_keys={bad_keys[:5]} bad_vals={bad_vals[:8]}"
        )
    return f"gt_entries={len(data)}"


def check_handlers_ast() -> str:
    """Ловит дубли точных callback_data (F.data == ...) в bot.py."""
    import re

    path = os.path.join(BASE_DIR, "bot.py")
    with open(path, "r", encoding="utf-8") as f:
        src = f.read()
    exact = re.findall(r'F\.data\s*==\s*["\']([^"\']+)["\']', src)
    starts = re.findall(r'F\.data\.startswith\(\s*["\']([^"\']+)["\']', src)
    commands = re.findall(r'Command\(\s*["\']([^"\']+)["\']', src)
    exact_dupes = sorted({x for x in exact if exact.count(x) > 1})
    if exact_dupes:
        raise RuntimeError(f"дубли F.data == : {exact_dupes[:10]}")
    return (
        f"exact_cb={len(set(exact))}, startswith={len(set(starts))}, "
        f"commands={len(set(commands))}"
    )


def check_bot_runtime_import() -> str:
    """Полный импорт bot.py в отдельном процессе-смысле (этот процесс --full)."""
    import importlib

    os.environ.setdefault("OCR_DEBUG_IMAGE", "0")
    if BASE_DIR not in sys.path:
        sys.path.insert(0, BASE_DIR)
    # свежий импорт: если уже загружен — ошибка окружения, в subprocess обычно чисто
    if "bot" in sys.modules:
        mod = sys.modules["bot"]
    else:
        mod = importlib.import_module("bot")
    if not getattr(mod, "is_owner", None)(getattr(mod, "ADMIN_ID")):
        raise RuntimeError("is_owner(ADMIN_ID) != True")
    kb = mod.admin_panel_kb(mod.ADMIN_ID)
    if kb is None:
        raise RuntimeError("admin_panel_kb вернул None")
    if not hasattr(mod, "dp") or not hasattr(mod, "bot"):
        raise RuntimeError("нет dp/bot")
    return "bot import + is_owner + admin_panel_kb OK"


def check_writable_temp() -> str:
    os.makedirs(os.path.join(BASE_DIR, "finances", "temp"), exist_ok=True)
    fd, path = tempfile.mkstemp(
        prefix="hc_", suffix=".tmp", dir=os.path.join(BASE_DIR, "finances", "temp")
    )
    try:
        os.write(fd, b"ok")
    finally:
        os.close(fd)
        try:
            os.remove(path)
        except OSError:
            pass
    return "temp writable"


def run_all_checks(full: bool = False) -> dict[str, Any]:
    started = time.time()
    results: list[CheckResult] = []

    for rel in CRITICAL_PY:
        results.append(_run(f"compile:{rel}", lambda r=rel: check_py_compile(r)))
        results.append(_run(f"ast:{rel}", lambda r=rel: check_ast_parse(r)))

    for rel in OPTIONAL_PY:
        path = os.path.join(BASE_DIR, rel)
        if os.path.isfile(path):
            results.append(_run(f"compile:{rel}", lambda r=rel: check_py_compile(r)))

    for rel in REQUIRED_PATHS:
        results.append(_run(f"path:{rel}", lambda r=rel: check_path_exists(r)))

    for rel in JSON_FILES:
        results.append(_run(f"json:{rel}", lambda r=rel: check_json(r)))

    results.append(_run("sqlite_integrity", check_sqlite))
    results.append(_run("db_import", check_db_module_import))
    results.append(
        _run("bot_symbols", lambda: check_bot_helpers_smoke(full=full))
    )
    results.append(_run("maps_BR", lambda: check_maps_br(full=full)))
    results.append(
        _run(
            "finance_png_full" if full else "finance_png_sample",
            lambda: check_finance_assets(full=full),
        )
    )
    results.append(_run("temp_writable", check_writable_temp))

    if full:
        results.append(_run("all_py_compile", check_all_project_py))
        results.append(_run("gt_structure", check_gt_structure))
        results.append(_run("handlers_ast", check_handlers_ast))
        results.append(_run("bot_runtime_import", check_bot_runtime_import))

    errors = [r for r in results if not r.ok]
    report = {
        "ok": len(errors) == 0,
        "mode": "full" if full else "nightly",
        "started_at": datetime.now().isoformat(timespec="seconds"),
        "duration_sec": round(time.time() - started, 3),
        "checks_total": len(results),
        "errors_count": len(errors),
        "checks": [r.as_dict() for r in results],
        "errors": [r.as_dict() for r in errors],
    }
    return report


def format_report_text(report: dict[str, Any]) -> str:
    mode = report.get("mode") or "nightly"
    title = (
        "🛠 <b>Полная принудительная проверка кода</b>"
        if mode == "full"
        else "🛠 <b>Отчёт о технических работах</b>"
    )
    lines = [
        title,
        f"Режим: <b>{mode}</b>",
        f"Время: <code>{report.get('started_at', '—')}</code>",
        f"Длительность проверки: <b>{report.get('duration_sec', 0)}</b> сек.",
        f"Проверок: <b>{report.get('checks_total', 0)}</b>",
        f"Ошибок: <b>{report.get('errors_count', 0)}</b>",
        "",
    ]
    if report.get("ok"):
        lines.append("✅ Критических ошибок не выявлено. Бот готов к работе.")
    else:
        lines.append("❌ Обнаружены проблемы:")
        for err in report.get("errors") or []:
            lines.append(
                f"• <b>{err.get('name')}</b>: "
                f"<code>{(err.get('error') or '')[:200]}</code>"
            )
    # краткий список успешных
    ok_names = [
        c["name"] for c in (report.get("checks") or []) if c.get("ok")
    ]
    if ok_names:
        lines.append("")
        lines.append(
            "✅ OK: " + ", ".join(ok_names[:18])
            + ("…" if len(ok_names) > 18 else "")
        )
    return "\n".join(lines)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Health check IZNANKA bot")
    p.add_argument(
        "--out",
        default=os.path.join(BASE_DIR, "health_check_last.json"),
        help="путь к JSON-отчёту",
    )
    p.add_argument(
        "--full",
        action="store_true",
        help="полная принудительная проверка (все PNG, импорт bot, хендлеры)",
    )
    p.add_argument("--quiet", action="store_true")
    args = p.parse_args(argv)

    try:
        report = run_all_checks(full=bool(args.full))
    except Exception:
        traceback.print_exc()
        report = {
            "ok": False,
            "started_at": datetime.now().isoformat(timespec="seconds"),
            "duration_sec": 0,
            "checks_total": 0,
            "errors_count": 1,
            "checks": [],
            "errors": [
                {
                    "name": "health_check_fatal",
                    "ok": False,
                    "error": traceback.format_exc()[-500:],
                }
            ],
        }
        try:
            with open(args.out, "w", encoding="utf-8") as f:
                json.dump(report, f, ensure_ascii=False, indent=2)
        except Exception:
            pass
        return 2

    try:
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
    except Exception as e:
        if not args.quiet:
            print(f"cannot write report: {e}", file=sys.stderr)

    if not args.quiet:
        print(format_report_text(report).replace("<b>", "").replace("</b>", "")
              .replace("<code>", "").replace("</code>", ""))
        print(f"\nJSON: {args.out}")

    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
