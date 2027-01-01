"""SQLite dedupe store. Ganti seen_links.txt: 5-detik polling = ribuan
baris/jam, file txt loaded ke memory tiap run adalah bottleneck."""
from __future__ import annotations

import sqlite3
import time
from pathlib import Path

DB_PATH = Path(__file__).resolve().parent / "data" / "seen.db"
DB_PATH.parent.mkdir(parents=True, exist_ok=True)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS seen(
    code      TEXT PRIMARY KEY,
    url       TEXT NOT NULL,
    source    TEXT,
    first_seen REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
"""


class Store:
    def __init__(self, path: Path = DB_PATH):
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.executescript(_SCHEMA)
        self.conn.commit()

    def claim(self, code: str, url: str, source: str) -> bool:
        """True kalau kode ini BARU. False kalau sudah ada (race-safe)."""
        try:
            self.conn.execute(
                "INSERT INTO seen(code, url, source, first_seen) VALUES(?,?,?,?)",
                (code, url, source, time.time()),
            )
            self.conn.commit()
            return True
        except sqlite3.IntegrityError:
            return False

    def mark(self, code: str, url: str, source: str) -> None:
        """Catat tanpa peduli baru/lama (dipakai untuk link mati)."""
        try:
            self.conn.execute(
                "INSERT INTO seen(code, url, source, first_seen) VALUES(?,?,?,?)",
                (code, url, source, time.time()),
            )
            self.conn.commit()
        except sqlite3.IntegrityError:
            pass

    def count(self) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM seen").fetchone()[0]

    def get_meta(self, k: str) -> str | None:
        row = self.conn.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
        return row[0] if row else None

    def set_meta(self, k: str, v: str) -> None:
        self.conn.execute(
            "INSERT INTO meta(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
            (k, v),
        )
        self.conn.commit()
