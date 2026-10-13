"""
Нагрузочный тест Black Russia bot БЕЗ Telegram и без сети.

Бот не стартует polling: апдейты подаются прямо в Dispatcher (dp.feed_raw_update),
а bot.session заменён на MockSession (все вызовы Bot API перехватываются).
Используется КОПИЯ database.db (реальная БД не трогается).

Примеры:
    python load_test.py --scenario light
    python load_test.py --users 200 --rpm 1000 --duration 60 --scenario light
    python load_test.py --users 100 --rpm 120 --duration 30 --scenario heavy

Отчёт: консоль + load_test_report.json
"""
from __future__ import annotations

import argparse
import asyncio
import itertools
import json
import logging
import os
import random
import shutil
import sqlite3
import sys
import tempfile
import time
from collections import Counter
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
USER_ID_BASE = 1_000_000


def parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Load test for black-russia-bot (no Telegram, mocked Bot API)")
    p.add_argument("--users", type=int, default=1000, help="число синтетических пользователей (user_id от 1_000_000)")
    p.add_argument("--rpm", type=int, default=600, help="целевая нагрузка, апдейтов в минуту")
    p.add_argument("--duration", type=float, default=30.0, help="длительность подачи нагрузки, сек")
    p.add_argument("--scenario", choices=("light", "heavy"), default="light",
                   help="light = меню/callback; heavy = карты/OCR/watermark (нагружает CPU)")
    p.add_argument("--concurrency", type=int, default=200, help="макс. одновременных апдейтов (Semaphore)")
    p.add_argument("--request-timeout", type=float, default=60.0, help="таймаут на один апдейт, сек")
    p.add_argument("--cpu-workers", type=int, default=None, help="CPU_WORKERS бота (2–4)")
    p.add_argument("--no-throttle", action="store_true", help="выключить ThrottlingMiddleware")
    p.add_argument("--keep-db", action="store_true", help="не удалять временную копию БД")
    p.add_argument("--report", default=os.path.join(BASE_DIR, "load_test_report.json"))
    p.add_argument("--seed", type=int, default=None)
    p.add_argument("--log-level", default="ERROR", help="уровень логов бота во время теста (ERROR/WARNING/INFO)")
    return p.parse_args(argv)


# ============================================================
# Окружение ДО импорта bot (DB_PATH и пр. читаются при импорте)
# ============================================================
def prepare_env(args: argparse.Namespace) -> str:
    tmp_dir = tempfile.mkdtemp(prefix="br_loadtest_")
    db_copy = os.path.join(tmp_dir, "load_test.db")
    src = os.path.join(BASE_DIR, "database.db")
    if os.path.isfile(src):
        s = sqlite3.connect(src)
        d = sqlite3.connect(db_copy)
        try:
            s.backup(d)
        finally:
            d.close()
            s.close()
    os.environ["DB_PATH"] = db_copy
    os.environ["OCR_DEBUG_IMAGE"] = "0"
    if args.no_throttle:
        os.environ["THROTTLE_ENABLED"] = "0"
    if args.cpu_workers:
        os.environ["CPU_WORKERS"] = str(args.cpu_workers)
    return tmp_dir


# ============================================================
# Mock Bot API
# ============================================================
def make_mock_session_class():
    from aiogram.client.session.base import BaseSession
    from aiogram.types import Message, Chat

    class MockSession(BaseSession):
        """Перехватывает ВСЕ вызовы Bot API: сеть не используется."""

        def __init__(self) -> None:
            super().__init__()
            self.calls: Counter = Counter()
            self._mid = itertools.count(1_000_000_000)

        async def close(self) -> None:
            return None

        async def stream_content(self, *a, **kw):  # pragma: no cover
            if False:
                yield b""

        async def make_request(self, bot, method, timeout=None):
            name = type(method).__name__
            self.calls[name] += 1
            ret = method.__returning__
            if ret is bool:
                return True
            if name in ("GetChatMember",):
                raise RuntimeError("GetChatMember must be patched out in load test")
            chat_id = getattr(method, "chat_id", 0)
            if not isinstance(chat_id, int):
                chat_id = 0
            msg = Message(
                message_id=next(self._mid),
                date=datetime.now(),
                chat=Chat(id=chat_id, type="private"),
                text=getattr(method, "text", None),
            )
            msg = msg.as_(bot)
            if "list" in str(ret):
                return [msg]
            return msg

    return MockSession


# ============================================================
# Синтетические апдейты
# ============================================================
class UpdateFactory:
    def __init__(self) -> None:
        self._uid = itertools.count(1)
        self._mid = itertools.count(1)

    @staticmethod
    def _user(user_id: int) -> dict:
        return {"id": user_id, "is_bot": False, "first_name": f"LT{user_id}", "username": f"lt_{user_id}"}

    def _msg(self, user_id: int, text: str | None = None) -> dict:
        m = {
            "message_id": next(self._mid),
            "date": int(time.time()),
            "chat": {"id": user_id, "type": "private", "first_name": f"LT{user_id}"},
            "from": self._user(user_id),
        }
        if text is not None:
            m["text"] = text
        return m

    def message(self, user_id: int, text: str) -> dict:
        m = self._msg(user_id, text)
        if text.startswith("/"):
            cmd_len = len(text.split()[0])
            m["entities"] = [{"type": "bot_command", "offset": 0, "length": cmd_len}]
        return {"update_id": next(self._uid), "message": m}

    def callback(self, user_id: int, data: str) -> dict:
        bot_msg = self._msg(user_id, "menu")
        bot_msg["from"] = {"id": 7_000_000_000, "is_bot": True, "first_name": "BR", "username": "br_bot"}
        return {
            "update_id": next(self._uid),
            "callback_query": {
                "id": str(next(self._uid)),
                "from": self._user(user_id),
                "chat_instance": "lt",
                "message": bot_msg,
                "data": data,
            },
        }


# ============================================================
# Сценарии
# ============================================================
class Catalog:
    """Категории/ID из (временной копии) БД бота."""

    def __init__(self, bot_module) -> None:
        self.by_cat: dict[str, list[int]] = {}
        self.coords_ids: dict[str, list[int]] = {}
        self.fin_ids: dict[str, list[int]] = {}
        conn = sqlite3.connect(bot_module.DB_PATH)
        try:
            for biz_id, cat, px, py in conn.execute(
                "SELECT id, category, pos_x, pos_y FROM businesses ORDER BY id"
            ):
                self.by_cat.setdefault(cat, []).append(int(biz_id))
                if px is not None and py is not None:
                    self.coords_ids.setdefault(cat, []).append(int(biz_id))
                    sub = bot_module.SUBDIRS_MAP.get(cat, "")
                    path = os.path.join(bot_module.FINANCES_DIR, sub, f"{biz_id}.png")
                    if os.path.isfile(path):
                        self.fin_ids.setdefault(cat, []).append(int(biz_id))
        finally:
            conn.close()
        self.cats = sorted(self.by_cat)
        if not self.cats:
            raise SystemExit("В БД нет businesses — нечем нагружать бота")

    def foreign_id(self, cat: str, rng: random.Random) -> int:
        others = [c for c in self.cats if c != cat]
        return rng.choice(self.by_cat[rng.choice(others)]) if others else 999_999

    def heavy_target(self, rng: random.Random) -> tuple[str, int]:
        pool = self.fin_ids or self.coords_ids
        if not pool:
            cat = rng.choice(self.cats)
            return cat, rng.choice(self.by_cat[cat])
        cat = rng.choice(sorted(pool))
        return cat, rng.choice(pool[cat])


# (kind, label) -> builder(user_state) -> (label, update dict)
def light_step(i: int, st: dict, uf: UpdateFactory, cat: Catalog, rng: random.Random):
    uid = st["uid"]
    n = st["step"] % 7
    if n == 0:
        st["cat"] = rng.choice(cat.cats)
        return "start", uf.message(uid, "/start")
    if n == 1:
        return "cb_open_categories", uf.callback(uid, "open_categories")
    if n == 2:
        return "cb_category", uf.callback(uid, f"cat_{st['cat']}")
    if n == 3:
        return "cb_show_numbers", uf.callback(uid, f"show_nums_{st['cat']}")
    if n == 4:
        # ID из ЧУЖОЙ категории: проверка БД + ответ-ошибка, без генерации карты
        return "text_biz_id_wrong_cat", uf.message(uid, str(cat.foreign_id(st["cat"], rng)))
    if n == 5:
        return "cb_profile", uf.callback(uid, "open_profile")
    return "text_search_btn", uf.message(uid, "🔍 Начать поиск")


def heavy_step(i: int, st: dict, uf: UpdateFactory, cat: Catalog, rng: random.Random):
    uid = st["uid"]
    n = st["step"] % 6
    if n == 0:
        st["cat"], st["biz"] = cat.heavy_target(rng)
        return "start", uf.message(uid, "/start")
    if n == 1:
        return "cb_category", uf.callback(uid, f"cat_{st['cat']}")
    if n == 2:
        return "text_biz_id_map", uf.message(uid, str(st["biz"]))  # build_live_map_photo (to_thread)
    if n == 3:
        return "cb_show_map_back", uf.callback(uid, f"show_map_back_{st['biz']}")  # map again
    if n == 4:
        return "cb_fin", uf.callback(uid, f"fin_{st['biz']}")  # apply_watermark
    return "cb_calc_ocr", uf.callback(uid, f"calc_{st['biz']}")  # OCR + watermark


STEPS = {"light": light_step, "heavy": heavy_step}


# ============================================================
# Метрики
# ============================================================
def percentile(sorted_vals: list[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    k = (len(sorted_vals) - 1) * q
    f = int(k)
    c = min(f + 1, len(sorted_vals) - 1)
    return sorted_vals[f] + (sorted_vals[c] - sorted_vals[f]) * (k - f)


def lat_summary(vals: list[float]) -> dict:
    s = sorted(vals)
    return {
        "count": len(s),
        "p50_ms": round(percentile(s, 0.50), 2),
        "p95_ms": round(percentile(s, 0.95), 2),
        "p99_ms": round(percentile(s, 0.99), 2),
        "max_ms": round(s[-1], 2) if s else 0.0,
        "avg_ms": round(sum(s) / len(s), 2) if s else 0.0,
    }


class RssSampler:
    def __init__(self) -> None:
        try:
            import psutil
            self._proc = psutil.Process(os.getpid())
        except ImportError:
            self._proc = None
        self.peak_bytes = 0
        self._stop = False

    def sample(self) -> None:
        if self._proc is not None:
            try:
                self.peak_bytes = max(self.peak_bytes, self._proc.memory_info().rss)
            except Exception:
                pass

    async def run(self) -> None:
        while not self._stop:
            self.sample()
            await asyncio.sleep(0.2)

    def stop(self) -> None:
        self._stop = True
        self.sample()


# ============================================================
# Основной прогон
# ============================================================
async def run_load(args: argparse.Namespace, bot_module) -> dict:
    from aiogram.dispatcher.event.bases import UNHANDLED

    dp, bot = bot_module.dp, bot_module.bot
    MockSession = make_mock_session_class()
    session = MockSession()
    bot.session = session  # никаких реальных запросов в Telegram

    # --- патчи: подписка-гейт, сеть ---
    async def _gate_ok(user_id, notify_target=None, *a, **kw):
        return True

    async def _no_missing(user_id, *a, **kw):
        return []

    bot_module.ensure_user_subscribed = _gate_ok
    bot_module.sync_user_subscriptions = _no_missing
    bot_module.get_unsubscribed_sponsors = _no_missing

    import urllib.error
    import urllib.request

    def _no_network(*a, **kw):
        raise urllib.error.URLError("network disabled in load_test")

    urllib.request.urlopen = _no_network  # apply_watermark: fallback picsum.photos

    await bot_module.db_pool.start()

    rng = random.Random(args.seed)
    catalog = Catalog(bot_module)
    uf = UpdateFactory()
    step_fn = STEPS[args.scenario]

    users = [{"uid": USER_ID_BASE + i, "step": 0, "lock": asyncio.Lock()} for i in range(args.users)]

    throttled_uids: set[int] = set()
    bot_module.THROTTLE_HOOK = lambda uid, kind: throttled_uids.add(uid)

    latencies: list[float] = []
    by_label: dict[str, list[float]] = {}
    counters = Counter()
    error_samples: Counter = Counter()
    sched_lag_ms: list[float] = []

    sem = asyncio.Semaphore(args.concurrency)
    rss = RssSampler()
    rss_task = asyncio.create_task(rss.run())

    async def one_request(st: dict, scheduled_at: float) -> None:
        async with st["lock"]:  # у одного юзера — один апдейт за раз (как в Telegram)
            label, update = step_fn(0, st, uf, catalog, rng)
            st["step"] += 1
            uid = st["uid"]
            throttled_uids.discard(uid)
            t0 = time.perf_counter()
            try:
                res = await asyncio.wait_for(
                    dp.feed_raw_update(bot, update), timeout=args.request_timeout
                )
                dt = (time.perf_counter() - t0) * 1000
                if uid in throttled_uids:
                    counters["throttled"] += 1
                elif res is UNHANDLED:
                    counters["unhandled"] += 1
                    by_label.setdefault(label + "(unhandled)", []).append(dt)
                else:
                    counters["ok"] += 1
                    latencies.append(dt)
                    by_label.setdefault(label, []).append(dt)
            except asyncio.TimeoutError:
                counters["errors"] += 1
                error_samples["TimeoutError"] += 1
            except Exception as e:  # noqa: BLE001
                counters["errors"] += 1
                error_samples[f"{type(e).__name__}: {str(e)[:120]}"] += 1

    async def guarded(st: dict, scheduled_at: float) -> None:
        try:
            sched_lag_ms.append(max(0.0, (time.perf_counter() - scheduled_at) * 1000))
            await one_request(st, scheduled_at)
        finally:
            sem.release()

    interval = 60.0 / max(1, args.rpm)
    order: list[dict] = []
    tasks: list[asyncio.Task] = []
    start = time.perf_counter()
    end = start + args.duration
    sent = 0
    print(
        f"▶ scenario={args.scenario} users={args.users} rpm={args.rpm} "
        f"duration={args.duration}s concurrency={args.concurrency} "
        f"cpu_workers={bot_module.CPU_WORKERS} throttle={'on' if bot_module.THROTTLE_ENABLED else 'off'}"
    )
    while True:
        now = time.perf_counter()
        if now >= end:
            break
        due = int((now - start) / interval) + 1  # сколько апдейтов должно быть отправлено к этому моменту
        while sent < due and time.perf_counter() < end:
            if not order:
                order = users[:]
                rng.shuffle(order)
            st = order.pop()
            scheduled_at = start + sent * interval
            await sem.acquire()
            tasks.append(asyncio.create_task(guarded(st, scheduled_at)))
            sent += 1
        await asyncio.sleep(min(interval, 0.01))

    await asyncio.gather(*tasks, return_exceptions=True)
    elapsed = time.perf_counter() - start
    rss.stop()
    rss_task.cancel()
    try:
        await rss_task
    except (asyncio.CancelledError, Exception):
        pass

    completed = counters["ok"] + counters["throttled"] + counters["unhandled"]
    report = {
        "timestamp": datetime.now().isoformat(timespec="seconds"),
        "config": {
            "scenario": args.scenario,
            "users": args.users,
            "rpm": args.rpm,
            "duration_s": args.duration,
            "concurrency": args.concurrency,
            "cpu_workers": bot_module.CPU_WORKERS,
            "throttle_enabled": bot_module.THROTTLE_ENABLED,
            "db_pool_size": bot_module.db_pool.size,
            "python": sys.version.split()[0],
        },
        "totals": {
            "sent": sent,
            "ok": counters["ok"],
            "throttled": counters["throttled"],
            "unhandled": counters["unhandled"],
            "errors": counters["errors"],
            "elapsed_s": round(elapsed, 2),
        },
        "rps": {
            "target": round(args.rpm / 60.0, 2),
            "achieved_completed": round(completed / elapsed, 2) if elapsed else 0.0,
            "achieved_ok": round(counters["ok"] / elapsed, 2) if elapsed else 0.0,
        },
        "latency_ms": lat_summary(latencies),
        "latency_by_step_ms": {k: lat_summary(v) for k, v in sorted(by_label.items())},
        "scheduler_lag_ms": lat_summary(sched_lag_ms),
        "peak_rss_mb": round(rss.peak_bytes / 1024 / 1024, 1) if rss.peak_bytes else None,
        "mock_api_calls": dict(session.calls),
        "error_samples": dict(error_samples.most_common(10)),
    }
    return report


def print_report(r: dict) -> None:
    t, l, rps = r["totals"], r["latency_ms"], r["rps"]
    print("\n" + "=" * 62)
    print(f" LOAD TEST: {r['config']['scenario']}  ({t['elapsed_s']}s)")
    print("=" * 62)
    print(f" sent={t['sent']} ok={t['ok']} throttled={t['throttled']} "
          f"unhandled={t['unhandled']} errors={t['errors']}")
    print(f" RPS: target={rps['target']}  achieved(completed)={rps['achieved_completed']}  ok={rps['achieved_ok']}")
    print(f" latency ms (ok only): p50={l['p50_ms']} p95={l['p95_ms']} p99={l['p99_ms']} "
          f"max={l['max_ms']} avg={l['avg_ms']}")
    print(f" scheduler lag ms: p95={r['scheduler_lag_ms']['p95_ms']} max={r['scheduler_lag_ms']['max_ms']}")
    print(f" peak RSS: {r['peak_rss_mb']} MB" + ("" if r["peak_rss_mb"] else " (psutil не установлен)"))
    print(" per step:")
    for k, v in r["latency_by_step_ms"].items():
        print(f"   {k:<28} n={v['count']:<5} p50={v['p50_ms']:<8} p95={v['p95_ms']:<8} p99={v['p99_ms']}")
    print(f" mock Bot API calls: {r['mock_api_calls']}")
    if r["error_samples"]:
        print(" errors:")
        for k, v in r["error_samples"].items():
            print(f"   {v}x {k}")
    print("=" * 62)


async def amain(args: argparse.Namespace, bot_module) -> dict:
    try:
        return await run_load(args, bot_module)
    finally:
        try:
            await bot_module.db_pool.close()
        except Exception:
            pass


def main(argv=None) -> int:
    args = parse_args(argv)
    tmp_dir = prepare_env(args)
    try:
        sys.path.insert(0, BASE_DIR)
        import bot as bot_module  # noqa: E402  (после prepare_env!)

        logging.getLogger().setLevel(getattr(logging, args.log_level.upper(), logging.ERROR))
        report = asyncio.run(amain(args, bot_module))
        print_report(report)
        with open(args.report, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
        print(f" report -> {args.report}")
        return 0 if report["totals"]["errors"] == 0 else 1
    finally:
        if args.keep_db:
            print(f" temp DB kept: {tmp_dir}")
        else:
            shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
