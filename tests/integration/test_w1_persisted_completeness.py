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
    # 展示族：reviewer 归入 signature，missing_year 归入 date。
    assert {m["family"] for m in metas} == {"signature", "date"}
    signature = next(m for m in metas if m["family"] == "signature")
    assert signature["count"] == 9
    assert signature["pages"] == list(range(1, 10))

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


@pytest.mark.asyncio
async def test_persisted_blank_form_absence_folded(test_db):
    """空白模板页的 LLM「缺失」结论在库上折叠（P0，2026-11-24）。"""
    from core.pipeline.stage3_persisted import _collapse_persisted_blank_form

    await _job(test_db, "bfjob", total_pages=10)
    absent_a = await _finding(test_db, "bfjob", 5, "未识别到操作人签名。")
    absent_b = await _finding(test_db, "bfjob", 5, "记录数据栏为空。")
    other_page = await _finding(test_db, "bfjob", 9, "未识别到复核人签名。")
    keep_type = await _finding(
        test_db, "bfjob", 5, "批号不一致。", ftype="batch_inconsistency")
    confirmed = await _finding(
        test_db, "bfjob", 5, "未识别到时间。", status="confirmed")
    # 已聚合的行（aggregate_meta 非空）跨页，不得删。
    await test_db.execute(
        "INSERT INTO findings (job_id, page, type, severity, description, "
        "source, status, aggregate_meta) VALUES "
        "('bfjob', 5, 'completeness', 'info', "
        "'未识别到签名（已聚合）。', 'llm_page', 'pending', '{}')"
    )
    await test_db.commit()

    result = await _collapse_persisted_blank_form(test_db, "bfjob", [5])

    assert result["deleted"] == 2
    cur = await test_db.execute(
        "SELECT id FROM findings WHERE job_id = 'bfjob'")
    remaining = {r["id"] for r in await cur.fetchall()}
    assert absent_a not in remaining and absent_b not in remaining
    assert {other_page, keep_type, confirmed} <= remaining
    assert len(remaining) == 4  # 3 条保留 + 1 条已聚合

    cur = await test_db.execute(
        "SELECT detail FROM audit_log WHERE job_id = 'bfjob' "
        "AND action = 'blank_form_absence_folded'")
    row = await cur.fetchone()
    assert row is not None and "deleted=2" in row["detail"]


@pytest.mark.asyncio
async def test_persisted_blank_form_noop(test_db):
    from core.pipeline.stage3_persisted import _collapse_persisted_blank_form

    await _job(test_db, "bfnoop", total_pages=5)
    keep = await _finding(test_db, "bfnoop", 5, "批号不一致。",
                          ftype="batch_inconsistency")
    assert await _collapse_persisted_blank_form(test_db, "bfnoop", []) \
        == {"deleted": 0}
    assert await _collapse_persisted_blank_form(test_db, "bfnoop", [5]) \
        == {"deleted": 0}
    cur = await test_db.execute(
        "SELECT COUNT(*) AS n FROM findings WHERE job_id = 'bfnoop'")
    assert (await cur.fetchone())["n"] == 1
    assert keep  # 保留行存在（上面 COUNT 已断言）
