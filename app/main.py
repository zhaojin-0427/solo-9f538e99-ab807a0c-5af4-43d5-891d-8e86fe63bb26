"""FastAPI 字幕发布接口。

启动后访问：
- ``/docs``      Swagger UI，可直接演示录入、改稿、续取
- ``/redoc``     ReDoc 文档
- ``/healthz``   健康检查（Docker 容器探针用）
"""

from __future__ import annotations

import asyncio

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import JSONResponse

from . import service
from .config import settings
from .db import fetch_one, init_db, read_tx
from .schemas import (
    ChunkOut,
    EditResult,
    EntryCreate,
    EntryEdit,
    EntryOut,
    EntryResult,
    SessionCreate,
    SessionOut,
    SessionState,
    TurnCreate,
    TurnEndResult,
    TurnOut,
)

from contextlib import asynccontextmanager


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # 建表 + WAL；后续每次请求由服务层自行开独立连接/事务。
    await init_db()
    yield


app = FastAPI(
    title="社区听证会字幕匿名发布服务",
    version="1.1.0",
    description=(
        "速记员逐条录入字幕；系统按会前姓名表自动遮盖全名，"
        "支持跨条姓名、流式发布、候播稿修改与观众按序号续取。"
        "末块与轮次结束在同一事务原子入账，重启后序号仍有效。"
    ),
    lifespan=lifespan,
)


def _raise(err: service.ServiceError) -> None:
    raise HTTPException(status_code=err.status_code, detail=err.detail)


# ---------------- 场次 ----------------


@app.post("/sessions", response_model=SessionOut, tags=["场次"],
          summary="创建听证会场次并登记姓名表")
async def create_session(body: SessionCreate):
    try:
        return await service.create_session(body.title, body.names)
    except service.ServiceError as err:
        _raise(err)


@app.get("/sessions/{session_id}", response_model=SessionState, tags=["场次"],
         summary="查看场次状态（姓名表、当前开放轮、最后发布序号；同一快照）")
async def get_session_state(session_id: int):
    try:
        return await service.session_state(session_id)
    except service.ServiceError as err:
        _raise(err)


# ---------------- 轮次 ----------------


@app.post("/sessions/{session_id}/turns", response_model=TurnOut, tags=["轮次"],
          summary="开始新一轮发言（换人时调用，之后重新匹配姓名）")
async def create_turn(session_id: int, body: TurnCreate):
    try:
        async with await service.session_lock(session_id):
            return await service.create_turn(session_id, body.speaker)
    except service.ServiceError as err:
        _raise(err)


@app.post("/turns/{turn_id}/end", response_model=TurnEndResult, tags=["轮次"],
          summary="结束本轮：末块与轮次关闭原子入账（残缺姓名前缀原样发出）")
async def end_turn(turn_id: int):
    try:
        turn = await service.get_turn(turn_id)
        if turn is None:
            raise service.ServiceError(404, "轮次不存在")
        async with await service.session_lock(turn["session_id"]):
            return await service.end_turn(turn_id)
    except service.ServiceError as err:
        _raise(err)


@app.post("/turns/{turn_id}/release", response_model=TurnEndResult, tags=["轮次"],
          summary="手动补发当前能判定的候播文字（hold 之后想发时调用）")
async def release_pending(turn_id: int):
    try:
        turn = await service.get_turn(turn_id)
        if turn is None:
            raise service.ServiceError(404, "轮次不存在")
        async with await service.session_lock(turn["session_id"]):
            return await service.release_pending(turn_id)
    except service.ServiceError as err:
        _raise(err)


# ---------------- 录入 / 改稿 ----------------


@app.post("/sessions/{session_id}/entries", response_model=EntryResult,
          tags=["速记员"], summary="录入一条字幕（可先发能判定的字，或 hold 暂存）")
async def add_entry(session_id: int, body: EntryCreate):
    try:
        async with await service.session_lock(session_id):
            return await service.add_entry(session_id, body.text, body.hold)
    except service.ServiceError as err:
        _raise(err)


@app.patch("/entries/{entry_id}", response_model=EditResult, tags=["速记员"],
           summary="修改候播稿；危害已发内容的改稿会被退回并保留原稿")
async def edit_entry(entry_id: int, body: EntryEdit):
    try:
        # 先查条目所属场次再加该场次的锁，保证同场写操作串行。
        async with await service.session_lock(await _session_of_entry(entry_id)):
            return await service.edit_entry(entry_id, body.text, body.hold)
    except service.ServiceError as err:
        _raise(err)


async def _session_of_entry(entry_id: int) -> int:
    """在只读事务里取条目所属场次；条目不存在直接 404。"""
    async with read_tx() as conn:
        row = await fetch_one(
            conn, "SELECT session_id FROM entries WHERE id = ?", (entry_id,)
        )
        if row is None:
            raise service.ServiceError(404, "字幕条目不存在")
        return row["session_id"]


@app.get("/turns/{turn_id}/entries", response_model=list[EntryOut], tags=["速记员"],
         summary="查看本轮全部原稿及每条状态（draft/partial/released/final）")
async def list_entries(turn_id: int):
    try:
        return await service.list_entries(turn_id)
    except service.ServiceError as err:
        _raise(err)


# ---------------- 观众 ----------------


@app.get("/sessions/{session_id}/stream", response_model=list[ChunkOut],
         tags=["观众"], summary="按最后收到的序号续取字幕（支持长轮询，只读到账数据）")
async def stream(
    session_id: int,
    after_seq: int = Query(
        0, ge=0, description="最后收到的序号；首次取 0，之后传上一批最大 seq"
    ),
    wait: bool = Query(True, description="暂无新字幕时是否长轮询等待"),
):
    try:
        # 每轮查询开一个新的只读快照事务：既能读到最新已入账数据，
        # 又不会让长轮询占住一个快照挡住结束发言的写入。
        chunks = await service.list_chunks(session_id, after_seq)
        if not chunks and wait:
            deadline = settings.long_poll_seconds
            elapsed = 0.0
            while elapsed < deadline:
                await asyncio.sleep(settings.poll_interval)
                elapsed += settings.poll_interval
                chunks = await service.list_chunks(session_id, after_seq)
                if chunks:
                    break
        return chunks
    except service.ServiceError as err:
        _raise(err)


@app.exception_handler(service.ServiceError)
async def service_error_handler(_request, exc: service.ServiceError):  # pragma: no cover
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})


@app.get("/healthz", tags=["运维"], summary="健康检查")
async def healthz():
    return {"status": "ok"}
