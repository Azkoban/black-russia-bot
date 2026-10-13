"""
Асинхронный слой доступа к БД (aiosqlite + WAL + пул соединений).

Использование:
    from db import db_pool
    async with db_pool.acquire() as conn:
        cur = await conn.execute("SELECT ...", (...,))
        rows = await cur.fetchall()

Тонкие обёртки (ensure_user / get_biz / coords / категории / профиль) — это единственная
"поверхность", которую использует bot.py. Схема SQLite не меняется.

Замена на PostgreSQL (asyncpg) позже: достаточно реализовать тот же интерфейс
(`acquire()` как async context manager + функции-обёртки ниже) в другом модуле
и подменить импорт в bot.py. SQL внутри обёрток намеренно простой (без SQLite-специфики,
кроме плейсхолдеров `?`).

Синхронный путь `get_db_connection()` в bot.py остаётся для оффлайн-скриптов.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from contextlib import asynccontextmanager
from datetime import datetime

import aiosqlite
from dotenv import load_dotenv

logger = logging.getLogger(__name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, ".env"))
DB_PATH = os.environ.get("DB_PATH") or os.path.join(BASE_DIR, "database.db")

DB_POOL_SIZE = max(1, int(os.environ.get("DB_POOL_SIZE", "8")))
DB_BUSY_TIMEOUT_MS = int(os.environ.get("DB_BUSY_TIMEOUT_MS", "10000"))
# Не писать last_activity чаще, чем раз в N секунд на пользователя (снижает write-contention)
ENSURE_USER_TTL_S = float(os.environ.get("DB_ENSURE_USER_TTL_S", "20"))


class DBPool:
    """Пул из N aiosqlite-соединений: asyncio.Queue + Semaphore."""

    def __init__(
        self,
        path: str = DB_PATH,
        size: int = DB_POOL_SIZE,
        busy_timeout_ms: int = DB_BUSY_TIMEOUT_MS,
    ) -> None:
        self.path = path
        self.size = size
        self.busy_timeout_ms = busy_timeout_ms
        self._queue: asyncio.Queue[aiosqlite.Connection] = asyncio.Queue()
        self._sem = asyncio.Semaphore(size)
        self._start_lock = asyncio.Lock()
        self._started = False

    async def _open_connection(self) -> aiosqlite.Connection:
        conn = await aiosqlite.connect(self.path, timeout=self.busy_timeout_ms / 1000)
        await conn.execute("PRAGMA journal_mode=WAL")
        await conn.execute("PRAGMA synchronous=NORMAL")
        await conn.execute(f"PRAGMA busy_timeout={int(self.busy_timeout_ms)}")
        await conn.commit()
        return conn

    async def start(self) -> None:
        async with self._start_lock:
            if self._started:
                return
            for _ in range(self.size):
                self._queue.put_nowait(await self._open_connection())
            self._started = True
            logger.info("DB pool started: path=%s size=%s (WAL)", self.path, self.size)

    async def close(self) -> None:
        async with self._start_lock:
            if not self._started:
                return
            while not self._queue.empty():
                conn = self._queue.get_nowait()
                try:
                    await conn.close()
                except Exception:
                    pass
            self._started = False

    @asynccontextmanager
    async def acquire(self):
        """`async with db_pool.acquire() as conn:` — соединение вернётся в пул при выходе."""
        if not self._started:
            await self.start()
        await self._sem.acquire()
        conn = await self._queue.get()
        try:
            yield conn
        except BaseException:
            # не оставляем висящую транзакцию в соединении, возвращаемое в пул
            try:
                await conn.rollback()
            except Exception:
                pass
            raise
        finally:
            self._queue.put_nowait(conn)
            self._sem.release()


db_pool = DBPool()


# ============================================================
# ТОНКИЕ ОБЁРТКИ
# ============================================================

_ensure_user_cache: dict[int, tuple[float, str | None]] = {}


async def ensure_user(user_id: int, username: str | None = None) -> None:
    """Регистрирует пользователя при первом старте и обновляет last_activity."""
    uid = int(user_id)
    uname = (username or "").lstrip("@") or None
    now = time.monotonic()
    cached = _ensure_user_cache.get(uid)
    if cached and now - cached[0] < ENSURE_USER_TTL_S and cached[1] == uname:
        return
    today = datetime.now().strftime("%Y-%m-%d")
    now_ts = int(time.time())
    async with db_pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO users (user_id, username, registration_date, last_activity)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username=COALESCE(excluded.username, users.username),
                registration_date=COALESCE(NULLIF(users.registration_date, ''), excluded.registration_date),
                last_activity=excluded.last_activity
            """,
            (uid, uname, today, now_ts),
        )
        await conn.commit()
    if len(_ensure_user_cache) > 200_000:
        _ensure_user_cache.clear()
    _ensure_user_cache[uid] = (now, uname)


async def get_biz(biz_id: int) -> tuple | None:
    """(sub_type, location, category, base_income) или None."""
    async with db_pool.acquire() as conn:
        cur = await conn.execute(
            "SELECT sub_type, location, category, base_income FROM businesses WHERE id=?",
            (int(biz_id),),
        )
        row = await cur.fetchone()
        await cur.close()
    return tuple(row) if row else None


async def get_biz_coords(biz_id: int) -> tuple[int, int] | None:
    """(pos_x, pos_y) или None, если ещё не размечено."""
    async with db_pool.acquire() as conn:
        cur = await conn.execute(
            "SELECT pos_x, pos_y FROM businesses WHERE id=?", (int(biz_id),)
        )
        row = await cur.fetchone()
        await cur.close()
    if not row or row[0] is None or row[1] is None:
        return None
    return int(row[0]), int(row[1])


async def set_biz_coords(biz_id: int, pos_x: int, pos_y: int) -> None:
    async with db_pool.acquire() as conn:
        await conn.execute(
            "UPDATE businesses SET pos_x=?, pos_y=? WHERE id=?",
            (int(pos_x), int(pos_y), int(biz_id)),
        )
        await conn.commit()


async def count_by_category(category: str) -> int:
    async with db_pool.acquire() as conn:
        cur = await conn.execute(
            "SELECT COUNT(*) FROM businesses WHERE category=?", (category,)
        )
        row = await cur.fetchone()
        await cur.close()
    return int(row[0]) if row else 0


async def list_ids_by_category(category: str) -> list[int]:
    async with db_pool.acquire() as conn:
        cur = await conn.execute(
            "SELECT id FROM businesses WHERE category=? ORDER BY id ASC", (category,)
        )
        rows = await cur.fetchall()
        await cur.close()
    return [int(r[0]) for r in rows]


async def get_user_tracked_business(user_id: int) -> tuple | None:
    """Последний трекер Anti-Slet: (biz_id, paid_days, added_timestamp) или None."""
    async with db_pool.acquire() as conn:
        cur = await conn.execute(
            """
            SELECT biz_id, paid_days, added_timestamp
            FROM user_businesses
            WHERE user_id=?
            ORDER BY id DESC
            LIMIT 1
            """,
            (int(user_id),),
        )
        row = await cur.fetchone()
        await cur.close()
    return tuple(row) if row else None
