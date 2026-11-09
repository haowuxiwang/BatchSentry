"""API 集成测试 — jobs 路由未覆盖的端点补全。

补全 test_api_jobs.py / test_api_jobs_upload.py 未覆盖的代码路径：
- GET /api/jobs/{id}                       (job 状态详情)
- GET /api/jobs/{id}/pages/{page}          (page_confidence / parse_error 分支)
- GET /api/jobs/{id}/findings              (page=None 全量分支)
- POST /api/jobs/{id}/unarchive            (取消归档)
- DELETE /api/jobs/{id}?keep_pdf=true      (保留 PDF 分支)
- DELETE /api/jobs/{id}?keep_pdf=false      (删除 PDF 分支)
- POST /api/jobs 上传 - 文件名路径穿越    (Path 安全检查)
- GET /api/jobs/stats/overview - PDF 输出目录计数
"""
import json

import pytest
import pytest_asyncio
from pathlib import Path
from httpx import AsyncClient, ASGITransport
from unittest.mock import MagicMock, patch


@pytest_asyncio.fixture
async def client(test_db):
    """基于 ASGITransport 的 API 客户端（依赖 test_db 隔离数据库）。"""
    from main import app
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://localhost:8000"
    ) as c:
        yield c


@pytest_asyncio.fixture
async def client_with_job(test_db, tmp_path):
    """插入带真实 PDF 文件的 job（用于 delete + keep_pdf=false 测试）。

    PDF 必须放在 config.output_dir 下，否则 delete_job 的路径校验会拒绝删除。
    """
    import fitz
    from config import config as _cfg

    # output_dir 已被 test_db fixture 设为 tmp_path/output
    output_dir = Path(_cfg["app"].output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    job_dir = output_dir / "coverage-job"
    job_dir.mkdir(parents=True, exist_ok=True)

    doc = fitz.open()
    doc.new_page().insert_text((50, 50), "Test content")
    pdf_path = job_dir / "test.pdf"
    doc.save(str(pdf_path))
    doc.close()

    await test_db.execute(
        "INSERT INTO jobs (id, filename, pdf_path, status, total_pages) "
        "VALUES (?, ?, ?, ?, ?)",
        ("coverage-job", "test.pdf", str(pdf_path), "review", 3),
    )
    # 插入 page_cache + findings（覆盖 stats 计数）
    await test_db.execute(
        "INSERT INTO page_cache (job_id, page, raw_html, structured_json) "
        "VALUES (?, ?, ?, ?)",
        (
            "coverage-job",
            1,
            "<p>page 1 text</p>",
            '{"steps":[{"step_no":1,"measurements":[{"values":{"A":"1.0"}}]}],"overall_confidence":"high"}',
        ),
    )
    await test_db.execute(
        "INSERT INTO findings (job_id, page, type, severity, source, description, status) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("coverage-job", 1, "参数越界", "critical", "rule", "test", "pending"),
    )
    await test_db.commit()

    from main import app
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://localhost:8000"
    ) as c:
        yield c, str(pdf_path)


class TestGetJobStatus:
    """GET /api/jobs/{id} — job 状态详情端点。"""

    @pytest.mark.asyncio
    async def test_get_status_returns_200(self, client_with_job):
        c, _ = client_with_job
        r = await c.get("/api/jobs/coverage-job")
        assert r.status_code == 200
        data = r.json()
        assert data["id"] == "coverage-job"
        assert data["filename"] == "test.pdf"
        assert data["status"] == "review"
        assert data["total_pages"] == 3
        # 验证所有字段都存在
        for field in (
            "pages_ocr_done",
            "pages_analyzed",
            "total_findings",
            "review_findings",
            "created_at",
            "finished_at",
            "error_message",
            "stage1_ms",
            "stage2_ms",
            "stage3_ms",
            "failed_pages",
            "ocr_progress",
            "page_finding_counts",
            "phase",
        ):
            assert field in data, f"missing field: {field}"

    @pytest.mark.asyncio
    async def test_get_status_failed_pages_is_a_json_array(self, client, test_db):
        """#132 — `GET /api/jobs/{id}` 的 failed_pages 必须是 JSON **数组**。

        上面那条用例只断言字段**存在**（`field in data`），而字符串 `"[2, 1]"`
        同样"存在" —— 所以缺陷能在它眼皮底下长期存活。这里断言**类型**：
        该列是 SQLite TEXT，接口曾原样透传，于是响应里是 `"[2, 1]"`；
        前端按 `Array.isArray()` 取用 ⇒ 静默退化为 `[]` ⇒ 任务列表**永远
        不显示**失败页与页码，而复核页（SSR 自行 json.loads）却显示正常。
        同一字段两张页面行为不一致，用户只会读成"这次没有失败页"。

        修复前此断言必红（`isinstance(got, str)` 为真）。
        """
        await test_db.execute(
            "INSERT INTO jobs (id, filename, pdf_path, status, total_pages, failed_pages) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            ("fp-type-job", "t.pdf", "/tmp/t.pdf", "partial_review", 3, "[2, 1]"),
        )
        await test_db.commit()

        r = await client.get("/api/jobs/fp-type-job")
        assert r.status_code == 200
        got = r.json()["failed_pages"]
        assert got == [2, 1], f"failed_pages 应为 list，实得 {got!r}"
        assert not isinstance(got, str), (
            "failed_pages 被原样透传为字符串 —— 前端 Array.isArray 会静默丢弃（#132）"
        )

    @pytest.mark.asyncio
    async def test_get_status_ocr_backend_display(self, client_with_job, test_db):
        """Todo 7: ocr_backend_used → 中文显示名（zh_map 单一来源）。"""
        await test_db.execute(
            "UPDATE jobs SET ocr_backend_used = ? WHERE id = ?",
            ("mineru", "coverage-job"),
        )
        await test_db.commit()
        c, _ = client_with_job
        data = (await c.get("/api/jobs/coverage-job")).json()
        assert data["ocr_backend_used"] == "mineru"
        assert data["ocr_backend_display"] == "MinerU"
        # cached（重试复用 OCR 缓存）也有中文名
        await test_db.execute(
            "UPDATE jobs SET ocr_backend_used = ? WHERE id = ?",
            ("cached", "coverage-job"),
        )
        await test_db.commit()
        data = (await c.get("/api/jobs/coverage-job")).json()
        assert data["ocr_backend_display"] == "缓存复用"

    @pytest.mark.asyncio
    async def test_get_status_ocr_progress_parsed(self, client_with_job, test_db):
        """jobs.ocr_progress JSON 字符串应解析为 {done, total} dict。"""
        await test_db.execute(
            "UPDATE jobs SET ocr_progress = ? WHERE id = ?",
            ('{"done": 12, "total": 51}', "coverage-job"),
        )
        await test_db.commit()
        c, _ = client_with_job
        data = (await c.get("/api/jobs/coverage-job")).json()
        assert data["ocr_progress"] == {"done": 12, "total": 51}

    @pytest.mark.asyncio
    async def test_get_status_ocr_progress_none(self, client_with_job):
        """未设置 ocr_progress 时返回空 dict（前端回退到 pages_ocr_done）。"""
        c, _ = client_with_job
        data = (await c.get("/api/jobs/coverage-job")).json()
        assert data["ocr_progress"] == {}

    @pytest.mark.asyncio
    async def test_get_status_reports_ocr_backend_used(self, client_with_job, test_db):
        """双 OCR 审计：快照应包含实际使用的 OCR 后端（未设置时为 None）。"""
        c, _ = client_with_job
        data = (await c.get("/api/jobs/coverage-job")).json()
        assert data["ocr_backend_used"] is None

        await test_db.execute(
            "UPDATE jobs SET ocr_backend_used = ? WHERE id = ?",
            ("paddle", "coverage-job"),
        )
        await test_db.commit()
        data = (await c.get("/api/jobs/coverage-job")).json()
        assert data["ocr_backend_used"] == "paddle"

    @pytest.mark.asyncio
    async def test_get_status_page_finding_counts(self, client_with_job):
        """page_finding_counts 应按 (page, severity) 聚合统计。

        注：JSON 序列化后 int key 变为字符串（如 "1"），前端 JS 对象访问
        counts[1] 会自动转字符串，无碍；此处按序列化后的 key 断言。
        """
        c, _ = client_with_job
        data = (await c.get("/api/jobs/coverage-job")).json()
        pfc = data["page_finding_counts"]
        # client_with_job 预置了 1 条 critical finding（第 1 页，见 fixture）
        assert pfc.get("1", {}).get("critical", 0) >= 1
        assert pfc.get("1", {}).get("total", 0) >= 1

    @pytest.mark.asyncio
    async def test_get_status_nonexistent_returns_404(self, client):
        r = await client.get("/api/jobs/does-not-exist")
        assert r.status_code == 404

    @pytest.mark.asyncio
    async def test_get_status_counts_correct(self, client_with_job):
        """pages_ocr_done / pages_analyzed / total_findings 计数应反映 DB。"""
        c, _ = client_with_job
        data = (await c.get("/api/jobs/coverage-job")).json()
        assert data["pages_ocr_done"] == 1
        assert data["pages_analyzed"] == 1
        assert data["total_findings"] == 1
        assert data["review_findings"] == 1  # status=pending

    @pytest.mark.asyncio
    async def test_pages_analyzed_excludes_parse_error_pages(self, client_with_job, test_db):
        """#131：`_parse_error` 失败页不得计入 pages_analyzed。

        失败页也会写入 structured_json（含 `_parse_error` 标记）。若按
        `structured_json IS NOT NULL` 直接计数，终态 error 的原因文本
        "0 页产出可用结果" 会与同一份响应里的 pages_analyzed>0 自相矛盾
        —— 复现自产物级验收：failed_pages=[1,2] 同时 pages_analyzed=1。
        """
        c, _ = client_with_job
        # 追加一页"跑过 OCR 但分析失败"的页（现状 fixture 只有 1 页成功）
        await test_db.execute(
            "INSERT INTO page_cache (job_id, page, raw_html, structured_json) "
            "VALUES (?, ?, ?, ?)",
            ("coverage-job", 2, "<p>page 2</p>",
             '{"_parse_error": true, "_error": "LLM 调用失败（配置级）"}'),
        )
        await test_db.commit()

        data = (await c.get("/api/jobs/coverage-job")).json()
        assert data["pages_ocr_done"] == 2, "两页都跑过 OCR"
        assert data["pages_analyzed"] == 1, "只有 1 页产出可用结果"

        # SSE 侧入口必须同口径（两者共用 _count_analyzed_pages）
        from api.jobs import _get_job_progress

        prog = await _get_job_progress(test_db, "coverage-job")
        assert prog["pages_analyzed"] == 1, "SSE 进度与状态端点口径必须一致"


class TestGetPageData:
    """GET /api/jobs/{id}/pages/{page} — 单页数据。

    此路由由 api/review.py 的 get_page 端点处理（review_router 先注册），
    返回 {job_id, page, raw_html, structured}。jobs.py 的同路径死端点已删除。
    """

    @pytest.mark.asyncio
    async def test_get_page_with_structured_json(self, client_with_job):
        """有 structured_json 的页应返回 structured 字段。"""
        c, _ = client_with_job
        r = await c.get("/api/jobs/coverage-job/pages/1")
        assert r.status_code == 200
        data = r.json()
        assert data["page"] == 1
        assert "raw_html" in data
        assert data["structured"] is not None
        assert "overall_confidence" in data["structured"]

    @pytest.mark.asyncio
    async def test_get_page_with_parse_error(self, client_with_job, test_db):
        """structured_json 包含 _parse_error 时应被解析并返回。"""
        await test_db.execute(
            "UPDATE page_cache SET structured_json = ? "
            "WHERE job_id = ? AND page = ?",
            ('{"_parse_error": true, "overall_confidence": "low"}',
             "coverage-job", 1),
        )
        await test_db.commit()
        c, _ = client_with_job
        r = await c.get("/api/jobs/coverage-job/pages/1")
        assert r.status_code == 200
        data = r.json()
        assert data["structured"]["_parse_error"] is True
        assert data["structured"]["overall_confidence"] == "low"

    @pytest.mark.asyncio
    async def test_get_page_nonexistent_returns_404(self, client_with_job):
        c, _ = client_with_job
        r = await c.get("/api/jobs/coverage-job/pages/999")
        assert r.status_code == 404


class TestGetPageFindingsAll:
    """GET /api/jobs/{id}/findings — page=None 全量查询分支。"""

    @pytest.mark.asyncio
    async def test_findings_all_pages_includes_page_filter(self, client_with_job):
        """无 page 参数时应返回所有 findings。"""
        c, _ = client_with_job
        r = await c.get("/api/jobs/coverage-job/findings")
        assert r.status_code == 200
        data = r.json()
        assert data["count"] == 1
        assert data["findings"][0]["type"] == "参数越界"

    @pytest.mark.asyncio
    async def test_findings_with_explicit_page(self, client_with_job):
        """带 page=1 应只返回该页 findings。"""
        c, _ = client_with_job
        r = await c.get("/api/jobs/coverage-job/findings?page=1")
        assert r.status_code == 200
        data = r.json()
        assert data["count"] == 1


class TestUnarchive:
    """POST /api/jobs/{id}/unarchive — 取消归档。"""

    @pytest.mark.asyncio
    async def test_unarchive_archived_job(self, client, test_db):
        """archived → review 合法转换。"""
        await test_db.execute(
            "INSERT INTO jobs (id, filename, pdf_path, status) "
            "VALUES (?, ?, ?, ?)",
            ("archived-job", "a.pdf", "/tmp/a.pdf", "archived"),
        )
        await test_db.commit()

        r = await client.post("/api/jobs/archived-job/unarchive")
        assert r.status_code == 200
        assert r.json()["status"] == "review"

    @pytest.mark.asyncio
    async def test_unarchive_non_archived_returns_400(self, client, test_db):
        """review → review 非法（不能从 review unarchive）。"""
        await test_db.execute(
            "INSERT INTO jobs (id, filename, pdf_path, status) "
            "VALUES (?, ?, ?, ?)",
            ("active-job", "a.pdf", "/tmp/a.pdf", "review"),
        )
        await test_db.commit()

        r = await client.post("/api/jobs/active-job/unarchive")
        assert r.status_code == 400

    @pytest.mark.asyncio
    async def test_unarchive_when_pdf_missing_still_succeeds(self, client, test_db):
        """对抗审查(cr-3): PDF 已被删除的归档 job 也应能恢复（数据库记录
        仍在，仅提示 PDF 文件缺失，不阻断 unarchive）。"""
        await test_db.execute(
            "INSERT INTO jobs (id, filename, pdf_path, status) "
            "VALUES (?, ?, ?, ?)",
            ("ghost-job", "ghost.pdf", "/tmp/does-not-exist.pdf", "archived"),
        )
        await test_db.commit()

        r = await client.post("/api/jobs/ghost-job/unarchive")
        assert r.status_code == 200
        assert r.json()["status"] == "review"
        assert r.json()["pdf_missing"] is True


class TestDeleteJobKeepPdfBranches:
    """DELETE /api/jobs/{id}?keep_pdf=true|false — 两个分支。"""

    @pytest.mark.asyncio
    async def test_delete_with_keep_pdf_true(self, client_with_job):
        """keep_pdf=true 应保留 PDF 文件。"""
        c, pdf_path = client_with_job
        r = await c.delete("/api/jobs/coverage-job?keep_pdf=true")
        assert r.status_code == 200
        assert r.json()["deleted"] is True
        assert r.json()["keep_pdf"] is True
        # 文件应仍然存在
        from pathlib import Path
        assert Path(pdf_path).exists()

    @pytest.mark.asyncio
    async def test_delete_with_keep_pdf_false_removes_file(self, client_with_job):
        """keep_pdf=false 应删除整个 job 目录。"""
        c, pdf_path = client_with_job
        r = await c.delete("/api/jobs/coverage-job?keep_pdf=false")
        assert r.status_code == 200
        assert r.json()["keep_pdf"] is False
        # PDF 文件应被删除
        from pathlib import Path
        assert not Path(pdf_path).exists()

    @pytest.mark.asyncio
    async def test_delete_after_page_render_releases_fitz_lock(self, client_with_job):
        """渲染过的页面（fitz 句柄缓存）不阻塞 delete 的文件清理。

        回归：Windows 上 _pdf_doc_cache 未 close 的句柄锁住 PDF，
        rmtree 抛 WinError 32 → job 删除后 output 目录残留（E2E 实测）。
        delete_job 应先 _invalidate_pdf_doc 再删文件。
        """
        import api.jobs as jobs_mod

        c, pdf_path = client_with_job
        # 触发渲染缓存（fitz 打开 PDF 持有句柄）
        r = await c.get("/api/jobs/coverage-job/page/1")
        assert r.status_code == 200
        assert jobs_mod._pdf_doc_cache.get("coverage-job") is not None
        # 删除不应返回 warning（文件必须真正被删掉）
        r = await c.delete("/api/jobs/coverage-job")
        assert r.status_code == 200
        body = r.json()
        assert body["deleted"] is True
        assert "warning" not in body
        from pathlib import Path
        assert not Path(pdf_path).exists()
        # 缓存项已被失效移除
        assert "coverage-job" not in jobs_mod._pdf_doc_cache


class TestUploadSecurity:
    """POST /api/jobs — 文件名安全 + 大文件保护。"""

    @pytest.mark.asyncio
    async def test_upload_strips_path_traversal_in_filename(self, client, tmp_path):
        """Path(file.filename).name 应剥离路径分隔符。"""
        import fitz
        doc = fitz.open()
        doc.new_page().insert_text((50, 50), "Test")
        pdf_path = tmp_path / "safe.pdf"
        doc.save(str(pdf_path))
        doc.close()

        with patch("api.jobs.launch_pipeline") as mock_launch:
            mock_launch.return_value = MagicMock()
            with open(pdf_path, "rb") as f:
                # 攻击者尝试写入上级目录
                r = await client.post(
                    "/api/jobs",
                    files={"file": ("../../etc/evil.pdf", f, "application/pdf")},
                )
        assert r.status_code == 200
        # 文件名应被清洗为 basename
        assert r.json()["filename"] == "evil.pdf"

    @pytest.mark.asyncio
    async def test_upload_rejects_oversized_pdf(self, test_db):
        """超过 200MB 限制应返回 400。

        流式检查设计：create_job 逐块读 + 累计 total_bytes，超过 _MAX_PDF_BYTES
        即拒绝。测试应验证"累计超限"逻辑而非真分配 210MB 内存。
        """
        from fastapi import HTTPException
        from api.jobs import create_job, _MAX_PDF_BYTES

        class _StubUpload:
            """模拟 UploadFile，read 第一次返回超大 chunk 触发超限检查。"""
            filename = "huge.pdf"

            async def read(self, size: int = -1) -> bytes:
                # 返回一个略大于 _MAX_PDF_BYTES 的 chunk，单次 read 即超限
                return b"%PDF-1.4" + b"0" * (_MAX_PDF_BYTES + 1)

            async def close(self):
                pass

        with patch("api.jobs.launch_pipeline"):
            with pytest.raises(HTTPException) as exc:
                await create_job(file=_StubUpload())
        assert exc.value.status_code == 400
        assert "200" in str(exc.value.detail) or "too large" in str(exc.value.detail).lower()


class TestStatsOverviewEdgeCases:
    """GET /api/jobs/stats/overview — 输出目录 / 数据库路径分支。"""

    @pytest.mark.asyncio
    async def test_stats_with_pdfs_in_output_dir(self, client, test_db, tmp_path):
        """output_dir 含 PDF 文件时 pdf_storage.count 和 size_mb 应反映。"""
        from config import config as _cfg
        from pathlib import Path

        # 在临时 output_dir 中创建 PDF 文件
        out_dir = Path(_cfg["app"].output_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        fake_pdf = out_dir / "job-1" / "doc.pdf"
        fake_pdf.parent.mkdir(parents=True, exist_ok=True)
        fake_pdf.write_bytes(b"%PDF-1.4 fake content")

        r = await client.get("/api/jobs/stats/overview")
        assert r.status_code == 200
        data = r.json()
        assert data["pdf_storage"]["count"] >= 1
        assert data["pdf_storage"]["size_mb"] >= 0


class TestJobsModuleDirectFunctions:
    """直接调用 api/review.py 的 get_page — 单页数据唯一端点。

    jobs.py 的 get_page_data 死端点（路径冲突被 review_router 屏蔽）已
    合并删除；此处直接调用 review.get_page 覆盖其 JSON 容错分支。
    """

    @pytest.mark.asyncio
    async def test_get_page_direct_call(self, test_db):
        """直接调用 get_page — structured 返回完整 JSON。"""
        await test_db.execute(
            "INSERT INTO jobs (id, filename, pdf_path, status, total_pages) "
            "VALUES (?, ?, ?, ?, ?)",
            ("direct-job", "t.pdf", "/tmp/t.pdf", "review", 1),
        )
        await test_db.execute(
            "INSERT INTO page_cache (job_id, page, raw_html, structured_json) "
            "VALUES (?, ?, ?, ?)",
            (
                "direct-job",
                1,
                "<p>html</p>",
                '{"overall_confidence":"high","_parse_error":false}',
            ),
        )
        await test_db.commit()

        from api.review_pages import get_page
        result = await get_page("direct-job", 1)
        assert result["page"] == 1
        assert result["raw_html"] == "<p>html</p>"
        assert result["structured"]["overall_confidence"] == "high"
        assert result["structured"]["_parse_error"] is False

    @pytest.mark.asyncio
    async def test_get_page_with_parse_error(self, test_db):
        """structured_json 含 _parse_error=true 时应反映。"""
        await test_db.execute(
            "INSERT INTO jobs (id, filename, pdf_path, status) "
            "VALUES (?, ?, ?, ?)",
            ("direct-job-2", "t.pdf", "/tmp/t.pdf", "review"),
        )
        await test_db.execute(
            "INSERT INTO page_cache (job_id, page, raw_html, structured_json) "
            "VALUES (?, ?, ?, ?)",
            (
                "direct-job-2",
                1,
                "<p>html</p>",
                '{"overall_confidence":"low","_parse_error":true}',
            ),
        )
        await test_db.commit()

        from api.review_pages import get_page
        result = await get_page("direct-job-2", 1)
        assert result["structured"]["_parse_error"] is True
        assert result["structured"]["overall_confidence"] == "low"

    @pytest.mark.asyncio
    async def test_get_page_invalid_json(self, test_db):
        """structured_json 为非法 JSON 时 structured 应降级为 None。"""
        await test_db.execute(
            "INSERT INTO jobs (id, filename, pdf_path, status) "
            "VALUES (?, ?, ?, ?)",
            ("direct-job-3", "t.pdf", "/tmp/t.pdf", "review"),
        )
        await test_db.execute(
            "INSERT INTO page_cache (job_id, page, raw_html, structured_json) "
            "VALUES (?, ?, ?, ?)",
            ("direct-job-3", 1, "<p>html</p>", "not-valid-json{"),
        )
        await test_db.commit()

        from api.review_pages import get_page
        result = await get_page("direct-job-3", 1)
        # 非法 JSON 应被 try/except 捕获，structured 为 None（前端回退空对象）
        assert result["structured"] is None

    @pytest.mark.asyncio
    async def test_get_page_nonexistent_returns_404(self, test_db):
        """page 不存在应抛 HTTPException 404。"""
        from fastapi import HTTPException
        from api.review_pages import get_page

        with pytest.raises(HTTPException) as exc_info:
            await get_page("no-such-job", 1)
        assert exc_info.value.status_code == 404

    @pytest.mark.asyncio
    async def test_get_page_null_structured_json(self, test_db):
        """structured_json 为 NULL 时 structured 应为 None。"""
        await test_db.execute(
            "INSERT INTO jobs (id, filename, pdf_path, status) "
            "VALUES (?, ?, ?, ?)",
            ("direct-job-4", "t.pdf", "/tmp/t.pdf", "review"),
        )
        await test_db.execute(
            "INSERT INTO page_cache (job_id, page, raw_html) "
            "VALUES (?, ?, ?)",
            ("direct-job-4", 1, "<p>html only</p>"),
        )
        await test_db.commit()

        from api.review_pages import get_page
        result = await get_page("direct-job-4", 1)
        assert result["structured"] is None


class TestConcurrencyGuard:
    """POST /api/jobs — 并发上限保护（lines 46-49，409 路径）。"""

    @pytest.mark.asyncio
    async def test_upload_rejected_when_concurrent_limit_reached(self, client, test_db, tmp_path):
        """active job 数 >= 上限时应返回 409。"""
        import fitz
        # 插入 1 个 active job（pending 属于 _ACTIVE_STATUSES）
        await test_db.execute(
            "INSERT INTO jobs (id, filename, pdf_path, status) VALUES (?, ?, ?, ?)",
            ("active-job", "a.pdf", "/tmp/a.pdf", "pending"),
        )
        await test_db.commit()

        doc = fitz.open()
        doc.new_page().insert_text((50, 50), "Test")
        pdf_path = tmp_path / "new.pdf"
        doc.save(str(pdf_path))
        doc.close()

        # 将上限降到 1 → 已有 1 个 active job → 新上传被拒
        with patch("api.jobs._MAX_CONCURRENT_JOBS", 1), \
                patch("api.jobs.launch_pipeline"):
            with open(pdf_path, "rb") as f:
                r = await client.post(
                    "/api/jobs",
                    files={"file": ("new.pdf", f, "application/pdf")},
                )
        assert r.status_code == 409
        assert "上限" in r.text or "409" in r.text


class TestUploadFilenameFallback:
    """POST /api/jobs — 文件名清洗回退（line 63，safe_name 为空时回退到 {job_id}.pdf）。"""

    @pytest.mark.asyncio
    async def test_filename_fallback_when_path_name_empty(self, test_db, tmp_path):
        """当 Path(filename).name 为空时，回退到 {job_id}.pdf。

        通过 fake_path 让 Path("evil.pdf").name 返回空串，触发 line 62-63 的回退分支。
        该分支在正常 pathlib 语义下结合 .pdf 后缀检查属防御性代码，这里通过
        构造 stub 显式触达。
        """
        import fitz
        from pathlib import Path as RealPath
        from api.jobs import create_job

        doc = fitz.open()
        doc.new_page().insert_text((50, 50), "Test")
        src = tmp_path / "src.pdf"
        doc.save(str(src))
        doc.close()
        data = src.read_bytes()

        class _StubUpload:
            filename = "evil.pdf"  # 通过 .pdf 后缀检查

            def __init__(self, d):
                self._d = d
                self._p = 0

            async def read(self, n):
                if self._p >= len(self._d):
                    return b""
                chunk = self._d[self._p:self._p + n]
                self._p += len(chunk)
                return chunk

        # 构造 fake Path：对 "evil.pdf" 返回 name 为空的 mock，其余走真实 Path
        def fake_path(arg):
            p = RealPath(arg)
            if arg == "evil.pdf":
                m = MagicMock(spec=p)
                m.name = ""  # 触发 `not safe_name` 回退
                return m
            return p

        with patch("api.jobs.Path", fake_path), patch("api.jobs.launch_pipeline"):
            result = await create_job(file=_StubUpload(data))
        # 回退后的 filename 应为 {job_id}.pdf
        assert result["filename"] == f"{result['job_id']}.pdf"
        assert result["status"] == "pending"


class TestUploadWriteFailure:
    """POST /api/jobs — 上传写盘失败（lines 83-87，500 路径）。"""

    @pytest.mark.asyncio
    async def test_upload_write_failure_returns_500(self, test_db):
        """file.read 抛 OSError 时应返回 500。"""
        from fastapi import HTTPException
        from api.jobs import create_job

        class _FailingReadUpload:
            filename = "test.pdf"

            async def read(self, n=-1):
                raise OSError("simulated read failure")

        with patch("api.jobs.launch_pipeline"):
            with pytest.raises(HTTPException) as exc:
                await create_job(file=_FailingReadUpload())
        assert exc.value.status_code == 500
        assert "Upload failed" in str(exc.value.detail) or "500" in str(exc.value.status_code)


class TestUploadMagicBytes:
    """POST /api/jobs — magic bytes 校验（lines 97-105，400 + 500 路径）。"""

    @pytest.mark.asyncio
    async def test_upload_bad_magic_bytes_returns_400(self, client):
        """文件内容不以 %PDF- 开头应返回 400（lines 97-99）。"""
        from io import BytesIO
        # 19 字节非 PDF 内容，通过 total_bytes >= 5 检查
        r = await client.post(
            "/api/jobs",
            files={"file": ("bad.pdf", BytesIO(b"NOTPDF-content-12345"), "application/pdf")},
        )
        assert r.status_code == 400
        assert "PDF" in r.text or "valid PDF" in r.text.lower()

    @pytest.mark.asyncio
    async def test_upload_magic_check_exception_returns_500(self, test_db, tmp_path, monkeypatch):
        """magic bytes 读取异常时应返回 500（lines 102-105）。"""
        import fitz
        from fastapi import HTTPException
        from api.jobs import create_job

        doc = fitz.open()
        doc.new_page().insert_text((50, 50), "Test")
        src = tmp_path / "src.pdf"
        doc.save(str(src))
        doc.close()
        data = src.read_bytes()  # 先读取（在 patch open 之前）

        class _StubUpload:
            filename = "test.pdf"

            def __init__(self, d):
                self._d = d
                self._p = 0

            async def read(self, n):
                if self._p >= len(self._d):
                    return b""
                chunk = self._d[self._p:self._p + n]
                self._p += len(chunk)
                return chunk

        real_open = open

        def fake_open(path, mode="r", *args, **kwargs):
            # 读模式抛错 → 触发 magic bytes 校验的 except Exception 分支
            if "rb" in mode:
                raise OSError("simulated read failure")
            return real_open(path, mode, *args, **kwargs)

        monkeypatch.setattr("api.jobs.open", fake_open, raising=False)

        with patch("api.jobs.launch_pipeline"):
            with pytest.raises(HTTPException) as exc:
                await create_job(file=_StubUpload(data))
        assert exc.value.status_code == 500
        assert "validation failed" in str(exc.value.detail).lower() or "500" in str(exc.value.status_code)


class TestGetJobProgress:
    """_get_job_progress 辅助函数（lines 186-207）。"""

    @pytest.mark.asyncio
    async def test_get_job_progress_returns_snapshot(self, test_db):
        await test_db.execute(
            "INSERT INTO jobs (id, filename, pdf_path, status, total_pages) "
            "VALUES (?, ?, ?, ?, ?)",
            ("prog-job", "t.pdf", "/tmp/t.pdf", "review", 3),
        )
        await test_db.execute(
            "INSERT INTO page_cache (job_id, page, raw_html, structured_json) "
            "VALUES (?, ?, ?, ?)",
            ("prog-job", 1, "<p>html</p>", '{"overall_confidence":"high"}'),
        )
        await test_db.execute(
            "INSERT INTO findings (job_id, page, type, severity, source, description, status) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("prog-job", 1, "type1", "critical", "rule", "d1", "pending"),
        )
        await test_db.commit()

        from api.jobs import _get_job_progress
        result = await _get_job_progress(test_db, "prog-job")
        assert result is not None
        assert result["id"] == "prog-job"
        assert result["status"] == "review"
        assert result["total_pages"] == 3
        assert result["pages_ocr_done"] == 1
        assert result["pages_analyzed"] == 1
        assert result["total_findings"] == 1

    @pytest.mark.asyncio
    async def test_get_job_progress_returns_none_for_missing(self, test_db):
        from api.jobs import _get_job_progress
        result = await _get_job_progress(test_db, "no-such-job")
        assert result is None

    @pytest.mark.asyncio
    async def test_phase_and_self_heal_progress_fields(self, test_db):
        """Todo 13/14: SSE 快照带 phase 阶段指示 + self_heal_progress 子进度。"""
        await test_db.execute(
            "INSERT INTO jobs (id, filename, pdf_path, status, total_pages, ocr_progress) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            ("phase-job", "t.pdf", "/tmp/t.pdf", "analyzing", 3,
             '{"done": 3, "total": 3, "self_heal": {"done": 2, "total": 6, "pages": [3, 8]}}'),
        )
        await test_db.execute(
            "INSERT INTO page_cache (job_id, page, raw_html, structured_json) "
            "VALUES (?, ?, ?, ?)",
            ("phase-job", 1, "<p>html</p>", '{"overall_confidence":"high"}'),
        )
        await test_db.commit()

        from api.jobs import _get_job_progress
        result = await _get_job_progress(test_db, "phase-job")
        # 阶段指示：页分析 1/3 未完成 → "analyze"（未进入跨页分析）
        assert result["phase"] == "analyze"
        # 自愈子进度透出
        assert result["self_heal_progress"] == {
            "done": 2, "total": 6, "pages": [3, 8],
        }
        # 主 OCR 进度不受 self_heal 子键影响
        assert result["ocr_progress"] == {"done": 3, "total": 3}

        # 页分析全完成后（推断进入 Stage 3）→ phase="cross"
        await test_db.execute(
            "INSERT INTO page_cache (job_id, page, raw_html, structured_json) "
            "VALUES (?, ?, ?, ?)",
            ("phase-job", 2, "<p>html</p>", '{"overall_confidence":"high"}'),
        )
        await test_db.execute(
            "INSERT INTO page_cache (job_id, page, raw_html, structured_json) "
            "VALUES (?, ?, ?, ?)",
            ("phase-job", 3, "<p>html</p>", '{"overall_confidence":"high"}'),
        )
        await test_db.commit()
        result = await _get_job_progress(test_db, "phase-job")
        assert result["phase"] == "cross"


class TestStreamJobProgress:
    """GET /api/jobs/{id}/stream — SSE 端点（lines 228-248）。"""

    @pytest.mark.asyncio
    async def test_stream_terminal_job_sends_done_event(self, client, test_db):
        """review 终态 job 应推送 data + done 事件后关闭。"""
        await test_db.execute(
            "INSERT INTO jobs (id, filename, pdf_path, status) VALUES (?, ?, ?, ?)",
            ("stream-job", "t.pdf", "/tmp/t.pdf", "review"),
        )
        await test_db.commit()

        body = ""
        async with client.stream("GET", "/api/jobs/stream-job/stream") as resp:
            assert resp.status_code == 200
            async for chunk in resp.aiter_text():
                body += chunk
                if "event: done" in body:
                    break
        assert "data:" in body
        assert "event: done" in body

    @pytest.mark.asyncio
    async def test_stream_missing_job_sends_error_event(self, client):
        """不存在的 job 应推送 type=error 的 message 帧后关闭。

        协议细节：SSE 规范中 `event: error` 是保留类型，浏览器收到会立即
        断开且不暴露 data（前端无法区分 job 缺失与网络抖动），所以错误
        通过普通 message 帧的 type 字段传达。
        """
        body = ""
        async with client.stream("GET", "/api/jobs/no-such-job/stream") as resp:
            async for chunk in resp.aiter_text():
                body += chunk
                if '"type": "error"' in body:
                    break
        assert '"type": "error"' in body
        assert '"message": "任务不存在"' in body
        # B2-10 ①：终态帧必须显式标注 terminal=true —— 这是前端"该不该关流"的
        # **唯一判据**（禁止按 message 文案推断：文案属展示层）。
        assert '"terminal": true' in body, (
            "终态错误帧必须带 terminal=true（前端据此关流，避免无限重连）"
        )
        # 不得使用保留类型 event: error（浏览器强制断连语义）
        assert "event: error" not in body

    @pytest.mark.asyncio
    async def test_stream_events_carry_id_and_retry(self, client, test_db):
        """每条 SSE 事件带自增 id + 块头 retry 指令（断线重连语义）。"""
        await test_db.execute(
            "INSERT INTO jobs (id, filename, pdf_path, status) VALUES (?, ?, ?, ?)",
            ("stream-id-job", "t.pdf", "/tmp/t.pdf", "review"),
        )
        await test_db.commit()

        body = ""
        async with client.stream("GET", "/api/jobs/stream-id-job/stream") as resp:
            assert resp.status_code == 200
            async for chunk in resp.aiter_text():
                body += chunk
                if "event: done" in body:
                    break
        assert "retry: 2000" in body
        ids = [ln[3:].strip() for ln in body.splitlines() if ln.startswith("id: ")]
        assert len(ids) >= 2, f"expected sequential event ids, got {ids!r}"
        assert ids == [str(i) for i in range(1, len(ids) + 1)]

    @pytest.mark.asyncio
    async def test_progress_snapshot_includes_failed_pages(self, client, test_db):
        """SSE 快照（含 done 事件）应携带 failed_pages 便于终态判断。"""
        await test_db.execute(
            "INSERT INTO jobs (id, filename, pdf_path, status, failed_pages) "
            "VALUES (?, ?, ?, ?, ?)",
            ("stream-fp-job", "t.pdf", "/tmp/t.pdf", "partial_review", "[2]"),
        )
        await test_db.commit()

        body = ""
        async with client.stream("GET", "/api/jobs/stream-fp-job/stream") as resp:
            async for chunk in resp.aiter_text():
                body += chunk
                if "event: done" in body:
                    break
        # #132：断言**解析后的结构**，而不是序列化后的字符。原断言写死
        # `'"failed_pages": "[2]"'`，把"TEXT 列原样透传"这个缺陷本身固化成了
        # 契约 —— 而前端 `Array.isArray()` 收到字符串会静默退化成 `[]`，
        # 失败页在任务列表里永不显示。这正是"断言序列化字符"的典型代价。
        payloads = [
            json.loads(ln[len("data: "):])
            for ln in body.splitlines()
            if ln.startswith("data: ")
        ]
        fps = [p["failed_pages"] for p in payloads if "failed_pages" in p]
        assert fps, f"SSE 快照未携带 failed_pages：{body[:400]!r}"
        assert [2] in fps, f"failed_pages 应为 list [2]，实得 {fps!r}"
        assert not any(isinstance(v, str) for v in fps), (
            "failed_pages 仍是字符串 —— 前端 Array.isArray 会静默丢弃（#132）"
        )

    @pytest.mark.asyncio
    async def test_live_snapshot_only_includes_active_jobs(self, test_db):
        """_live_jobs_snapshot 只含活跃任务，且快照携带终态判断所需字段。

        注：不走 ASGITransport 流式（httpx 0.28 的 ASGITransport 要等 app
        完成后才交付 Response，无法收永不结束的 SSE 流）；流式行为由
        真实 server 的 E2E（e2e_full.py）覆盖。
        """
        from api.jobs import _live_jobs_snapshot

        await test_db.execute(
            "INSERT INTO jobs (id, filename, pdf_path, status) VALUES (?, ?, ?, ?)",
            ("live-active", "a.pdf", "/tmp/a.pdf", "analyzing"),
        )
        await test_db.execute(
            "INSERT INTO jobs (id, filename, pdf_path, status, failed_pages) "
            "VALUES (?, ?, ?, ?, ?)",
            ("live-active2", "c.pdf", "/tmp/c.pdf", "ocr_running", None),
        )
        await test_db.execute(
            "INSERT INTO jobs (id, filename, pdf_path, status) VALUES (?, ?, ?, ?)",
            ("live-terminal", "b.pdf", "/tmp/b.pdf", "review"),
        )
        await test_db.commit()

        snaps = await _live_jobs_snapshot(test_db)
        ids = {s["id"] for s in snaps}
        assert ids == {"live-active", "live-active2"}, ids
        snap = next(s for s in snaps if s["id"] == "live-active2")
        assert "failed_pages" in snap
        assert "status" in snap and snap["status"] == "ocr_running"


class TestArchiveKeepPdfFalse:
    """POST /api/jobs/{id}/archive?keep_pdf=false — PDF 清理分支（lines 385-398）。"""

    @pytest.mark.asyncio
    async def test_archive_removes_pdf_when_keep_pdf_false(self, client_with_job):
        """keep_pdf=false 且 PDF 在 output_dir 内时应删除 job 目录（lines 385-396）。"""
        c, pdf_path = client_with_job
        from pathlib import Path
        assert Path(pdf_path).exists()

        r = await c.post("/api/jobs/coverage-job/archive?keep_pdf=false")
        assert r.status_code == 200
        assert r.json()["status"] == "archived"
        # PDF 及 job 目录应被删除
        assert not Path(pdf_path).exists()

    @pytest.mark.asyncio
    async def test_archive_skips_cleanup_when_pdf_outside_output(self, client, test_db, tmp_path):
        """pdf_path 在 output_dir 外时路径校验失败，跳过清理（lines 397-398）。"""
        outside_pdf = tmp_path / "outside.pdf"
        outside_pdf.write_bytes(b"%PDF-1.4 test")
        await test_db.execute(
            "INSERT INTO jobs (id, filename, pdf_path, status) VALUES (?, ?, ?, ?)",
            ("outside-archive-job", "t.pdf", str(outside_pdf), "review"),
        )
        await test_db.commit()

        r = await client.post("/api/jobs/outside-archive-job/archive?keep_pdf=false")
        assert r.status_code == 200
        # 路径校验失败 → 跳过 rmtree → 文件仍存在
        assert outside_pdf.exists()


class TestDeleteJobEdgeCases:
    """DELETE /api/jobs/{id} — 路径校验 + 文件清理边界（lines 454-459, 469-480）。"""

    @pytest.mark.asyncio
    async def test_delete_refuses_path_outside_output_dir(self, client, test_db, tmp_path):
        """pdf_path 在 output_dir 外时 DELETE keep_pdf=false 应返回 400（lines 454-459）。"""
        outside_pdf = tmp_path / "evil.pdf"
        outside_pdf.write_bytes(b"%PDF-1.4")
        await test_db.execute(
            "INSERT INTO jobs (id, filename, pdf_path, status) VALUES (?, ?, ?, ?)",
            ("evil-out-job", "t.pdf", str(outside_pdf), "review"),
        )
        await test_db.commit()

        r = await client.delete("/api/jobs/evil-out-job?keep_pdf=false")
        assert r.status_code == 400
        assert "outside" in r.text.lower() or "refused" in r.text.lower()

    @pytest.mark.asyncio
    async def test_delete_with_rmtree_failure_returns_warning(self, client_with_job, monkeypatch):
        """rmtree 失败时应返回带 warning 的部分成功响应（lines 469-478）。"""
        c, pdf_path = client_with_job

        def failing_rmtree(path, *args, **kwargs):
            raise OSError("simulated locked file")

        monkeypatch.setattr("shutil.rmtree", failing_rmtree)

        r = await c.delete("/api/jobs/coverage-job?keep_pdf=false")
        assert r.status_code == 200
        data = r.json()
        assert data["ok"] is True
        assert data["deleted"] is True
        assert "warning" in data

    @pytest.mark.asyncio
    async def test_delete_when_pdf_missing_logs_warning(self, client, test_db):
        """pdf_path 指向不存在文件时应走 else 分支（lines 479-480）。"""
        from pathlib import Path
        from config import config as _cfg

        output_dir = Path(_cfg["app"].output_dir)
        job_dir = output_dir / "ghost-job"
        job_dir.mkdir(parents=True, exist_ok=True)
        missing_pdf = job_dir / "ghost.pdf"  # 故意不创建文件
        await test_db.execute(
            "INSERT INTO jobs (id, filename, pdf_path, status) VALUES (?, ?, ?, ?)",
            ("ghost-job", "ghost.pdf", str(missing_pdf), "review"),
        )
        await test_db.commit()

        r = await client.delete("/api/jobs/ghost-job?keep_pdf=false")
        assert r.status_code == 200
        assert r.json()["deleted"] is True


class TestCorsPreflight:
    """CORS 预检 — allow_methods 必须覆盖前端全部 fetch 方法（含 PUT）。

    白名单 Origin 由 config["app"].port 动态生成（B8 端口常量集中），
    测试用同一来源构造 Origin，避免硬编码 58765/8000 与实现脱节。
    """

    @staticmethod
    def _origin() -> str:
        from config import config as _cfg
        return f"http://127.0.0.1:{_cfg['app'].port}"

    @pytest.mark.asyncio
    async def test_preflight_allows_put(self, client):
        """PUT 预检（/api/settings/rules）应被允许 — 前端见 settings-rules.js 的 saveRules。"""
        r = await client.request(
            "OPTIONS",
            "/api/settings/rules",
            headers={
                "Origin": self._origin(),
                "Access-Control-Request-Method": "PUT",
                "Access-Control-Request-Headers": "content-type",
            },
        )
        assert r.status_code == 200
        allow = r.headers.get("access-control-allow-methods", "")
        assert "PUT" in allow
        assert "GET" in allow and "POST" in allow and "DELETE" in allow

    @pytest.mark.asyncio
    async def test_preflight_rejects_disallowed_origin(self, client):
        """非白名单 Origin 的预检不应得到 allow-origin 头。"""
        r = await client.request(
            "OPTIONS",
            "/api/jobs",
            headers={
                "Origin": "http://evil.example.com",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert "access-control-allow-origin" not in r.headers

    @pytest.mark.asyncio
    async def test_actual_request_echoes_allow_origin(self, client):
        """白名单 Origin 的实际 GET 响应应回显 allow-origin。"""
        origin = self._origin()
        r = await client.get("/health", headers={"Origin": origin})
        assert r.status_code == 200
        assert r.headers.get("access-control-allow-origin") == origin


class TestStreamAllLiveJobs:
    """GET /api/jobs/live — SSE 聚合端点守卫与生成器主体（listings.py 106-137）。

    生成器为无限流，httpx 0.28 的 ASGITransport 要等 app 完成才交付
    Response，无法经 client.stream 消费（同 TestStreamJobProgress 注释），
    因此直接调用路由函数手动迭代 body_iterator。
    """

    @pytest.mark.asyncio
    async def test_live_forbidden_for_non_local(self, client, monkeypatch):
        """非本地请求 /live 应 403（守卫与单 job 流一致）。"""
        import core.security as sec

        monkeypatch.setattr(sec, "is_local_request", lambda req: False)
        r = await client.get("/api/jobs/live")
        assert r.status_code == 403

    @pytest.mark.asyncio
    async def test_archived_forbidden_for_non_local(self, client, monkeypatch):
        """非本地请求 /archived/list 应 403（listings.py:153）。"""
        import core.security as sec

        monkeypatch.setattr(sec, "is_local_request", lambda req: False)
        r = await client.get("/api/jobs/archived/list")
        assert r.status_code == 403

    @pytest.mark.asyncio
    async def test_stats_forbidden_for_non_local(self, client, monkeypatch):
        """非本地请求 /stats/overview 应 403（listings.py:168）。"""
        import core.security as sec

        monkeypatch.setattr(sec, "is_local_request", lambda req: False)
        r = await client.get("/api/jobs/stats/overview")
        assert r.status_code == 403

    @pytest.mark.asyncio
    async def test_live_generator_emits_snapshots(self, test_db, monkeypatch):
        """生成器应输出 retry 头 + 携带活跃 job 快照的自增 id 事件。"""
        import asyncio as _asyncio

        import core.security as sec
        from api.jobs.listings import stream_all_live_jobs

        await test_db.execute(
            "INSERT INTO jobs (id, filename, pdf_path, status) VALUES (?, ?, ?, ?)",
            ("live-gen-job", "a.pdf", "/tmp/a.pdf", "analyzing"),
        )
        await test_db.commit()

        # FakeRequest：第 2 次 is_disconnected 返回 True → 生成器发完
        # 首个快照事件后正常收尾，测试无需等待 3s 轮询间隔。
        calls = {"n": 0}

        class FakeRequest:
            async def is_disconnected(self) -> bool:
                calls["n"] += 1
                return calls["n"] > 1

        async def _fast_sleep(_s):
            return None

        monkeypatch.setattr(_asyncio, "sleep", _fast_sleep)
        monkeypatch.setattr(sec, "is_local_request", lambda req: True)

        resp = await stream_all_live_jobs(FakeRequest())
        body = ""
        async for chunk in resp.body_iterator:
            body += chunk

        assert "retry: 2000" in body
        assert '"jobs"' in body
        assert "live-gen-job" in body
        assert "id: 1" in body

    @pytest.mark.asyncio
    async def test_live_generator_survives_db_error(self, test_db, monkeypatch):
        """快照查询抛错时应记录并跳过本轮，聚合流不中断（P0-4 守卫）。"""
        import asyncio as _asyncio

        import core.security as sec
        import api.jobs.listings as listings_mod
        from api.jobs.listings import stream_all_live_jobs

        async def _fast_sleep(_s):
            return None

        # 第 1 轮抛错 → 跳过；第 2 轮恢复 → 正常产出；第 3 次 is_disconnected 结束
        state = {"snap_calls": 0}

        async def _flaky(db):
            state["snap_calls"] += 1
            if state["snap_calls"] == 1:
                raise RuntimeError("db down")
            return [{"id": "recovered-job", "status": "ocr_running"}]

        calls = {"n": 0}

        class FakeRequest:
            async def is_disconnected(self) -> bool:
                calls["n"] += 1
                return calls["n"] > 2

        monkeypatch.setattr(_asyncio, "sleep", _fast_sleep)
        monkeypatch.setattr(sec, "is_local_request", lambda req: True)
        monkeypatch.setattr(listings_mod, "_live_jobs_snapshot", _flaky)

        resp = await stream_all_live_jobs(FakeRequest())
        body = ""
        async for chunk in resp.body_iterator:
            body += chunk

        # 首轮错误被吞掉，第二轮快照正常送达
        assert "recovered-job" in body


class TestListJobsProjectsFailureFields:
    """#134(P0)：`GET /api/jobs` 必须投影 failed_pages / error_message。

    缺陷本质：这两列**不在 SELECT 里**，而 `static/upload.js` 依赖它们渲染
    失败页数与失败原因 ⇒ 冷加载时 failedPages 恒为空、原因恒 hidden，
    列表上只剩一个颜色点，用户无法区分"记录真的无异常"与"这次没分析成功"
    （GMP 假阴性表面）。`/api/jobs/{id}` 早已返回这两列 —— 同一字段在详情与
    列表行为不一致，是本次要根除的部分。

    注意本用例是**行为级**的（真调接口取字段），不是"断言源码里出现了某个
    标识符" —— 后者只能证明接线被写过，证明不了数据真的流出来（本项目
    已经因此吃过一次亏，见 test_config_error_visibility 的注释）。
    """

    @pytest_asyncio.fixture
    async def seeded(self, test_db):
        """造 3 个 job：正常终态 / 部分可复核（有失败页+原因）/ 出错。

        ⚠️ 不要再 `await test_db` —— `test_db` 是**已 await 过**的 Connection
        实例，再次 await 会触发 aiosqlite `Connection.start()` 重入
        （实测 `RuntimeError: threads can only be started once`）。
        直接把它当连接用即可（与 `client_with_job` 一致）。
        """
        db = test_db
        for row in (
            ("j-normal", "ok.pdf", "review", 3, None, None),
            ("j-partial", "partial.pdf", "partial_review", 6, "[2, 1]", "第 2 页分析失败"),
            ("j-error", "bad.pdf", "error", 1, "[1]", "凭据失效"),
        ):
            await db.execute(
                "INSERT INTO jobs (id, filename, status, total_pages, pdf_path, "
                "created_at, failed_pages, error_message) VALUES (?,?,?,?,?,?,?,?)",
                (row[0], row[1], row[2], row[3], "", "2026-09-18T10:00:00",
                 row[4], row[5]),
            )
        await db.commit()
        # client 必须在此处创建（与 client_with_job 同构）—— 详见 docstring
        from main import app
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://localhost:8000"
        ) as c:
            yield c, db

    @pytest.mark.asyncio
    async def test_failed_pages_is_json_array_not_string(self, seeded):
        """必须解成 JSON 数组。

        该列在 SQLite 里是 TEXT，透传会得到 `"[2, 1]"` 这样的字符串，
        前端 `Array.isArray()` 一判即静默丢弃（#132 同源）。
        """
        c, _ = seeded
        r = await c.get("/api/jobs")
        assert r.status_code == 200
        jobs = {j["id"]: j for j in r.json()["jobs"]}

        assert "failed_pages" in jobs["j-partial"], (
            "列表未投影 failed_pages ⇒ 前端渲染不出失败页（#134 回归）"
        )
        got = jobs["j-partial"]["failed_pages"]
        assert isinstance(got, list), (
            f"failed_pages 必须是 list，实际是 {type(got).__name__}（{got!r}）"
            " —— 字符串会被前端 Array.isArray 静默丢弃"
        )
        assert sorted(got) == [1, 2]

    @pytest.mark.asyncio
    async def test_error_message_is_projected(self, seeded):
        """列表也要带失败原因 —— 否则用户只能点进复核页才知道为什么失败。"""
        c, _ = seeded
        r = await c.get("/api/jobs")
        jobs = {j["id"]: j for j in r.json()["jobs"]}
        assert "error_message" in jobs["j-error"], (
            "列表未投影 error_message ⇒ 失败原因在列表上不可见（#134 回归）"
        )
        assert jobs["j-error"]["error_message"] == "凭据失效"

    @pytest.mark.asyncio
    async def test_normal_job_has_no_failed_pages(self, seeded):
        """正向对照：正常终态不得被误标失败页（否则是"假阳性"方向的回归）。"""
        c, _ = seeded
        r = await c.get("/api/jobs")
        jobs = {j["id"]: j for j in r.json()["jobs"]}
        fp = jobs["j-normal"]["failed_pages"]
        assert not fp, f"正常任务不应有失败页，实际 {fp!r}"
        assert jobs["j-normal"]["error_message"] in (None, ""), (
            "正常任务不应有 error_message"
        )

    @pytest.mark.asyncio
    async def test_pdf_path_still_not_exposed(self, seeded):
        """回归门：加投影时别把 pdf_path 一起漏出去。"""
        c, _ = seeded
        r = await c.get("/api/jobs")
        for j in r.json()["jobs"]:
            assert "pdf_path" not in j, "pdf_path 不得出现在列表响应里"


class TestLaunchFailureConvergesToError:
    """#142：launch_pipeline 抛异常时不得留下 `pending` 无终态黑洞。

    背景：`pending` 且注册表无活 task 的 job 不被看门狗监视、不被启动恢复
    覆盖（只认跨进程孤儿）、SSE 又只认终态 ⇒ 界面无限等待且无任何提示。
    可达路径 = 两处 launch 调用点此前**都不在 try 内**（upload / retry）。
    """

    @pytest.mark.asyncio
    async def test_retry_launch_failure_marks_error_not_pending(self, test_db):
        """retry 的 launch 抛异常 → job 必须落到 error（可见、可重试），不是 pending。"""
        import fitz
        from main import app
        from config import config as _cfg

        output_dir = Path(_cfg["app"].output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        doc = fitz.open()
        doc.new_page().insert_text((50, 50), "x")
        pdf_path = output_dir / "launch-fail.pdf"
        doc.save(str(pdf_path))
        doc.close()

        await test_db.execute(
            "INSERT INTO jobs (id, filename, pdf_path, status) VALUES (?, ?, ?, ?)",
            ("launch-fail", "x.pdf", str(pdf_path), "error"),
        )
        await test_db.commit()

        def _boom(*_a, **_kw):
            raise RuntimeError("no running event loop")

        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://127.0.0.1:8000",
            headers={"Origin": "http://127.0.0.1:8000"},
        ) as c:
            with patch("api.jobs.launch_pipeline", side_effect=_boom):
                r = await c.post("/api/jobs/launch-fail/retry")
            assert r.status_code == 500, "启动失败必须显式报错，不能假装成功"

            # 关键断言：DB 里不得停在 pending（黑洞），必须落到终态 error
            cur = await test_db.execute(
                "SELECT status, error_message FROM jobs WHERE id = ?",
                ("launch-fail",),
            )
            row = await cur.fetchone()
            assert row["status"] == "error", (
                f"漏成 pending 黑洞（界面会无限等待且无提示），实得 {row['status']}")
            assert row["error_message"], "必须给出可见原因（GMP 排障需要）"

            # 审计留痕
            cur = await test_db.execute(
                "SELECT COUNT(*) AS n FROM audit_log "
                "WHERE job_id = ? AND action = 'launch_failed'",
                ("launch-fail",),
            )
            assert (await cur.fetchone())["n"] == 1, "启动失败必须留审计"

    @pytest.mark.asyncio
    async def test_mark_launch_failed_is_noop_when_status_moved_on(self, test_db):
        """并发路径已把 job 推进（非 pending）→ 不得把状态打回 error。"""
        from api.jobs import mark_launch_failed

        await test_db.execute(
            "INSERT INTO jobs (id, filename, status) VALUES (?, ?, ?)",
            ("moved-on", "x.pdf", "ocr_running"),
        )
        await test_db.commit()

        changed = await mark_launch_failed("moved-on", RuntimeError("boom"))
        assert changed is False, "条件更新必须拒绝改写已推进的状态"
        cur = await test_db.execute(
            "SELECT status FROM jobs WHERE id = ?", ("moved-on",))
        assert (await cur.fetchone())["status"] == "ocr_running"

    @pytest.mark.asyncio
    async def test_launch_call_sites_are_wrapped_in_try(self):
        """**静态机检**：两处 launch 调用点必须都在 try 块里。

        行为级用例只覆盖能触发异常的那条路；这里直接断言源码结构，
        防止将来新增第三个调用点时又忘了包 —— 那正是 #142 的成因。
        """
        import ast
        from pathlib import Path as _P

        for rel in ("api/jobs/upload.py", "api/jobs/actions.py"):
            # utf-8-sig：actions.py 带 BOM，普通 utf-8 解出 U+FEFF 会让 ast.parse 崩
            src = (_P(rel)).read_text(encoding="utf-8-sig")
            tree = ast.parse(src)
            guarded: list[int] = []
            guarded_names: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Try):
                    for inner in ast.walk(node):
                        if isinstance(inner, ast.Call):
                            fn = inner.func
                            name = getattr(fn, "id", None) or getattr(fn, "attr", None)
                            if name == "launch_pipeline":
                                guarded.append(inner.lineno)
                                guarded_names.add(rel)
            unguarded: list[int] = []
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    fn = node.func
                    name = getattr(fn, "id", None) or getattr(fn, "attr", None)
                    if name == "launch_pipeline" and node.lineno not in guarded:
                        unguarded.append(node.lineno)
            assert not unguarded, (
                f"{rel} 中 launch_pipeline 调用未包 try（#142 复发）：行 {unguarded}")
            assert guarded, f"{rel} 应至少有 1 处受保护的 launch_pipeline 调用"
