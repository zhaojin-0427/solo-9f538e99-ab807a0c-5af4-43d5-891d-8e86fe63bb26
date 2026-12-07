"""SQLite 数据访问层。

表结构
------
- ``sessions``      听证会场次，绑定会前给定的姓名表
- ``names``         某场次需要遮盖的姓名
- ``turns``         一轮发言（同一发言人连续若干条字幕）
- ``entries``       速记员录入的原始字幕（保留原稿与改稿历史）
- ``chunks``        已发布给观众的字幕块（全库按场次独立连续编号）
- ``edit_attempts`` 改稿尝试审计（成功/退回均留痕，退回时保留原稿）

并发与事务模型
==============
进程内不再共享单个连接，而是**每次操作开一个独立连接**：

- 写操作走 :func:`write_tx`：进入即取 SQLite 写锁（``BEGIN IMMEDIATE``），
  同一事务里的全部语句一起提交、一起回滚。一个场次的末块写入与该轮置为
  closed 在同一事务内原子入账；其他场次的提交只会提交它自己事务里的内容，
  不可能把本场未结束事务里的末块提前带出。
- 读操作走 :func:`read_tx`：WAL 模式下读连接不阻塞写连接，且一个读事务内
  多次查询取自同一份快照（例如场次响应里的轮次状态与最新序号必然一致）。
- 同一场次的写操作另外由服务层 ``session_lock`` 串行化，跨场次的写竞争由
  SQLite 的 ``busy_timeout`` 自动等待重试。

原稿与已发布字幕全部落盘 SQLite（WAL 模式），进程重启不丢数据。
"""

from __future__ import annotations

from contextlib import asynccontextmanager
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

# 写竞争（跨场次同时提交）时，SQLite 自动等待并重试的最长时间。
BUSY_TIMEOUT_MS = 5_000

# 测试钩子：在写事务真正 COMMIT 前调用，可抛异常模拟"入账前进程中断"。
# 生产环境始终为 None。
commit_failure_hook = None


async def connect(db_path: str | None = None) -> aiosqlite.Connection:
    """打开一个独立连接：自动提交关闭，事务边界由本模块显式管理。"""
    path = db_path or settings.db_path
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = await aiosqlite.connect(path, isolation_level=None)
    conn.row_factory = aiosqlite.Row
    await conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    await conn.execute("PRAGMA foreign_keys = ON")
    return conn


async def init_db(db_path: str | None = None) -> None:
    """建表并启用 WAL。进程启动时调用一次即可，重复执行幂等。

    独立连接完成建表后显式 ``COMMIT`` 并做一次 ``wal_checkpoint``，确保
    schema 与 WAL 模式在开始接受请求前就已落盘，后续任何连接都能立刻看到表。
    """
    conn = await connect(db_path)
    try:
        await conn.executescript(SCHEMA)
        await conn.commit()
        await conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        await conn.close()


@asynccontextmanager
async def write_tx(db_path: str | None = None):
    """写事务上下文：``BEGIN IMMEDIATE`` 立即取写锁，正常退出统一提交。

    事务内任何异常（含测试钩子模拟的入账前中断）都会回滚，保证末块与轮次
    状态要么一起入账、要么都不入账，绝不会出现半套状态。
    """
    conn = await connect(db_path)
    try:
        await conn.execute("BEGIN IMMEDIATE")
        yield conn
        if commit_failure_hook is not None:
            commit_failure_hook()
        await conn.execute("COMMIT")
    except BaseException:
        await conn.execute("ROLLBACK")
        raise
    finally:
        await conn.close()


@asynccontextmanager
async def read_tx(db_path: str | None = None):
    """读事务上下文：事务内多次查询共享同一份 WAL 快照。

    观众只在这里读到已经 COMMIT 的数据；入账前的末块在其他连接上不可见。
    """
    conn = await connect(db_path)
    try:
        await conn.execute("BEGIN")
        yield conn
    finally:
        try:
            await conn.execute("ROLLBACK")
        except Exception:
            pass
        await conn.close()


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
