"""api.report 覆盖补齐 — 缓存淘汰、覆盖缺口、豁免章节、审计兜底。

只补真实分支，每个用例断言一个可观察结果（报告文本 / 缓存 key 变化 / 不抛异常）。
"""
import json
import logging
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

import api.report as report_mod


async def _seed_job(db, job_id="r-job", *, status="review", total_pages=1,
                    error_message=None, failed_pages=None):
    await db.execute(
        "INSERT INTO jobs (id, filename, status, total_pages, error_message, failed_pages) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (job_id, "batch.pdf", status, total_pages, error_message, failed_pages),
    )
    await db.commit()


async def _seed_page(db, job_id="r-job", page=1, ocr_diagnostics=None,
                     structured_json=None):
    await db.execute(
        "INSERT INTO page_cache (job_id, page, raw_html, ocr_diagnostics, structured_json) "
        "VALUES (?, ?, ?, ?, ?)",
        (job_id, page, "<p>text</p>", ocr_diagnostics, structured_json),
    )
    await db.commit()


@pytest.mark.asyncio
async def test_audit_export_swallows_db_failure(monkeypatch, caplog):
    """导出审计是附属动作：DB 不可用只记 warning，不得阻断导出（lines 46-47）。"""
    monkeypatch.setattr(
        report_mod, "get_db", AsyncMock(side_effect=RuntimeError("db down"))
    )
    with caplog.at_level(logging.WARNING, logger="api.report"):
        assert await report_mod._audit_report_export("job", "md", 10) is None
    assert "Failed to write report_export audit log" in caplog.text


@pytest.mark.asyncio
async def test_load_exemptions_skips_broken_json(test_db):
    """损坏的 ocr_diagnostics 跳过，合法豁免仍被解析（lines 65-66）。"""
    await _seed_job(test_db)
    await _seed_page(test_db, page=1, ocr_diagnostics="{not-json")
    await _seed_page(
        test_db,
        page=2,
        ocr_diagnostics=json.dumps(
            {"exemption": {"reason": "已核对原图", "created_at": "2026-01-01 10:00:00"},
             "reasons": ["表格线断裂"]}
        ),
    )
    exemptions = await report_mod._load_exemptions(test_db, "r-job")
    assert [e["page"] for e in exemptions] == [2]
    assert exemptions[0]["reason"] == "已核对原图"
    assert exemptions[0]["reasons"] == ["表格线断裂"]


@pytest.mark.asyncio
async def test_total_pages_falls_back_to_page_cache(test_db):
    """jobs.total_pages 为空时以 page_cache 行数为准（lines 107-110）。"""
    report_mod._report_cache.clear()
    await _seed_job(test_db, total_pages=None)
    await _seed_page(test_db, page=1)
    await _seed_page(test_db, page=2)
    md = await report_mod._generate_report_md_cached("r-job")
    assert "**总页数**: 2" in md
    report_mod._report_cache.clear()


@pytest.mark.asyncio
async def test_broken_structured_json_counts_as_unanalyzed(test_db):
    """非法 structured_json 归档为"未完成分析"（lines 137-139）。"""
    report_mod._report_cache.clear()
    await _seed_job(test_db, total_pages=2)
    await _seed_page(test_db, page=1, structured_json="{broken")
    await _seed_page(test_db, page=2, structured_json=None)
    md = await report_mod._generate_report_md_cached("r-job")
    assert "2 页未完成分析" in md
    assert "页面覆盖" in md
    report_mod._report_cache.clear()


@pytest.mark.asyncio
async def test_report_cache_fifo_eviction(test_db):
    """缓存超过 32 项时淘汰最早插入项，且新报告进入缓存（lines 207-210）。"""
    report_mod._report_cache.clear()
    await _seed_job(test_db)
    for i in range(report_mod._REPORT_CACHE_MAX):
        report_mod._report_cache[(f"stale-{i}", "digest")] = "old"
    oldest = next(iter(report_mod._report_cache))

    md = await report_mod._generate_report_md_cached("r-job")
    assert len(report_mod._report_cache) == report_mod._REPORT_CACHE_MAX
    assert oldest not in report_mod._report_cache
    assert any(key[0] == "r-job" for key in report_mod._report_cache)
    assert "GMP" in md
    report_mod._report_cache.clear()


@pytest.mark.asyncio
async def test_report_md_rejects_non_local(monkeypatch):
    monkeypatch.setattr("core.security.is_local_request", lambda req: False)
    with pytest.raises(HTTPException) as exc:
        await report_mod.download_report_md("r-job", request=object())
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_report_json_rejects_non_local(monkeypatch):
    monkeypatch.setattr("core.security.is_local_request", lambda req: False)
    with pytest.raises(HTTPException) as exc:
        await report_mod.download_report_json("r-job", request=object())
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_empty_findings_still_lists_exemptions(test_db):
    """零 findings ≠ 合规：豁免章节与原因必须出现在空报告里（lines 303-314, 472）。"""
    report_mod._report_cache.clear()
    await _seed_job(test_db, total_pages=1)
    await _seed_page(
        test_db,
        page=1,
        ocr_diagnostics=json.dumps(
            {"exemption": {"reason": "已核对原图", "created_at": "2026-01-01 10:00:00"},
             "reasons": ["低 DPI"]}
        ),
    )
    md = await report_mod._generate_report_md_cached("r-job")
    assert "OCR 完整性豁免（人工已核对原图）" in md
    assert "原始完整性原因: 低 DPI" in md
    assert "未发现问题。" in md
    report_mod._report_cache.clear()


@pytest.mark.asyncio
async def test_findings_with_gmp_basis_and_exemption_all_processed(test_db):
    """有 findings 时：法规依据、豁免章节、全部已裁决文案（lines 507, 517, 583）。"""
    report_mod._report_cache.clear()
    await _seed_job(test_db, total_pages=1)
    await _seed_page(
        test_db,
        page=1,
        ocr_diagnostics=json.dumps(
            {"exemption": {"reason": "已核对原图", "created_at": "2026-01-01 10:00:00"}}
        ),
    )
    await test_db.execute(
        "INSERT INTO findings (job_id, page, type, severity, description, status, gmp_basis) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("r-job", 1, "参数越界", "warning", "温度偏高", "confirmed", "GMP 2010 第 5 章"),
    )
    await test_db.commit()
    md = await report_mod._generate_report_md_cached("r-job")
    assert "法规依据: GMP 2010 第 5 章" in md
    assert "OCR 完整性豁免（人工已核对原图）" in md
    assert "✅ 所有 Findings 已处理完毕。" in md
    report_mod._report_cache.clear()


def test_job_field_handles_missing_dict_key():
    """dict 形态 job 缺列时返回 None，报告不因 KeyError 崩溃（lines 373-374）。"""
    assert report_mod._job_field({}, "error_message") is None
    md = report_mod._generate_markdown(
        {"id": "j1", "filename": "batch.pdf", "status": "review"}, [], 1
    )
    assert "失败原因" not in md
    assert "# GMP 批生产记录合规检查报告" in md


@pytest.mark.asyncio
async def test_report_renders_per_rule_precision(test_db):
    """v21 决策回流：报告必须把规则级精确率写出来（否则复核标签无法闭环）。"""
    report_mod._report_cache.clear()
    await _seed_job(test_db, total_pages=1)
    await _seed_page(test_db, page=1)
    rows = [
        ("R1a", "confirmed", "参数越界-a"),
        ("R1a", "rejected", "参数越界-b"),
        ("R2", "confirmed", "年份矛盾"),
    ]
    for rid, status, desc in rows:
        await test_db.execute(
            "INSERT INTO findings (job_id, page, type, severity, description, "
            "source, status, rule_id) VALUES ('r-job', 1, 'param_out_of_spec', "
            "'warning', ?, 'rule', ?, ?)",
            (desc, status, rid),
        )
    await test_db.commit()

    md = await report_mod._generate_report_md_cached("r-job")
    assert "### 按规则精确率（决策回流）" in md
    assert "`R1a`" in md
    assert "精确率 50.0%" in md
    assert "确认 1 / 驳回 1 / 修正 0" in md
    report_mod._report_cache.clear()
