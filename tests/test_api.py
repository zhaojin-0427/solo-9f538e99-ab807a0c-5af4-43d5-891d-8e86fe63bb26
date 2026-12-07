"""端到端接口测试：SQLite 临时库 + FastAPI TestClient。"""

import os
import tempfile
import threading
import time

import pytest

_tmp = tempfile.mkdtemp(prefix="subtitle-test-")
os.environ["SUBTITLE_DB_PATH"] = os.path.join(_tmp, "test.db")
os.environ["LONG_POLL_SECONDS"] = "1"

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def session(client):
    r = client.post("/sessions", json={
        "title": "测试听证会",
        "names": ["张伟", "李娜", "王建国"],
    })
    assert r.status_code == 200
    return r.json()


def _add(client, sid, text, hold=False):
    return client.post(
        f"/sessions/{sid}/entries", json={"text": text, "hold": hold}
    )


def _chunks(client, sid, after=0, wait=False):
    return client.get(
        f"/sessions/{sid}/stream", params={"after_seq": after, "wait": wait}
    )


def _turn_id(client, sid):
    return client.get(f"/sessions/{sid}").json()["open_turn"]["id"]


# ---------------- 基础 ----------------


def test_docs_and_health(client):
    assert client.get("/healthz").json() == {"status": "ok"}
    assert client.get("/docs").status_code == 200
    assert client.get("/openapi.json").status_code == 200


def test_session_validation(client):
    r = client.post("/sessions", json={"title": "x", "names": ["  "]})
    assert r.status_code == 422
    assert client.get("/sessions/999999").status_code == 404


# ---------------- 流式遮盖 ----------------


def test_split_name_stream_and_masking(client, session):
    sid = session["id"]

    # 第一条：普通字发出，末尾"张"是姓名前缀，扣留
    r = _add(client, sid, "下面请张")
    data = r.json()
    assert data["published"]["released_text"] == "下面请"
    assert data["published"]["pending_text"] == "张"
    assert data["entry"]["state"] == "partial"

    # 第二条补齐姓名：完整"张伟"整体遮盖，扣留的"张"在遮盖块中发出
    r = _add(client, sid, "伟发言")
    data = r.json()
    assert "张伟" not in data["published"]["released_text"]
    assert data["published"]["released_text"] == "下面请██发言"
    assert data["published"]["pending_text"] == ""

    # 第三条含另一个姓名
    r = _add(client, sid, "请李娜补充")
    assert r.json()["published"]["released_text"].endswith("请██补充")


def test_hold_then_manual_release(client, session):
    sid = session["id"]
    r = _add(client, sid, "先存着", hold=True)
    data = r.json()
    assert data["published"]["new_chunks"] == []
    assert data["entry"]["state"] == "draft"
    assert data["published"]["pending_text"] == "先存着"

    turn_id = data["turn"]["id"]
    r = client.post(f"/turns/{turn_id}/release")
    assert r.status_code == 200
    assert r.json()["published"]["new_chunks"][0]["text"] == "先存着"


def test_edit_accepted_when_fully_pending(client, session):
    sid = session["id"]
    r = _add(client, sid, "王")
    entry_id = r.json()["entry"]["id"]
    assert r.json()["published"]["released_text"] == ""

    r = client.patch(f"/entries/{entry_id}", json={"text": "王建国你好"})
    assert r.status_code == 200
    data = r.json()
    assert data["accepted"] is True
    assert data["entry"]["text"] == "王建国你好"
    # 完整姓名遮盖后，普通字"你好"可发
    assert data["published"]["released_text"] == "███你好"


# ---------------- 改稿退回 ----------------


def test_edit_rule1_partial_entry_rejected(client, session):
    sid = session["id"]
    r = _add(client, sid, "大家好我是张")
    entry_id = r.json()["entry"]["id"]
    # "大家好我是"已发布，"张"扣留 -> 条目 partial，改稿必须退回
    assert r.json()["entry"]["state"] == "partial"

    r = client.patch(f"/entries/{entry_id}", json={"text": "大家好我是李"})
    data = r.json()
    assert data["accepted"] is False
    assert "已有文字发布" in data["reason"]
    assert data["original_text"] == "大家好我是张"

    # 原稿仍在
    entries = client.get(f"/turns/{_turn_id(client, sid)}/entries").json()
    assert any(e["text"] == "大家好我是张" for e in entries)


def test_edit_rule2_cross_boundary_name_rejected(client, session, monkeypatch):
    """规则二：改稿若改变已发前缀的遮盖结果则退回。

    真实流式状态机下，已发明文中的姓名首字后必随断档字符（否则当时就会被
    扣留），而改稿只能动候播区、删不掉已发的断档字符，因此该分支主要作为
    防御性兜底。这里 monkeypatch 渲染函数制造"已发遮盖结果变化"，验证分支。"""
    from app import service

    sid = session["id"]
    _add(client, sid, "普通开场")
    r = _add(client, sid, "候播", hold=True)
    entry_id = r.json()["entry"]["id"]

    real_render = service.anonymizer.render_segment

    def fake_render(text, start, end, names):
        result = real_render(text, start, end, names)
        # 仅对"改稿后重建文本"的已发前缀（start=0）渲染制造遮盖变化，
        # 模拟改稿导致已发部分遮盖结果不同
        if start == 0 and "伟同志" in text:
            return result + "█"
        return result

    monkeypatch.setattr(service.anonymizer, "render_segment", fake_render)
    r = client.patch(f"/entries/{entry_id}", json={"text": "伟同志"})
    data = r.json()
    assert data["accepted"] is False
    assert "遮盖结果" in data["reason"]
    assert data["original_text"] == "候播"


def test_edit_rule3_is_defensive_backstop(client, session, monkeypatch):
    """规则三（扣留区反向吞进已发文字）在真实流式状态机下通常被规则二先行拦截。
    用 monkeypatch 固定边界，证明服务层保留的兜底分支确实会退回并保留原稿。"""
    from app import service
    from app.anonymizer import compute_safe_boundary

    names = ["王建国"]
    rebuilt = "王王建国"
    covered = 2
    _safe, tent_start = compute_safe_boundary(rebuilt, names)
    assert tent_start < covered  # 兜底条件本身成立

    sid = session["id"]
    _add(client, sid, "普通开场")          # 制造已发前缀
    r = _add(client, sid, "候播", hold=True)
    entry_id = r.json()["entry"]["id"]

    real_boundary = service.anonymizer.compute_safe_boundary

    def fake_boundary(text, ns):
        safe, tent = real_boundary(text, ns)
        # 仅在重建后的文本上模拟"扣留起点退到已发区"，其余调用保持真实算法
        if text.endswith("触发规则三"):
            return safe, 0
        return safe, tent

    monkeypatch.setattr(service.anonymizer, "compute_safe_boundary", fake_boundary)
    r = client.patch(f"/entries/{entry_id}", json={"text": "触发规则三"})
    data = r.json()
    assert data["accepted"] is False
    assert "姓名开头" in data["reason"]
    assert data["original_text"] == "候播"   # 原稿保留


def test_closed_turn_edit_rejected(client, session):
    sid = session["id"]
    r = _add(client, sid, "我姓张")
    turn_id = r.json()["turn"]["id"]
    client.post(f"/turns/{turn_id}/end")
    entries = client.get(f"/turns/{turn_id}/entries").json()
    r = client.patch(f"/entries/{entries[0]['id']}", json={"text": "改改"})
    assert r.json()["accepted"] is False
    assert "已结束" in r.json()["reason"]


# ---------------- 轮次结束 / 切换 ----------------


def test_end_turn_flushes_all_and_marks_final(client, session):
    sid = session["id"]
    r = _add(client, sid, "我姓张")
    turn_id = r.json()["turn"]["id"]
    assert r.json()["published"]["pending_text"] == "张"

    r = client.post(f"/turns/{turn_id}/end")
    data = r.json()
    assert data["turn"]["status"] == "closed"
    assert data["published"]["pending_text"] == ""
    # 残缺前缀"张"原样发出（"张伟"才是姓名，单字"张"不遮盖）
    assert data["published"]["released_text"] == "我姓张"
    assert data["published"]["new_chunks"][-1]["final"] is True


def test_end_turn_without_residual_emits_no_empty_chunk(client, session):
    sid = session["id"]
    r = _add(client, sid, "全部可发的普通内容")
    turn_id = r.json()["turn"]["id"]
    assert r.json()["published"]["pending_text"] == ""
    before = len(_chunks(client, sid).json())

    r = client.post(f"/turns/{turn_id}/end")
    assert r.status_code == 200
    assert r.json()["published"]["new_chunks"] == []   # 不产生空字幕块
    after = _chunks(client, sid).json()
    assert len(after) == before                        # 块数不变
    assert after[-1]["final"] is True                  # 最后一块被标记 final


def test_new_turn_resets_matching(client, session):
    sid = session["id"]
    r = _add(client, sid, "张伟好")
    turn1 = r.json()["turn"]["id"]
    client.post(f"/turns/{turn1}/end")

    # 不开新轮直接录入：自动开第二轮
    r = _add(client, sid, "张伟好")
    turn2 = r.json()["turn"]["id"]
    assert turn2 != turn1
    assert r.json()["published"]["released_text"] == "██好"

    # 显式开轮冲突
    r = client.post(f"/sessions/{sid}/turns", json={"speaker": "居民甲"})
    assert r.status_code == 409
    client.post(f"/turns/{turn2}/end")
    r = client.post(f"/sessions/{sid}/turns", json={"speaker": "居民乙"})
    assert r.status_code == 200 and r.json()["turn_no"] == 3

    # 新一轮的"张"独立扣留，不受上一轮影响
    r = _add(client, sid, "张")
    assert r.json()["published"]["pending_text"] == "张"


# ---------------- 观众续取 ----------------


def test_audience_resume_by_seq(client, session):
    sid = session["id"]
    _add(client, sid, "第一句。")
    _add(client, sid, "第二句。")
    all_chunks = _chunks(client, sid).json()
    assert len(all_chunks) == 2
    first_seq = all_chunks[0]["seq"]

    later = _chunks(client, sid, after=first_seq).json()
    assert [c["seq"] for c in later] == [all_chunks[1]["seq"]]
    assert _chunks(client, sid, after=all_chunks[-1]["seq"]).json() == []


def test_concurrent_entries_keep_contiguous_seq(client, session):
    """并发录入同一场次：序号必须连续、无重复（验证场次级串行锁）。"""
    import concurrent.futures

    sid = session["id"]
    n = 12

    def post_one(i):
        return _add(client, sid, f"并发第{i}句").json()

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(post_one, range(n)))

    chunks = _chunks(client, sid).json()
    seqs = [c["seq"] for c in chunks]
    assert seqs == list(range(1, len(seqs) + 1))  # 连续且唯一
    assert len(seqs) >= n


def test_long_poll_returns_when_new_chunk(client, session):
    sid = session["id"]

    def delayed_post():
        time.sleep(0.5)
        _add(client, sid, "迟来的字幕")

    t = threading.Thread(target=delayed_post)
    t.start()
    t0 = time.time()
    r = _chunks(client, sid, after=0, wait=True)
    elapsed = time.time() - t0
    t.join()
    assert r.status_code == 200
    assert len(r.json()) >= 1
    assert elapsed < 5


# ---------------- 轮次结束原子入账（回归） ----------------


def test_end_turn_crash_before_commit_leaves_everything_pending(client, session):
    """末块与轮次关闭必须同一事务入账：COMMIT 前中断则整体回滚。

    回滚后：轮次仍 open、原稿仍候播、末块序号未被占用，观众按原进度看不到
    任何"半套 final"；重启后重试 end_turn 仍用同一个序号发出末块。
    """
    from app import db

    sid = session["id"]
    r = _add(client, sid, "我姓张")
    turn_id = r.json()["turn"]["id"]
    before = _chunks(client, sid).json()
    assert before[-1]["final"] is False
    next_seq = max(c["seq"] for c in before) + 1

    class CommitCrash(Exception):
        pass

    def crash_hook():
        raise CommitCrash("模拟入账前进程中断")

    db.commit_failure_hook = crash_hook
    try:
        with pytest.raises(Exception):
            client.post(f"/turns/{turn_id}/end")
    finally:
        db.commit_failure_hook = None

    # 轮次仍开放
    state = client.get(f"/sessions/{sid}").json()
    assert state["open_turn"] is not None
    assert state["open_turn"]["id"] == turn_id
    assert state["open_turn"]["status"] == "open"

    # 末块未入账：观众看到的块数/序号不变，且没有 final 块
    chunks = _chunks(client, sid).json()
    assert len(chunks) == len(before)
    assert all(c["final"] is False for c in chunks)
    assert state["last_seq"] == max(c["seq"] for c in before)

    # 原稿仍在候播
    entries = client.get(f"/turns/{turn_id}/entries").json()
    assert any(e["text"] == "我姓张" for e in entries)

    # 重启进程（重新走 lifespan 建表流程，数据在 SQLite 卷里）后重试结束
    with TestClient(app) as fresh:
        r = fresh.post(f"/turns/{turn_id}/end")
        assert r.status_code == 200
        data = r.json()
        assert data["turn"]["status"] == "closed"
        final_chunk = data["published"]["new_chunks"][-1]
        # 序号没有被失败的那次占用：重试仍拿到原来的下一个序号
        assert final_chunk["seq"] == next_seq
        assert final_chunk["final"] is True
        assert final_chunk["text"] == "张"

    # 观众按中断前记下的序号续取，正好接上重试发出的末块，不跳过
    resume = _chunks(client, sid, after=next_seq - 1).json()
    assert [c["seq"] for c in resume] == [next_seq]
    assert resume[0]["final"] is True
    assert _chunks(client, sid, after=next_seq).json() == []


def test_uncommitted_write_is_invisible_to_other_connection(client, session):
    """跨连接隔离：一个写事务未提交时，其他连接（观众/其他场）看不到它。"""
    from app import db as db_mod
    from app.config import settings

    sid = session["id"]
    # "张"是姓名前缀会被扣留，结束本轮时才会产生末块
    r = _add(client, sid, "我姓张")
    turn_id = r.json()["turn"]["id"]
    assert r.json()["published"]["pending_text"] == "张"
    last_seq = client.get(f"/sessions/{sid}").json()["last_seq"]

    async def hold_uncommitted():
        # 手动开一个写事务，写入末块但始终不提交
        conn = await db_mod.connect()
        await conn.execute("BEGIN IMMEDIATE")
        await conn.execute(
            "INSERT INTO chunks(seq, session_id, turn_id, text, covered_pos, final) "
            "VALUES (?, ?, ?, ?, ?, 1)",
            (last_seq + 1, sid, turn_id, "不该被看到", 99,),
        )
        return conn

    async def close_later(conn):
        await conn.execute("ROLLBACK")
        await conn.close()

    conn = asyncio_run(hold_uncommitted())
    try:
        # 观众读连接在独立事务里，绝不能读到未提交的末块
        async def reader_view():
            async with db_mod.read_tx() as rc:
                cur = await rc.execute(
                    "SELECT MAX(seq) AS s FROM chunks WHERE session_id = ?",
                    (sid,),
                )
                return (await cur.fetchone())["s"]

        assert asyncio_run(reader_view()) == last_seq
        assert client.get(f"/sessions/{sid}").json()["last_seq"] == last_seq
    finally:
        asyncio_run(close_later(conn))

    # 回滚后序号仍可复用
    r = client.post(f"/turns/{turn_id}/end")
    assert r.status_code == 200
    assert r.json()["published"]["new_chunks"][-1]["seq"] == last_seq + 1
    assert settings.db_path  # 配置仍指向同一 SQLite 文件（卷）


def test_other_session_commit_cannot_flush_pending_final(client):
    """其他场次的录入提交不能让本轮未结束事务的末块提前入账。"""
    s1 = client.post("/sessions", json={
        "title": "甲场", "names": ["张伟"]}).json()
    s2 = client.post("/sessions", json={
        "title": "乙场", "names": ["李娜"]}).json()
    sid1, sid2 = s1["id"], s2["id"]

    # 甲场留一个候播尾块（"张"扣留），先不结束
    r = _add(client, sid1, "我姓张")
    turn1 = r.json()["turn"]["id"]
    assert r.json()["published"]["pending_text"] == "张"
    last1 = client.get(f"/sessions/{sid1}").json()["last_seq"]

    import concurrent.futures

    def work(args):
        sid, i = args
        return _add(client, sid, f"乙场第{i}句").status_code

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(work, [(sid2, i) for i in range(8)]))
    assert all(code == 200 for code in results)

    # 乙场怎么提交都不影响甲场：甲场仍开放、无 final 块、序号未被推进
    state1 = client.get(f"/sessions/{sid1}").json()
    assert state1["open_turn"]["id"] == turn1
    assert state1["open_turn"]["status"] == "open"
    assert state1["last_seq"] == last1
    chunks1 = _chunks(client, sid1).json()
    assert all(c["final"] is False for c in chunks1)

    # 甲场自己结束：末块与 closed 同时生效，且序号只在甲场内连续
    r = client.post(f"/turns/{turn1}/end")
    data = r.json()
    assert data["turn"]["status"] == "closed"
    assert data["published"]["new_chunks"][-1]["final"] is True
    assert data["published"]["new_chunks"][-1]["seq"] == last1 + 1

    # 两场各自从 seq=1 独立连续编号，互不串号
    seqs2 = [c["seq"] for c in _chunks(client, sid2).json()]
    assert seqs2 == list(range(1, len(seqs2) + 1))


def test_session_state_turn_status_and_last_seq_share_snapshot(client, session):
    """场次响应里的轮次状态和最新序号必须取自同一份已入账状态。"""
    sid = session["id"]
    r = _add(client, sid, "第一句")
    turn_id = r.json()["turn"]["id"]
    state = client.get(f"/sessions/{sid}").json()
    assert state["open_turn"]["id"] == turn_id
    assert state["open_turn"]["status"] == "open"
    assert state["last_seq"] == 1

    client.post(f"/turns/{turn_id}/end")
    state = client.get(f"/sessions/{sid}").json()
    # 已无开放轮，且最后序号与实际末块一致（同快照，不会出现 closed 却旧序号）
    assert state["open_turn"] is None
    chunks = _chunks(client, sid).json()
    assert state["last_seq"] == chunks[-1]["seq"]
    assert chunks[-1]["final"] is True


def test_long_poll_returns_final_chunk_when_turn_ends_while_waiting(client, session):
    """观众长轮询等字幕时，速记员仍可结束发言，末块入账后立即唤醒续取。"""
    sid = session["id"]
    r = _add(client, sid, "结束语我姓张")
    turn_id = r.json()["turn"]["id"]
    seen = max(c["seq"] for c in _chunks(client, sid).json())

    def end_while_waiting():
        time.sleep(0.5)
        rr = client.post(f"/turns/{turn_id}/end")
        assert rr.status_code == 200

    t = threading.Thread(target=end_while_waiting)
    t.start()
    t0 = time.time()
    r = _chunks(client, sid, after=seen, wait=True)
    elapsed = time.time() - t0
    t.join()

    assert r.status_code == 200
    got = r.json()
    assert len(got) >= 1
    assert got[-1]["final"] is True
    assert got[-1]["text"] == "张"
    assert elapsed < 5
    # 轮询结束后轮次确实已关闭
    assert client.get(f"/sessions/{sid}").json()["open_turn"] is None


def asyncio_run(coro):
    """测试辅助：在独立事件循环里跑一个协程（测试线程本没有运行中的 loop）。"""
    import asyncio as _asyncio

    return _asyncio.new_event_loop().run_until_complete(coro)
