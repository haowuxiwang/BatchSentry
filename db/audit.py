"""审计追踪哈希链（TODO 0-88）—— `audit_log` 行的防篡改校验。

## 只链 `audit_log`，**不**链 `llm_call_audit`

`audit_log` 是 GMP 审计追踪（谁在何时改了什么），被篡改即等于**掩盖此前
记录的信息**（21 CFR Part 11 11.10(e)）。`llm_call_audit` 是**技术追踪**
（token/延迟/模型版本，用于定位"这页为何失败"），不是质量体系记录；给它
加链会牵连测试清理与未来迁移，收益与复杂度不匹配。这不是遗漏，是边界。

## 设计约束（与全库事务语义对齐）

- `insert_audit()` **不 commit**：调用方保持原事务语义。多个站点把审计与
  业务写放在**同一次 commit**（`actions.py` 的 retry/delete、`stage2.py` 的
  抑制台账），擅自 commit 会提前闭合别人的事务边界。
- 读「最后一行 row_hash → 计算 → INSERT」必须在**同一临界区**：两个协程若
  在同一 prev 上各插一行，链会立刻出现分叉（verify 报 BREAK，但不是真的
  篡改）。临界区用**按事件循环**创建的锁——模块级单锁在 pytest 多事件循环
  下会在竞争时绑定首个循环而报错。
- 该锁**独立于** `core.pipeline.db_lock`：持有 `db_lock` 的调用方再进本锁
  不会死锁（本锁从不反向获取 `db_lock`）。顺序恒为 `db_lock → audit lock`。
- `created_at` 由本模块**显式生成**（`%Y-%m-%d %H:%M:%S`，与
  `datetime('now','localtime')` 同口径），保证"参与哈希的字符串"与
  "落库的值"逐字一致；依赖 DEFAULT 会算出一个永远对不上的哈希。

## 尾部锚点（v19）—— 链本身看不见「整段删尾」

只靠 `prev_hash` 串联时，**删掉最后 N 行不会留下任何断点**：剩余行的
prev/row_hash 仍然逐行自洽，verify 会返回 ok。`audit_anchor` 单行表把
「已确认的链尾状态」（首行 hash / 行数 / 尾行 hash）独立于 `audit_log`
保存，每次写入随**同一事务**更新；verify 在链本身自洽后再核对锚点，
从而把「尾部被截断」从"看不见"变成"报错"。

锚点自身也在同一个库文件里：能改库文件的人可以连锚点一起改。这不是
遗漏，而是没有**外部**可信时间戳/远端锚定时的固有上限；本模块只保证
「只删 `audit_log` 尾部」这种最常见、也是最容易发生的形态能被发现。

## 操作者通道（P2a v22）—— 归因通道，不是自然人

`operator` 非 NULL 的行进入 **v2 哈希载荷**（`audit-chain-v2`，载荷尾部追加
operator）；历史行 operator 恒 NULL ⇒ 沿用 v1 载荷，**逐字节不变**（迁移
回填不需要重算历史链）。篡改 operator 的任何方向 —— 给 v2 行抹掉 operator
（退回 v1 复算）、给历史行补上 operator（升到 v2 复算）、或改值 —— 都会让
重算哈希与 row_hash 不符并被定位到具体行。

本系统无认证：operator 只归因到**通道**（`pipeline` = 机器写入 /
`local_user` = 本地复核页人工操作），**不归因到自然人**。不得把它读成
21 CFR Part 11 意义上的电子签名身份；那需要认证体系，属另一项工作。

## 已知边界（不自动修复）

失败事务回滚会让链在**已提交行之间**出现断点（回滚只能撤掉自己那行，
撤不掉别人已提交的后继行）。`verify_audit_chain()` 会如实报 BREAK ——
这**可能**是失败事务所致，也可能是篡改；必须人工确认，**不得**自动重排
或重算（自动修复会销毁证据）。
"""
from __future__ import annotations

import asyncio
import hashlib
import sqlite3
import weakref
from datetime import datetime

CHAIN_TAG = "audit-chain-v1"
# v2（P2a）：operator 非 NULL 的行用 v2 标签 + 载荷尾部追加 operator。
# 分版本而非直接改 v1 载荷：历史行（operator 恒 NULL）的已落库哈希必须
# 保持可复算，否则一次加列会把整条历史链判成"篡改"。
CHAIN_TAG_V2 = "audit-chain-v2"
_SEP = "\x1f"  # ASCII Unit Separator：字段值里不会自然出现，避免拼接歧义

# 尾部锚点表（v19）。`schema.sql` 里有同一份定义；这里保留一份是为了
# `insert_audit` 在**未经 init_schema 的库**（单测直接建 audit_log）上也能自愈。
# 三处（schema.sql / 本常量 / 迁移）刻意都是 `IF NOT EXISTS`，重复执行无副作用。
ANCHOR_DDL = (
    "CREATE TABLE IF NOT EXISTS audit_anchor ("
    "id INTEGER PRIMARY KEY CHECK (id = 1),"
    "head_hash TEXT NOT NULL DEFAULT '',"
    "row_count INTEGER NOT NULL DEFAULT 0,"
    "last_hash TEXT NOT NULL DEFAULT '',"
    "updated_at TIMESTAMP)"
)

# 锚点只增不改地跟随链尾：`row_count + 1`，尾 hash 取新行；首 hash 仅在
# 计数为 0（空链）时初始化为新行 —— 之后不再覆盖（覆盖会掩盖头部删除）。
ANCHOR_UPSERT = (
    "INSERT INTO audit_anchor (id, head_hash, row_count, last_hash, updated_at) "
    "VALUES (1, ?, 1, ?, ?) "
    "ON CONFLICT(id) DO UPDATE SET "
    "row_count = audit_anchor.row_count + 1, "
    "head_hash = CASE WHEN audit_anchor.row_count = 0 "
    "THEN excluded.head_hash ELSE audit_anchor.head_hash END, "
    "last_hash = excluded.last_hash, updated_at = excluded.updated_at"
)

# 每个事件循环一把锁（见模块 docstring「设计约束」）。
_locks: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]" = (
    weakref.WeakKeyDictionary()
)


def _audit_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _locks.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _locks[loop] = lock
    return lock


def _norm(value) -> str:
    """链串里的 None 一律视作空串（与 SQL 的 NULL 语义一致）。"""
    return "" if value is None else str(value)


def audit_row_hash(
    *,
    prev_hash: str | None,
    job_id: str | None,
    finding_id: int | None,
    action: str | None,
    detail: str | None,
    created_at: str | None,
    operator: str | None = None,
) -> str:
    """计算单行审计记录的 SHA-256（hex）。

    迁移回填（`db/client.py::_migrate_v17`）与在线写入必须调用**同一个**
    函数 —— 否则历史行与新增行口径漂移，verify 会把所有新行判成篡改。

    operator=None ⇒ v1 载荷（历史行逐字节不变）；非 None ⇒ v2 载荷
    （标签换 v2 + 尾部追加 operator），见模块 docstring「操作者通道」。
    """
    fields = [
        CHAIN_TAG if operator is None else CHAIN_TAG_V2,
        _norm(prev_hash),
        _norm(job_id),
        _norm(finding_id),
        _norm(action),
        _norm(detail),
        _norm(created_at),
    ]
    if operator is not None:
        fields.append(_norm(operator))
    payload = _SEP.join(fields)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def audit_timestamp() -> str:
    """审计时间戳（本地时间，与全库 `datetime('now','localtime')` 同格式）。"""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


async def insert_audit(
    db,
    job_id: str,
    action: str,
    *,
    detail: str | None = None,
    finding_id: int | None = None,
    created_at: str | None = None,
    operator: str | None = None,
) -> str:
    """写入一条带链哈希的审计记录（**不 commit**），返回本行 row_hash。

    Args:
        db: 已连接的 aiosqlite 连接（调用方负责 commit / rollback）。
        job_id: 归属 id；系统级事件用 `"system"`（与既有口径一致）。
        action: 事件名（如 `status_transition` / `finding_update`）。
        detail: 明细；None 落库为 NULL，参与哈希时按空串。
        finding_id: 关联 finding（历史 id 快照，不加外键）。
        created_at: 显式时间（默认取当前本地时间）。
        operator: 操作者通道（pipeline / local_user）；None ⇒ 历史 v1 口径。
    """
    async with _audit_lock():
        # 锚点表缺失的库（单测直接建 audit_log / 没跑 init_schema）先自愈；
        # IF NOT EXISTS 在已建表路径上是廉价 no-op。
        await db.execute(ANCHOR_DDL)
        cursor = await db.execute(
            "SELECT row_hash FROM audit_log ORDER BY id DESC LIMIT 1")
        row = await cursor.fetchone()
        prev_hash = (row[0] if row else None) or ""
        stamp = created_at or audit_timestamp()
        row_hash = audit_row_hash(
            prev_hash=prev_hash,
            job_id=job_id,
            finding_id=finding_id,
            action=action,
            detail=detail,
            created_at=stamp,
            operator=operator,
        )
        await db.execute(
            "INSERT INTO audit_log "
            "(job_id, finding_id, action, detail, created_at, prev_hash, row_hash, operator) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (job_id, finding_id, action, detail, stamp, prev_hash, row_hash, operator),
        )
        # 与审计行**同一事务**（本函数不 commit）—— 回滚时锚点一起回退，
        # 不会留下「锚点比链更超前」的假截断。
        await db.execute(ANCHOR_UPSERT, (row_hash, row_hash, stamp))
        return row_hash


async def _read_anchor(db) -> dict | None:
    """读尾部锚点（单行）；表不存在或没有锚点行时返回 None。

    表缺失是**旧库/构造性库**的形态，不是异常：verify 会据此报「无法确认
    尾部完整」，而不是抛错（校验端点不能因为表缺失就 500）。
    """
    try:
        cursor = await db.execute(
            "SELECT head_hash, row_count, last_hash FROM audit_anchor WHERE id = 1")
        row = await cursor.fetchone()
    except sqlite3.OperationalError:
        return None
    return None if row is None else dict(row)


async def verify_audit_chain(db) -> dict:
    """按 id ASC 重算整条链 + 核对尾部锚点，返回校验结论。

    Returns:
        ``{"ok": bool, "rows": int, "first_bad_id": int | None, "reason": str | None}``

    只读、不修复：任何不一致都交由人工确认（见模块 docstring「已知边界」）。
    链本身先校验（能定位到具体行），**之后**才核对锚点 —— 锚点只能回答
    "尾部少了/多了"，指不出是哪一行，故只在链自洽时才有意义。

    整个校验持有 `_audit_lock`：`insert_audit` 在**同一临界区**里写
    audit_log 行与锚点，因此这里看到的是"要么都有、要么都没有"的一致快照。
    否则并发写入恰好落在"读链"与"读锚点"之间，会误报「尾部被截断」。
    """
    async with _audit_lock():
        return await _verify_audit_chain_unlocked(db)


async def _verify_audit_chain_unlocked(db) -> dict:
    # v17 迁移会在 v22 加列**之前**调用本函数（回填历史链时校验）⇒ 必须
    # 容忍 operator 列尚不存在，按 NULL（= v1 口径）参与复算。
    cursor = await db.execute("PRAGMA table_info(audit_log)")
    cols = {row[1] for row in await cursor.fetchall()}
    op_expr = "operator" if "operator" in cols else "NULL AS operator"
    cursor = await db.execute(
        "SELECT id, job_id, finding_id, action, detail, created_at, "
        f"prev_hash, row_hash, {op_expr} FROM audit_log ORDER BY id ASC")
    rows = await cursor.fetchall()
    prev = ""
    for raw in rows:
        r = dict(raw)
        expected_prev = prev
        stored_prev = _norm(r.get("prev_hash"))
        stored_hash = r.get("row_hash")
        if stored_prev != expected_prev:
            return {
                "ok": False,
                "rows": len(rows),
                "first_bad_id": r.get("id"),
                "reason": (
                    f"第 {r.get('id')} 行 prev_hash 与上一行不连续"
                    "（可能由失败事务回滚造成，也可能是篡改；需人工确认）"
                ),
            }
        if not stored_hash:
            return {
                "ok": False,
                "rows": len(rows),
                "first_bad_id": r.get("id"),
                "reason": f"第 {r.get('id')} 行缺少 row_hash（疑似未回填的历史行）",
            }
        expected = audit_row_hash(
            prev_hash=expected_prev,
            job_id=r.get("job_id"),
            finding_id=r.get("finding_id"),
            action=r.get("action"),
            detail=r.get("detail"),
            created_at=r.get("created_at"),
            operator=r.get("operator"),
        )
        if stored_hash != expected:
            return {
                "ok": False,
                "rows": len(rows),
                "first_bad_id": r.get("id"),
                "reason": f"第 {r.get('id')} 行 row_hash 与内容不一致（疑似被篡改）",
            }
        prev = stored_hash

    anchor = await _read_anchor(db)
    if anchor is None:
        return {
            "ok": False,
            "rows": len(rows),
            "first_bad_id": None,
            "reason": (
                "缺少审计链锚点（v19 迁移未执行或锚点表被删除），"
                "无法确认链尾未被截断"
            ),
        }
    anchor_rows = int(anchor.get("row_count") or 0)
    anchor_head = _norm(anchor.get("head_hash"))
    anchor_last = _norm(anchor.get("last_hash"))
    actual_head = _norm(rows[0]["row_hash"]) if rows else ""
    if (anchor_rows, anchor_head, anchor_last) != (len(rows), actual_head, prev):
        return {
            "ok": False,
            "rows": len(rows),
            "first_bad_id": None,
            "reason": (
                f"审计链与锚点不一致（锚点 {anchor_rows} 行，实际 {len(rows)} 行）："
                "疑似尾部被截断，或存在绕过 insert_audit 的写入"
            ),
        }
    return {"ok": True, "rows": len(rows), "first_bad_id": None, "reason": None}
