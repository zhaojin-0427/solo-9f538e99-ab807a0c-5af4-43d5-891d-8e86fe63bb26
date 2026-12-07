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
