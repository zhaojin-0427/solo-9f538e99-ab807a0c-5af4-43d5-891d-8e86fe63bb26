"""SQLite 数据访问层。

表结构
------
- ``sessions``      听证会场次，绑定会前给定的姓名表
- ``names``         某场次需要遮盖的姓名
- ``turns``         一轮发言（同一发言人连续若干条字幕）
- ``entries``       速记员录入的原始字幕（保留原稿与改稿历史）
- ``chunks``        已发布给观众的字幕块（全库按场次独立连续编号）
- ``edit_attempts`` 改稿尝试审计（成功/退回均留痕，退回时保留原稿）

原稿与已发布字幕全部落盘 SQLite（WAL 模式），进程重启不丢数据。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import aiosqlite

from .config import settings

SCHEMA = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS names (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL REFERENCES sessions(id),
    name TEXT NOT NULL,
    position INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS turns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL REFERENCES sessions(id),
    turn_no INTEGER NOT NULL,
    speaker TEXT,
    status TEXT NOT NULL DEFAULT 'open',          -- open / closed
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    closed_at TEXT
);

CREATE TABLE IF NOT EXISTS entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    turn_id INTEGER NOT NULL REFERENCES turns(id),
    session_id INTEGER NOT NULL REFERENCES sessions(id),
    entry_no INTEGER NOT NULL,
    text TEXT NOT NULL,                            -- 当前原稿（改稿后更新）
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(turn_id, entry_no)
);

CREATE TABLE IF NOT EXISTS chunks (
    seq INTEGER NOT NULL,
    session_id INTEGER NOT NULL REFERENCES sessions(id),
    turn_id INTEGER NOT NULL REFERENCES turns(id),
    text TEXT NOT NULL,                            -- 发布文本（已遮盖）
    covered_pos INTEGER NOT NULL,                  -- 发布后整轮已覆盖到的原稿位置
    final INTEGER NOT NULL DEFAULT 0,              -- 该轮最后一块
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (session_id, seq)
);

CREATE TABLE IF NOT EXISTS edit_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_id INTEGER NOT NULL REFERENCES entries(id),
    old_text TEXT NOT NULL,                        -- 原稿（退回时据此保留）
    proposed_text TEXT NOT NULL,
    accepted INTEGER NOT NULL,
    reason TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
"""


async def open_db(db_path: str | None = None) -> aiosqlite.Connection:
    path = db_path or settings.db_path
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = await aiosqlite.connect(path)
    conn.row_factory = aiosqlite.Row
    await conn.executescript(SCHEMA)
    await conn.commit()
    return conn


async def fetch_one(
    conn: aiosqlite.Connection, sql: str, params: tuple[Any, ...] = ()
) -> aiosqlite.Row | None:
    async with conn.execute(sql, params) as cur:
        return await cur.fetchone()


async def fetch_all(
    conn: aiosqlite.Connection, sql: str, params: tuple[Any, ...] = ()
) -> list[aiosqlite.Row]:
    async with conn.execute(sql, params) as cur:
        return list(await cur.fetchall())
