# 社区听证会字幕匿名发布服务

社区听证会直播场景下的字幕发布接口。速记员逐条录入字幕，系统按**会前给定的姓名表**
自动遮住全名，支持姓名被拆在同一轮的多条字幕里、流式发布能判定的字、候播稿修改，
以及观众凭最后收到的序号续取。

## 一、启动

### Docker Compose（交付方式）

```bash
docker compose up --build
# 服务在 http://localhost:8000
# 交互式文档：http://localhost:8000/docs   （可直接在页面上演示全部接口）
# ReDoc：      http://localhost:8000/redoc
```

SQLite 数据文件落在命名卷 `subtitle-data` 的 `/data/subtitles.db`（WAL 模式），
容器重建不丢数据。

### 本地直接运行

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
SUBTITLE_DB_PATH=./subtitles.db .venv/bin/uvicorn app.main:app --reload
```

## 二、核心规则

| 规则 | 实现方式 |
| --- | --- |
| 按姓名表遮全名 | 姓名每个字符替换为一个 `█`，遮盖后长度不变，位置与原稿严格对应 |
| 姓名拆在同一轮几条字幕里也要遮全 | 按**整轮拼接文本**匹配，不按单条字幕匹配 |
| 换人后重新匹配 | 一轮发言结束后开新轮，匹配状态归零，轮间互不影响 |
| 先发能判定的字 | 文本末尾"恰好是某个姓名前缀"的部分先行扣留，其余普通字立即发布；完整姓名命中整体遮盖后即可发布 |
| 也可等整条能判定再发 | 录入/改稿时传 `hold=true` 只入库不发布，之后调 `/turns/{id}/release` 手动补发 |
| 发言结束发完余下 | `POST /turns/{id}/end` 冲刷全部候播文字：完整姓名遮盖，残缺前缀原样发出 |
| 改稿危害已发内容则退回 | 三重校验（见下），退回时原稿不动，尝试过程写入 `edit_attempts` 审计表 |
| 观众按序号续取 | `GET /sessions/{id}/stream?after_seq=N`，支持长轮询 |

### 改稿三重校验

1. **条目已有部分发布（partial）→ 退回**：改动必然触及已发文字。
2. **已发前缀的遮盖结果变化 → 退回**：对重建前后的整轮原文分别渲染
   `full[:covered]`，逐字比对，不一样就退回。
3. **尚待确认的姓名开头反向吞进已发文字 → 退回**：重建后若扣留区起点
   `tent_start < covered`，说明已发文字会落入新的姓名开头，退回。

> 说明：在流式状态机下，能发出去的姓名首字后面必然跟着断档字符（否则当时就会被
> 扣留），而改稿只能动候播区、删不掉已发的断档字符，因此规则 2、3 在真实流程中
> 属于防御性兜底，高频命中的是规则 1。两条兜底分支均有测试覆盖。

## 三、/docs 演示脚本（按顺序调用）

1. `POST /sessions`，body：
   ```json
   {"title": "社区听证会-2026-12-07", "names": ["张伟", "李娜", "王建国"]}
   ```
   记下返回的 `id`（下面记作 `{sid}`）。
2. 录入第一条（姓名被拆开）：`POST /sessions/{sid}/entries`
   ```json
   {"text": "下面请张"}
   ```
   → 返回 `released_text="下面请"`、`pending_text="张"`，末尾"张"作为姓名前缀扣留。
3. 录入第二条补齐姓名：
   ```json
   {"text": "伟发言"}
   ```
   → `released_text="下面请██发言"`，全名整体遮盖，之前扣留的"张"在遮盖块中发出。
4. 暂存一条不发布：`POST /sessions/{sid}/entries`
   ```json
   {"text": "王建国你好", "hold": true}
   ```
   → `new_chunks=[]`、`state="draft"`；再调 `POST /turns/{turnId}/release` 手动补发，
   得到 `███你好`。
5. 改稿：先录一条 partial 的 `"大家好我是张"`，再 `PATCH /entries/{id}`
   改成 `"大家好我是李"` → `accepted=false`，`reason` 说明退回原因，`original_text`
   保留原稿。
6. 结束本轮：`POST /turns/{turnId}/end` → 候播清零，最后一块 `final=true`，
   残缺前缀原样发出（单字"张"不是全名，不遮盖）。
7. 观众续取：`GET /sessions/{sid}/stream?after_seq=0` 取全部；之后把 `after_seq`
   设为上一批最大序号即可增量续取，断线重连不重复、不遗漏。`wait=true` 时长轮询。

## 四、接口一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/sessions` | 建场次、登记姓名表 |
| GET | `/sessions/{id}` | 场次状态（姓名表、当前轮、最后序号） |
| POST | `/sessions/{id}/turns` | 显式开始新一轮（换人） |
| POST | `/sessions/{id}/entries` | 录入一条字幕（`hold` 控制是否暂存） |
| PATCH | `/entries/{id}` | 改候播稿（危害已发内容则退回） |
| GET | `/turns/{id}/entries` | 本轮原稿与每条状态 |
| POST | `/turns/{id}/release` | 手动补发当前能判定的字 |
| POST | `/turns/{id}/end` | 结束本轮，发完余下字幕 |
| GET | `/sessions/{id}/stream` | 观众按 `after_seq` 续取（长轮询） |
| GET | `/healthz` | 健康检查 |

## 五、数据模型（SQLite）

- `sessions` / `names`：场次与姓名表
- `turns`：一轮发言（`open` / `closed`）
- `entries`：速记原稿，改稿直接更新并在审计表留痕
- `chunks`：已发布字幕块，`(session_id, seq)` 联合主键，序号场内连续
- `edit_attempts`：全部改稿尝试（接受/退回、原稿、拟稿、原因）

## 六、自测

```bash
.venv/bin/python -m pytest -q
```

覆盖：算法层前缀扣留/跨条姓名/包含关系/轮末放行；接口层流式遮盖、hold 补发、
三种改稿退回、轮次结束与切换、观众序号续取、长轮询唤醒，共 23 个用例。
