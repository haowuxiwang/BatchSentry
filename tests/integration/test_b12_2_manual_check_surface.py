"""B12-2 读侧表面：SSR / AJAX / 报告三条出口同一分流。

为什么单写一组：分流判据（`core.finding_quality.split_manual_check`）已由单测
钉住，但**每个出口**都可能各写一套过滤 —— SSR 把"未识别到"摆回主清单、
AJAX 不返回标志、报告把附录漏掉。这里用真实 DB + ASGI 客户端跑三条出口，
并验证条数守恒（主清单 + 核对集 = 全部条数，防"假删"）。
"""
from __future__ import annotations

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from core.finding_quality import EVIDENCE_STRENGTH_ABSENT, EVIDENCE_STRENGTH_UNREADABLE

JOB = "b122-job"
ABSENT_DESC = "第1页 工序1 有 1 处复核人签名栏为空（同页另有已签署的复核人，属逐行核对）"
UNREADABLE_DESC = "第1页 工序1 放罐 已记录操作时间但未识别到复核人签名（如原页已签，属 OCR 漏识别）"


@pytest_asyncio.fixture
async def b122_client(test_db):
    from config import config as _cfg
    from pathlib import Path

    output_dir = Path(_cfg["app"].output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    await test_db.execute(
        "INSERT INTO jobs (id, filename, pdf_path, status, total_pages) "
        "VALUES (?, ?, ?, ?, ?)",
        (JOB, "b.pdf", str(output_dir / "b.pdf"), "review", 1),
    )
    rows = [
        (1, "completeness", "warning", ABSENT_DESC, EVIDENCE_STRENGTH_ABSENT, "step_no=1 reviewer_blank=1"),
        (1, "completeness", "warning", UNREADABLE_DESC, EVIDENCE_STRENGTH_UNREADABLE,
         "step_no=1 reviewer=空"),
    ]
    for page, ftype, sev, desc, strength, ocr in rows:
        await test_db.execute(
            "INSERT INTO findings (job_id, page, type, severity, source, "
            "description, ocr_text, evidence_strength, status) "
            "VALUES (?, ?, ?, ?, 'rule', ?, ?, ?, 'pending')",
            (JOB, page, ftype, sev, desc, ocr, strength),
        )
    await test_db.commit()

    from main import app
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://localhost:8000"
    ) as c:
        yield c


class TestReviewSurfaceSplit:
    @pytest.mark.asyncio
    async def test_ajax_flags_and_counts(self, b122_client):
        r = await b122_client.get(f"/api/jobs/{JOB}/findings")
        assert r.status_code == 200
        d = r.json()
        assert d["manual_check_count"] == 1
        by_desc = {f["description"]: f["needs_manual_check"] for f in d["findings"]}
        assert by_desc[UNREADABLE_DESC] is True
        assert by_desc[ABSENT_DESC] is False
        # 条数守恒：分流不删除任何条目
        assert len(d["findings"]) == 2

    @pytest.mark.asyncio
    async def test_ssr_main_list_excludes_unreadable_but_keeps_it_in_details(
        self, b122_client,
    ):
        r = await b122_client.get(f"/jobs/{JOB}/review")
        assert r.status_code == 200
        html = r.text
        marker = html.index('id="manual-check-list"')
        main_part, manual_part = html[:marker], html[marker:]
        # 描述经 `render_page_links` 过滤器渲染（标点可能被转义）⇒ 用无标点片段
        assert "复核人签名栏为空" in main_part
        assert "未识别到复核人签名" not in main_part
        assert "未识别到复核人签名" in manual_part

    @pytest.mark.asyncio
    async def test_report_appendix_keeps_unreadable(self, b122_client):
        r = await b122_client.get(f"/api/jobs/{JOB}/report.md")
        assert r.status_code == 200
        text = r.text
        main_part, _, appendix = text.partition("## 需人工核对")
        assert "复核人签名栏为空" in main_part
        assert "未识别到复核人签名" not in main_part
        assert "未识别到复核人签名" in appendix
