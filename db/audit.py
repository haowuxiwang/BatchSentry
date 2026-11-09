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

## 已知边界（不自动修复）

失败事务回滚会让链在**已提交行之间**出现断点（回滚只能撤掉自己那行，
撤不掉别人已提交的后继行）。`verify_audit_chain()` 会如实报 BREAK ——
这**可能**是失败事务所致，也可能是篡改；必须人工确认，**不得**自动重排
或重算（自动修复会销毁证据）。
"""
from __future__ import annotations

import asyncio
import hashlib
import weakref
from datetime import datetime

CHAIN_TAG = "audit-chain-v1"
_SEP = "\x1f"  # ASCII Unit Separator：字段值里不会自然出现，避免拼接歧义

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
) -> str:
    """计算单行审计记录的 SHA-256（hex）。

    迁移回填（`db/client.py::_migrate_v17`）与在线写入必须调用**同一个**
    函数 —— 否则历史行与新增行口径漂移，verify 会把所有新行判成篡改。
    """
    payload = _SEP.join([
        CHAIN_TAG,
        _norm(prev_hash),
        _norm(job_id),
        _norm(finding_id),
        _norm(action),
        _norm(detail),
        _norm(created_at),
    ])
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
) -> str:
    """写入一条带链哈希的审计记录（**不 commit**），返回本行 row_hash。

    Args:
        db: 已连接的 aiosqlite 连接（调用方负责 commit / rollback）。
        job_id: 归属 id；系统级事件用 `"system"`（与既有口径一致）。
        action: 事件名（如 `status_transition` / `finding_update`）。
        detail: 明细；None 落库为 NULL，参与哈希时按空串。
        finding_id: 关联 finding（历史 id 快照，不加外键）。
        created_at: 显式时间（默认取当前本地时间）。
    """
    async with _audit_lock():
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
        )
        await db.execute(
            "INSERT INTO audit_log "
            "(job_id, finding_id, action, detail, created_at, prev_hash, row_hash) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (job_id, finding_id, action, detail, stamp, prev_hash, row_hash),
        )
        return row_hash


async def verify_audit_chain(db) -> dict:
    """按 id ASC 重算整条链，返回校验结论。

    Returns:
        ``{"ok": bool, "rows": int, "first_bad_id": int | None, "reason": str | None}``

    只读、不修复：任何不一致都交由人工确认（见模块 docstring「已知边界」）。
    """
    cursor = await db.execute(
        "SELECT id, job_id, finding_id, action, detail, created_at, "
        "prev_hash, row_hash FROM audit_log ORDER BY id ASC")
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
        )
        if stored_hash != expected:
            return {
                "ok": False,
                "rows": len(rows),
                "first_bad_id": r.get("id"),
                "reason": f"第 {r.get('id')} 行 row_hash 与内容不一致（疑似被篡改）",
            }
        prev = stored_hash
    return {"ok": True, "rows": len(rows), "first_bad_id": None, "reason": None}
