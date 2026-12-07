"""业务服务层：录入、改稿、遮盖发布、轮次管理、观众续取。

并发模型
========
每个公共操作通过 :mod:`app.db` 的 ``write_tx`` / ``read_tx`` 打开**独立连接
与显式事务**，配合每场一把 ``asyncio.Lock``：

- 同一场次的录入/改稿/结束等写操作由 ``session_lock`` 串行化；
- 不同场次的写操作互不阻塞，SQLite 层用 ``busy_timeout`` 处理写锁竞争，
  且各自的事务独立提交，A 场未提交的末块绝不会被 B 场的提交带出；
- 读操作（场次状态、观众续取）走只读快照事务，只看已入账的数据，
  同一份响应里的轮次状态与最新序号取自同一个快照。

原子入账规则
============
``end_turn`` 把"末块写入（含序号分配、final 标记）"与"轮次置 closed"
放在同一个写事务里：

- 事务提交成功 → 末块与其序号一起入账，观众按序号续取即可拿到；
- 入账前中断 → 整个事务回滚，轮次仍是 open、原稿仍在候播，序号未被占用，
  重启后重试 end_turn 会重新分配同一个序号发出末块，已记下该序号的观众
  不会跳过它。

位置模型
========
一轮内所有 entry 的 ``text`` 按录入顺序拼成整轮原文 ``full``：

    entry_k -> full[entry.start_pos : entry.start_pos + len(entry.text)]

已发布部分覆盖 ``full[:covered_pos]``；候播区为 ``full[covered_pos:]``。
遮盖字符 ``█`` 与原文字符等长，发布块拼回来与 ``full`` 位置严格对应，
因此可以直接做"已发文字是否被改动"的逐字核对。
"""

from __future__ import annotations

import asyncio
from typing import Any, Optional

import aiosqlite

from . import anonymizer, db
from .db import fetch_all, fetch_one

_session_locks: dict[int, asyncio.Lock] = {}
_locks_guard = asyncio.Lock()


async def session_lock(session_id: int) -> asyncio.Lock:
    async with _locks_guard:
        lock = _session_locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            _session_locks[session_id] = lock
        return lock


class ServiceError(Exception):
    """业务错误，由路由层翻译成 HTTP 状态码。"""

    def __init__(self, status_code: int, detail: str):
        self.status_code = status_code
        self.detail = detail
        super().__init__(detail)


# ---------------- 场次 / 姓名表 ----------------


async def create_session(
    title: str, raw_names: list[str]
) -> dict[str, Any]:
    names = anonymizer.normalize_names(raw_names)
    if not names:
        raise ServiceError(422, "姓名表至少要有一个非空姓名")
    async with db.write_tx() as conn:
        cur = await conn.execute("INSERT INTO sessions(title) VALUES (?)", (title,))
        session_id = cur.lastrowid
        await conn.executemany(
            "INSERT INTO names(session_id, name, position) VALUES (?, ?, ?)",
            [(session_id, name, i) for i, name in enumerate(names)],
        )
        return await get_session(conn, session_id)  # type: ignore[return-value]


async def get_session(
    conn: aiosqlite.Connection, session_id: int
) -> Optional[dict[str, Any]]:
    row = await fetch_one(conn, "SELECT * FROM sessions WHERE id = ?", (session_id,))
    if row is None:
        return None
    names = [
        r["name"]
        for r in await fetch_all(
            conn,
            "SELECT name FROM names WHERE session_id = ? ORDER BY position",
            (session_id,),
        )
    ]
    return {"id": row["id"], "title": row["title"], "names": names,
            "created_at": row["created_at"]}


async def get_names(conn: aiosqlite.Connection, session_id: int) -> list[str]:
    rows = await fetch_all(
        conn,
        "SELECT name FROM names WHERE session_id = ? ORDER BY position",
        (session_id,),
    )
    return [r["name"] for r in rows]


# ---------------- 轮次 ----------------


async def _get_open_turn(
    conn: aiosqlite.Connection, session_id: int
) -> Optional[aiosqlite.Row]:
    return await fetch_one(
        conn,
        "SELECT * FROM turns WHERE session_id = ? AND status = 'open' "
        "ORDER BY turn_no DESC LIMIT 1",
        (session_id,),
    )


async def _get_turn(
    conn: aiosqlite.Connection, turn_id: int
) -> Optional[aiosqlite.Row]:
    return await fetch_one(conn, "SELECT * FROM turns WHERE id = ?", (turn_id,))


async def get_turn(turn_id: int) -> Optional[dict[str, Any]]:
    """路由层取轮次用：独立只读连接，返回含 ``session_id`` 的完整字段。"""
    async with db.read_tx() as conn:
        row = await _get_turn(conn, turn_id)
        if row is None:
            return None
        return {
            "id": row["id"],
            "turn_no": row["turn_no"],
            "speaker": row["speaker"],
            "status": row["status"],
            "session_id": row["session_id"],
        }


async def create_turn(
    session_id: int, speaker: Optional[str]
) -> dict[str, Any]:
    async with db.write_tx() as conn:
        if await get_session(conn, session_id) is None:
            raise ServiceError(404, "场次不存在")
        if await _get_open_turn(conn, session_id) is not None:
            raise ServiceError(
                409, "当前轮次尚未结束，请先结束本轮再开新轮（换人后重新匹配）"
            )
        row = await fetch_one(
            conn,
            "SELECT COALESCE(MAX(turn_no), 0) AS m FROM turns WHERE session_id = ?",
            (session_id,),
        )
        turn_no = (row["m"] if row else 0) + 1
        cur = await conn.execute(
            "INSERT INTO turns(session_id, turn_no, speaker) VALUES (?, ?, ?)",
            (session_id, turn_no, speaker),
        )
        turn = await _get_turn(conn, cur.lastrowid)
        return _turn_dict(turn)  # type: ignore[arg-type]


def _turn_dict(row: aiosqlite.Row) -> dict[str, Any]:
    return {"id": row["id"], "turn_no": row["turn_no"], "speaker": row["speaker"],
            "status": row["status"]}


async def _ensure_open_turn(
    conn: aiosqlite.Connection, session_id: int
) -> aiosqlite.Row:
    """录入时若没有开放轮次，自动开一轮，省去额外调用。

    仅在已持有写事务时调用，不自行提交。
    """
    turn = await _get_open_turn(conn, session_id)
    if turn is not None:
        return turn
    row = await fetch_one(
        conn,
        "SELECT COALESCE(MAX(turn_no), 0) AS m FROM turns WHERE session_id = ?",
        (session_id,),
    )
    turn_no = (row["m"] if row else 0) + 1
    cur = await conn.execute(
        "INSERT INTO turns(session_id, turn_no, speaker) VALUES (?, ?, NULL)",
        (session_id, turn_no),
    )
    return await _get_turn(conn, cur.lastrowid)  # type: ignore[return-value]


# ---------------- 轮内状态拼装 ----------------


async def _entries_of_turn(
    conn: aiosqlite.Connection, turn_id: int
) -> list[aiosqlite.Row]:
    return await fetch_all(
        conn,
        "SELECT * FROM entries WHERE turn_id = ? ORDER BY entry_no",
        (turn_id,),
    )


async def _covered_pos(conn: aiosqlite.Connection, turn_id: int) -> int:
    row = await fetch_one(
        conn,
        "SELECT COALESCE(MAX(covered_pos), 0) AS p FROM chunks WHERE turn_id = ?",
        (turn_id,),
    )
    return row["p"] if row else 0


async def _last_seq(conn: aiosqlite.Connection, session_id: int) -> int:
    row = await fetch_one(
        conn,
        "SELECT COALESCE(MAX(seq), 0) AS s FROM chunks WHERE session_id = ?",
        (session_id,),
    )
    return row["s"] if row else 0


async def _entry_dicts(
    conn: aiosqlite.Connection, turn_id: int
) -> tuple[list[dict[str, Any]], str, int, bool]:
    rows = await _entries_of_turn(conn, turn_id)
    covered = await _covered_pos(conn, turn_id)
    turn = await _get_turn(conn, turn_id)
    closed = turn["status"] == "closed"  # type: ignore[index]
    full = "".join(r["text"] for r in rows)
    out: list[dict[str, Any]] = []
    cursor = 0
    for r in rows:
        state = "final" if closed else (
            "released" if cursor + len(r["text"]) <= covered
            else "partial" if cursor < covered
            else "draft"
        )
        out.append({
            "id": r["id"], "turn_id": r["turn_id"], "entry_no": r["entry_no"],
            "text": r["text"], "state": state, "updated_at": r["updated_at"],
            "_start_pos": cursor,
        })
        cursor += len(r["text"])
    return out, full, covered, closed


# ---------------- 发布 ----------------


async def _chunks_since(
    conn: aiosqlite.Connection, turn_id: int, after_covered: int
) -> list[dict[str, Any]]:
    rows = await fetch_all(
        conn,
        "SELECT * FROM chunks WHERE turn_id = ? AND covered_pos > ? ORDER BY seq",
        (turn_id, after_covered),
    )
    return [_chunk_dict(r) for r in rows]


def _chunk_dict(row: aiosqlite.Row) -> dict[str, Any]:
    return {"seq": row["seq"], "turn_id": row["turn_id"], "text": row["text"],
            "final": bool(row["final"]), "created_at": row["created_at"]}


async def _publish_up_to(
    conn: aiosqlite.Connection,
    session_id: int,
    turn_id: int,
    full: str,
    names: list[str],
    target_pos: int,
    final: bool = False,
) -> list[dict[str, Any]]:
    """把整轮原文 ``full`` 中 ``(已覆盖, target_pos]`` 段发布为新字幕块。

    序号在当前写事务内分配：只有事务提交后该序号才对外可见；事务回滚则
    序号一并作废，重试时仍取同一个下一个序号，不会产生空洞或复用错配。
    """
    covered = await _covered_pos(conn, turn_id)
    if target_pos <= covered:
        return []
    segment = anonymizer.render_segment(full, covered, target_pos, names)
    if segment == "":
        # 纯位置推进（理论上不会发生，防御性处理）
        return []
    next_seq = await _last_seq(conn, session_id) + 1
    await conn.execute(
        "INSERT INTO chunks(seq, session_id, turn_id, text, covered_pos, final) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (next_seq, session_id, turn_id, segment, target_pos, 1 if final else 0),
    )
    return await _chunks_since(conn, turn_id, covered)


async def _flush_decidable(
    conn: aiosqlite.Connection,
    session_id: int,
    turn_id: int,
    full: str,
    names: list[str],
) -> list[dict[str, Any]]:
    """录入/改稿后：把当前能判定的字发出去，末尾姓名前缀继续扣留。"""
    covered = await _covered_pos(conn, turn_id)
    safe_pos, _tent = anonymizer.compute_safe_boundary(full, names)
    if safe_pos > covered:
        return await _publish_up_to(conn, session_id, turn_id, full, names, safe_pos)
    return []


async def _summary(
    conn: aiosqlite.Connection,
    turn_id: int,
    full: str,
    covered: int,
    new_chunks: list[dict[str, Any]],
) -> dict[str, Any]:
    rows = await fetch_all(
        conn,
        "SELECT text FROM chunks WHERE turn_id = ? ORDER BY seq",
        (turn_id,),
    )
    released_text = "".join(r["text"] for r in rows)
    return {
        "released_text": released_text,
        "covered_pos": covered,
        "pending_text": full[covered:],
        "new_chunks": new_chunks,
    }


# ---------------- 录入 ----------------


async def add_entry(session_id: int, text: str, hold: bool) -> dict[str, Any]:
    # 整次录入（entry 落库 + 可判定文字发布）在同一个写事务里提交，
    # 不会出现"条目已落库但发布块被别的连接提前带出"之类的中间态。
    async with db.write_tx() as conn:
        if await get_session(conn, session_id) is None:
            raise ServiceError(404, "场次不存在")
        names = await get_names(conn, session_id)
        turn = await _ensure_open_turn(conn, session_id)
        turn_id = turn["id"]

        row = await fetch_one(
            conn,
            "SELECT COALESCE(MAX(entry_no), 0) AS m FROM entries WHERE turn_id = ?",
            (turn_id,),
        )
        entry_no = (row["m"] if row else 0) + 1
        cur = await conn.execute(
            "INSERT INTO entries(turn_id, session_id, entry_no, text) "
            "VALUES (?, ?, ?, ?)",
            (turn_id, session_id, entry_no, text),
        )
        entry_id = cur.lastrowid

        entries, full, covered, _closed = await _entry_dicts(conn, turn_id)
        new_chunks: list[dict[str, Any]] = []
        if not hold:
            new_chunks = await _flush_decidable(
                conn, session_id, turn_id, full, names
            )
        entries, full, covered, _closed = await _entry_dicts(conn, turn_id)
        entry = next(e for e in entries if e["id"] == entry_id)
        turn_row = await _get_turn(conn, turn_id)
        return {
            "entry": {k: v for k, v in entry.items() if not k.startswith("_")},
            "turn": _turn_dict(turn_row),  # type: ignore[arg-type]
            "published": await _summary(conn, turn_id, full, covered, new_chunks),
        }


# ---------------- 改稿 ----------------


async def edit_entry(
    entry_id: int, new_text: str, hold: bool
) -> dict[str, Any]:
    # 接受/退回的审计记录与（接受时的）改稿、补发在同一事务内入账。
    async with db.write_tx() as conn:
        entry = await fetch_one(
            conn, "SELECT * FROM entries WHERE id = ?", (entry_id,)
        )
        if entry is None:
            raise ServiceError(404, "字幕条目不存在")
        turn_id = entry["turn_id"]
        session_id = entry["session_id"]
        turn = await _get_turn(conn, turn_id)
        if turn is None:  # pragma: no cover - 外键保证
            raise ServiceError(404, "轮次不存在")
        if turn["status"] == "closed":
            return await _reject(
                conn, entry_id, entry["text"], new_text,
                "本轮发言已结束，字幕已全部发布，不能再改稿",
            )

        names = await get_names(conn, session_id)
        entries, full, covered, _closed = await _entry_dicts(conn, turn_id)
        target = next((e for e in entries if e["id"] == entry_id), None)
        if target is None:  # pragma: no cover
            raise ServiceError(404, "字幕条目不存在")

        # 规则一：已有部分发布的条目不能改（改动必然触及已发文字）。
        if target["_start_pos"] < covered:
            return await _reject(
                conn, entry_id, entry["text"], new_text,
                "该条目已有文字发布给观众，改稿会改变已发部分，已退回并保留原稿",
            )

        # 用候播稿替换该条目，重建整轮原文（已发布前缀位置不变）。
        rebuilt = (
            full[: target["_start_pos"]]
            + new_text
            + full[target["_start_pos"] + len(target["text"]):]
        )

        # 规则二核对：已发前缀（full[:covered]）的遮盖结果必须逐字不变。
        # 能走到这里的条目起点 >= covered，所以原文前缀未动；本核对作为
        # 安全网，保证任何情况下观众已经看到的文字都不会被改稿改变。
        old_published_masked = anonymizer.render_segment(full, 0, covered, names)
        new_published_masked = anonymizer.render_segment(
            rebuilt, 0, covered, names
        )
        if old_published_masked != new_published_masked:
            return await _reject(
                conn, entry_id, entry["text"], new_text,
                "改稿会改变已发部分的文字或遮盖结果，已退回并保留原稿",
            )

        # 规则三核对：尚待确认的姓名开头不能反向吞进已发文字。
        _safe, tent_start = anonymizer.compute_safe_boundary(rebuilt, names)
        if tent_start < covered:
            return await _reject(
                conn, entry_id, entry["text"], new_text,
                "改稿会让已发文字落入尚待确认的姓名开头，已退回并保留原稿",
            )

        # 接受改稿。
        await conn.execute(
            "UPDATE entries SET text = ?, updated_at = datetime('now') WHERE id = ?",
            (new_text, entry_id),
        )
        audit_cur = await conn.execute(
            "INSERT INTO edit_attempts(entry_id, old_text, proposed_text, "
            "accepted, reason) VALUES (?, ?, ?, 1, NULL)",
            (entry_id, entry["text"], new_text),
        )
        audit_id = audit_cur.lastrowid

        entries, full, covered, _closed = await _entry_dicts(conn, turn_id)
        new_chunks: list[dict[str, Any]] = []
        if not hold:
            new_chunks = await _flush_decidable(
                conn, session_id, turn_id, full, names
            )
        entries, full, covered, _closed = await _entry_dicts(conn, turn_id)
        updated = next(e for e in entries if e["id"] == entry_id)
        turn_row = await _get_turn(conn, turn_id)
        return {
            "accepted": True,
            "reason": None,
            "original_text": entry["text"],
            "entry": {k: v for k, v in updated.items() if not k.startswith("_")},
            "turn": _turn_dict(turn_row),  # type: ignore[arg-type]
            "published": await _summary(conn, turn_id, full, covered, new_chunks),
            "audit_id": audit_id,
        }


async def _reject(
    conn: aiosqlite.Connection,
    entry_id: int,
    old_text: str,
    proposed_text: str,
    reason: str,
) -> dict[str, Any]:
    """退回改稿：原稿不动，尝试过程留痕。审计插入随外层写事务提交。"""
    audit_cur = await conn.execute(
        "INSERT INTO edit_attempts(entry_id, old_text, proposed_text, accepted, "
        "reason) VALUES (?, ?, ?, 0, ?)",
        (entry_id, old_text, proposed_text, reason),
    )
    return {
        "accepted": False,
        "reason": reason,
        "original_text": old_text,
        "entry": None,
        "turn": None,
        "published": None,
        "audit_id": audit_cur.lastrowid,
    }


# ---------------- 手动补发 / 结束本轮 ----------------


async def release_pending(turn_id: int) -> dict[str, Any]:
    async with db.write_tx() as conn:
        turn = await _get_turn(conn, turn_id)
        if turn is None:
            raise ServiceError(404, "轮次不存在")
        if turn["status"] == "closed":
            raise ServiceError(409, "本轮已结束")
        session_id = turn["session_id"]
        names = await get_names(conn, session_id)
        _entries, full, covered, _c = await _entry_dicts(conn, turn_id)
        new_chunks = await _flush_decidable(
            conn, session_id, turn_id, full, names
        )
        _entries, full, covered, _c = await _entry_dicts(conn, turn_id)
        return {
            "turn": _turn_dict(turn),
            "published": await _summary(conn, turn_id, full, covered, new_chunks),
        }


async def end_turn(turn_id: int) -> dict[str, Any]:
    """结束本轮：末块（含序号、final）与轮次 closed 在**同一写事务**入账。

    入账前任何中断都会整体回滚——轮次仍 open、原稿仍候播、序号未被占用，
    重启后重试本接口会重新取同一个序号把末块发出，观众已记下的序号依然有效。
    """
    async with db.write_tx() as conn:
        turn = await _get_turn(conn, turn_id)
        if turn is None:
            raise ServiceError(404, "轮次不存在")
        if turn["status"] == "closed":
            raise ServiceError(409, "本轮已经结束")
        session_id = turn["session_id"]
        names = await get_names(conn, session_id)
        _entries, full, covered, _c = await _entry_dicts(conn, turn_id)

        # 发言结束：发完余下字幕。完整姓名遮盖；残缺前缀原样发。
        new_chunks: list[dict[str, Any]] = []
        if len(full) > covered:
            new_chunks = await _publish_up_to(
                conn, session_id, turn_id, full, names, len(full), final=True
            )
        else:
            # 没有剩余文字：不产生空字幕块，只把本轮已有最后一块标记为 final。
            await conn.execute(
                "UPDATE chunks SET final = 1 WHERE turn_id = ? "
                "AND seq = (SELECT MAX(seq) FROM chunks WHERE turn_id = ?)",
                (turn_id, turn_id),
            )
            new_chunks = await _chunks_since(conn, turn_id, covered)
        await conn.execute(
            "UPDATE turns SET status = 'closed', "
            "closed_at = datetime('now') WHERE id = ?",
            (turn_id,),
        )

        turn_row = await _get_turn(conn, turn_id)
        _entries, full, covered, _c = await _entry_dicts(conn, turn_id)
        return {
            "turn": _turn_dict(turn_row),  # type: ignore[arg-type]
            "published": await _summary(conn, turn_id, full, covered, new_chunks),
        }


# ---------------- 查询 ----------------


async def list_entries(turn_id: int) -> list[dict[str, Any]]:
    async with db.read_tx() as conn:
        if await _get_turn(conn, turn_id) is None:
            raise ServiceError(404, "轮次不存在")
        entries, _full, _covered, _closed = await _entry_dicts(conn, turn_id)
        return [{k: v for k, v in e.items() if not k.startswith("_")} for e in entries]


async def list_chunks(
    session_id: int, after_seq: int
) -> list[dict[str, Any]]:
    # 只读快照事务：只会读到已 COMMIT 的字幕块，入账前的末块不可见。
    async with db.read_tx() as conn:
        if await get_session(conn, session_id) is None:
            raise ServiceError(404, "场次不存在")
        rows = await fetch_all(
            conn,
            "SELECT * FROM chunks WHERE session_id = ? AND seq > ? ORDER BY seq",
            (session_id, after_seq),
        )
        return [_chunk_dict(r) for r in rows]


async def session_state(session_id: int) -> dict[str, Any]:
    # 轮次状态与最新序号在同一个读事务快照里读取，保证二者来自同一份
    # 已入账状态，不会一个读到新状态、另一个读到旧序号。
    async with db.read_tx() as conn:
        session = await get_session(conn, session_id)
        if session is None:
            raise ServiceError(404, "场次不存在")
        turn_row = await _get_open_turn(conn, session_id)
        return {
            "session": session,
            "open_turn": _turn_dict(turn_row) if turn_row else None,
            "last_seq": await _last_seq(conn, session_id),
        }
