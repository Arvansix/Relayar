"""SQLite diganti async Postgres (Neon). Interface sama: claim/mark/count.

Kenapa Postgres: Railway tanpa volume menghapus data tiap redeploy.
Neon free tier persistent, dan tidak butuh volume sama sekali.
"""
from __future__ import annotations

import os
import time

import asyncpg

DATABASE_URL = os.getenv("DATABASE_URL", "").strip()

_SCHEMA = """
CREATE TABLE IF NOT EXISTS seen(
    code       TEXT PRIMARY KEY,
    url        TEXT NOT NULL,
    source     TEXT,
    first_seen DOUBLE PRECISION NOT NULL
);
"""


class Store:
    def __init__(self):
        self.pool: asyncpg.Pool | None = None

    async def connect(self) -> None:
        if not DATABASE_URL:
            raise RuntimeError("DATABASE_URL tidak diset")
        self.pool = await asyncpg.create_pool(
            DATABASE_URL,
            min_size=1,
            max_size=4,
            command_timeout=10,
            ssl="require",
        )
        async with self.pool.acquire() as conn:
            await conn.execute(_SCHEMA)

    async def close(self) -> None:
        if self.pool:
            await self.pool.close()

    async def claim(self, code: str, url: str, source: str) -> bool:
        """True kalau kode BARU. False kalau sudah ada (race-safe)."""
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            try:
                row = await conn.fetchval(
                    "INSERT INTO seen(code, url, source, first_seen) "
                    "VALUES($1,$2,$3,$4) ON CONFLICT (code) DO NOTHING "
                    "RETURNING 1",
                    code, url, source, time.time(),
                )
                return row == 1
            except Exception:
                return False

    async def mark(self, code: str, url: str, source: str) -> None:
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO seen(code, url, source, first_seen) "
                "VALUES($1,$2,$3,$4) ON CONFLICT (code) DO NOTHING",
                code, url, source, time.time(),
            )

    async def count(self) -> int:
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            n = await conn.fetchval("SELECT COUNT(*) FROM seen")
            return int(n or 0)
