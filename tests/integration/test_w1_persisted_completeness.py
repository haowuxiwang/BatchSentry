"""W1：已落库 LLM completeness 折叠的 DB 级验收（不只测纯函数）。

r15 的真实病根是 `llm_page` 行在 Stage 2 已落库、Stage 3 内存路径看不见；
纯函数测试不能证明 SQL 执行真的删了该删的、留了该留的。
"""
from __future__ import annotations

import json

import pytest


async def _job(db, job_id: str = "w1job", total_pages: int = 51):
    await db.execute(
        "INSERT INTO jobs (id, filename, status, pdf_path, total_pages) "
        "VALUES (?, 'x.pdf', 'review', 'x.pdf', ?)",
        (job_id, total_pages),
    )
    await db.commit()


async def _finding(db, job_id: str, page: int, desc: str, *,
                   source: str = "llm_page", status: str = "pending",
                   ftype: str = "completeness") -> int:
    await db.execute(
        "INSERT INTO findings (job_id, page, type, severity, description, "
        "source, status) VALUES (?, ?, ?, 'warning', ?, ?, ?)",
        (job_id, page, ftype, desc, source, status),
    )
    await db.commit()
    cur = await db.execute("SELECT last_insert_rowid() AS id")
    return int((await cur.fetchone())["id"])


@pytest.mark.asyncio
async def test_persisted_llm_completeness_collapsed(test_db):
    from core.pipeline.stage3_persisted import _collapse_persisted_completeness

    await _job(test_db)
    ids = []
    for p in range(1, 10):
        ids.append(await _finding(test_db, "w1job", p, "复核者签名栏为空。"))
    for i in range(4):
        # 同页多条必须描述不同：schema 有 (job,source,page,type,description)
        # 唯一索引，真实 LLM 行也不会逐字相同。
        ids.append(await _finding(
            test_db, "w1job", 45, f"缺少年份信息（第{i + 1}处）。"
        ))
    rule_id = await _finding(
        test_db, "w1job", 10, "step_no=1 time=空", source="rule"
    )
    confirmed_id = await _finding(
        test_db, "w1job", 11, "复核者签名栏为空。", status="confirmed"
    )

    plan = await _collapse_persisted_completeness(
        test_db, "w1job", total_pages=51
    )
    assert len(plan["update"]) == 2
    assert len(plan["delete_ids"]) == 11

    cur = await test_db.execute(
        "SELECT id, page, description, aggregate_meta FROM findings "
        "WHERE job_id = 'w1job' AND aggregate_meta IS NOT NULL "
        "ORDER BY page"
    )
    summaries = [dict(r) for r in await cur.fetchall()]
    assert len(summaries) == 2
    metas = [json.loads(s["aggregate_meta"]) for s in summaries]
    assert {m["family"] for m in metas} == {"reviewer", "missing_year"}
    reviewer = next(m for m in metas if m["family"] == "reviewer")
    assert reviewer["count"] == 9
    assert reviewer["pages"] == list(range(1, 10))

    # 规则行与已裁决行必须原样保留（边界：只动 pending 的 LLM 行）。
    cur = await test_db.execute(
        "SELECT status FROM findings WHERE id = ?", (rule_id,)
    )
    assert (await cur.fetchone())["status"] == "pending"
    cur = await test_db.execute(
        "SELECT status FROM findings WHERE id = ?", (confirmed_id,)
    )
    assert (await cur.fetchone())["status"] == "confirmed"

    cur = await test_db.execute(
        "SELECT action FROM audit_log WHERE job_id = 'w1job' "
        "AND action = 'completeness_aggregated'"
    )
    assert await cur.fetchone() is not None


@pytest.mark.asyncio
async def test_noop_when_nothing_eligible(test_db):
    from core.pipeline.stage3_persisted import _collapse_persisted_completeness

    await _job(test_db, "w1noop", total_pages=5)
    await _finding(test_db, "w1noop", 1, "盐酸调节后pH记录数据为空。")
    plan = await _collapse_persisted_completeness(
        test_db, "w1noop", total_pages=5
    )
    assert plan == {"update": {}, "delete_ids": [], "groups": {}}
