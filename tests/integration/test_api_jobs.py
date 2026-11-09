"""API 集成测试 — jobs 路由。

覆盖：
- GET /api/jobs/stats/overview
- GET /api/jobs/archived/list
- POST /api/jobs/{id}/archive
- POST /api/jobs/{id}/unarchive
- DELETE /api/jobs/{id}
- GET /api/jobs/{id}/pages/{page}
- GET /api/jobs/{id}/findings?page=N
- POST /api/jobs/{id}/cancel
- POST /api/jobs/{id}/retry
- POST /api/jobs (上传)
"""
import pytest
import pytest_asyncio
from unittest.mock import patch
from httpx import AsyncClient


@pytest_asyncio.fixture
async def client_with_data(test_db):
    """提供带测试数据的 API 客户端。"""
    # 插入测试 job
    await test_db.execute(
        "INSERT INTO jobs (id, filename, pdf_path, status, total_pages) "
        "VALUES (?, ?, ?, ?, ?)",
        ("test-job-api", "test.pdf", "/tmp/test.pdf", "review", 5),
    )
    await test_db.execute(
        "INSERT INTO page_cache (job_id, page, raw_html, structured_json) "
        "VALUES (?, ?, ?, ?)",
        ("test-job-api", 1, "<p>OCR text page 1</p>", '{"steps":[]}'),
    )
    await test_db.execute(
        "INSERT INTO findings (job_id, page, type, severity, source, description, status) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("test-job-api", 1, "参数越界", "critical", "rule", "温度超出范围", "pending"),
    )
    await test_db.commit()

    from main import app
    from httpx import ASGITransport
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost:8000") as client:
        yield client


class TestStatsOverview:
    """GET /api/jobs/stats/overview。"""

    @pytest.mark.asyncio
    async def test_stats_returns_all_fields(self, client_with_data):
        r = await client_with_data.get("/api/jobs/stats/overview")
        assert r.status_code == 200
        data = r.json()
        assert "database" in data
        assert "jobs" in data
        assert "page_cache" in data
        assert "findings" in data
        assert "audit_log" in data
        assert "pdf_storage" in data

    @pytest.mark.asyncio
    async def test_stats_counts_correct(self, client_with_data):
        r = await client_with_data.get("/api/jobs/stats/overview")
        data = r.json()
        assert data["jobs"]["total"] >= 1
        assert data["page_cache"] >= 1
        assert data["findings"] >= 1


class TestArchivedList:
    """GET /api/jobs/archived/list。"""

    @pytest.mark.asyncio
    async def test_archived_list_empty_by_default(self, client_with_data):
        r = await client_with_data.get("/api/jobs/archived/list")
        assert r.status_code == 200
        data = r.json()
        assert "archived" in data
        assert "count" in data


class TestArchiveUnarchive:
    """归档/取消归档。"""

    @pytest.mark.asyncio
    async def test_archive_review_job(self, client_with_data):
        r = await client_with_data.post("/api/jobs/test-job-api/archive")
        assert r.status_code == 200
        assert r.json()["status"] == "archived"

    @pytest.mark.asyncio
    async def test_unarchive_archived_job(self, client_with_data):
        # 先归档
        await client_with_data.post("/api/jobs/test-job-api/archive")
        # 再取消归档
        r = await client_with_data.post("/api/jobs/test-job-api/unarchive")
        assert r.status_code == 200
        assert r.json()["status"] == "review"

    @pytest.mark.asyncio
    async def test_archive_nonexistent_returns_404(self, client_with_data):
        """不存在的 job 归档 → 404（Round 3 统一守卫：先查 job 再走状态机，
        不存在的 job 不再落入 InvalidTransitionError 的 400 分支）。"""
        r = await client_with_data.post("/api/jobs/nonexistent-id/archive")
        assert r.status_code == 404


class TestDeleteJob:
    """DELETE /api/jobs/{id}。"""

    @pytest.mark.asyncio
    async def test_delete_job(self, client_with_data):
        r = await client_with_data.delete("/api/jobs/test-job-api?keep_pdf=true")
        assert r.status_code == 200
        assert r.json()["deleted"] is True

    @pytest.mark.asyncio
    async def test_delete_nonexistent_returns_404(self, client_with_data):
        r = await client_with_data.delete("/api/jobs/nonexistent-id")
        assert r.status_code == 404

    @pytest.mark.asyncio
    async def test_delete_is_soft_and_keeps_audit(self, client_with_data, test_db):
        """0-18：删除 = 软删除 jobs 行 + 审计两表永不销毁。

        GMP 11.10(e)：记录销毁这一动作本身必须可追溯，且被删记录**自己**的
        轨迹不得销毁。分析产物（page_cache/findings）仍物理删除（数据最小化）。
        """
        await test_db.execute(
            "INSERT INTO audit_log (job_id, action, detail) "
            "VALUES (?, 'finding_confirmed', '历史裁决')",
            ("test-job-api",),
        )
        await test_db.execute(
            "INSERT INTO llm_call_audit (job_id, page, stage, provider, protocol, model) "
            "VALUES (?, 1, 'page_analysis', 'p', 'openai', 'm')",
            ("test-job-api",),
        )
        await test_db.commit()

        r = await client_with_data.delete("/api/jobs/test-job-api?keep_pdf=true")
        assert r.status_code == 200

        # jobs 行保留 + deleted_at 落值（软删除）
        cur = await test_db.execute(
            "SELECT deleted_at FROM jobs WHERE id = ?", ("test-job-api",))
        row = await cur.fetchone()
        assert row is not None, "jobs 行必须保留（软删除，不得物理删除）"
        assert row["deleted_at"], "deleted_at 必须写入时间戳"

        # 审计两表留存：历史动作 + 本次删除动作自身
        cur = await test_db.execute(
            "SELECT action FROM audit_log WHERE job_id = ?", ("test-job-api",))
        actions = [r["action"] for r in await cur.fetchall()]
        assert "finding_confirmed" in actions, "被删记录自己的轨迹不得销毁"
        assert "job_deleted" in actions, "删除动作本身必须留痕"
        cur = await test_db.execute(
            "SELECT COUNT(*) FROM llm_call_audit WHERE job_id = ?", ("test-job-api",))
        assert (await cur.fetchone())[0] == 1, "LLM 调用审计不得随删除销毁"

        # 分析产物物理删除（数据最小化）
        cur = await test_db.execute(
            "SELECT COUNT(*) FROM page_cache WHERE job_id = ?", ("test-job-api",))
        assert (await cur.fetchone())[0] == 0
        cur = await test_db.execute(
            "SELECT COUNT(*) FROM findings WHERE job_id = ?", ("test-job-api",))
        assert (await cur.fetchone())[0] == 0

        # 用户可见读端点：详情 404、列表/统计不出现
        assert (await client_with_data.get(
            "/api/jobs/test-job-api")).status_code == 404
        listing = (await client_with_data.get("/api/jobs")).json()
        assert all(j["id"] != "test-job-api" for j in listing["jobs"])
        stats = (await client_with_data.get("/api/jobs/stats/overview")).json()
        assert stats["jobs"]["total"] == 0

        # 重复删除 → 404（不是"删了又删仍 200"）
        assert (await client_with_data.delete(
            "/api/jobs/test-job-api")).status_code == 404

        # 审计端点不 join jobs ⇒ 删除后仍可取回（GMP 审计留存的关键）
        audit = (await client_with_data.get("/api/jobs/test-job-api/audit")).json()
        assert audit["count"] >= 2
        llm_audit = (await client_with_data.get(
            "/api/jobs/test-job-api/llm_audit")).json()
        assert llm_audit["count"] == 1


class TestPageData:
    """GET /api/jobs/{id}/pages/{page}。"""

    @pytest.mark.asyncio
    async def test_get_page_data(self, client_with_data):
        r = await client_with_data.get("/api/jobs/test-job-api/pages/1")
        assert r.status_code == 200
        data = r.json()
        assert data["page"] == 1
        assert "raw_html" in data
        assert "structured" in data

    @pytest.mark.asyncio
    async def test_get_nonexistent_page_returns_404(self, client_with_data):
        r = await client_with_data.get("/api/jobs/test-job-api/pages/999")
        assert r.status_code == 404


class TestFindingsList:
    """GET /api/jobs/{id}/findings?page=N。"""

    @pytest.mark.asyncio
    async def test_get_findings_by_page(self, client_with_data):
        r = await client_with_data.get("/api/jobs/test-job-api/findings?page=1")
        assert r.status_code == 200
        data = r.json()
        assert "findings" in data
        assert "count" in data
        assert data["count"] >= 1
        assert data["findings"][0]["type"] == "参数越界"

    @pytest.mark.asyncio
    async def test_get_findings_all_pages(self, client_with_data):
        r = await client_with_data.get("/api/jobs/test-job-api/findings")
        assert r.status_code == 200
        data = r.json()
        assert data["count"] >= 1


class TestCancelRetry:
    """取消/重试（状态机集成）。"""

    @pytest.mark.asyncio
    async def test_cancel_review_job_raises_400(self, client_with_data):
        """review 状态不能取消（应返回 400）。"""
        r = await client_with_data.post("/api/jobs/test-job-api/cancel")
        assert r.status_code == 400

    @pytest.mark.asyncio
    async def test_retry_error_job(self, client_with_data, test_db):
        """error 状态应能重试。"""
        # 先把 job 改为 error 状态（通过状态机）
        await test_db.execute("UPDATE jobs SET status = 'error' WHERE id = 'test-job-api'")
        await test_db.commit()
        r = await client_with_data.post("/api/jobs/test-job-api/retry")
        # 应返回 200（pending）或 400（如果 PDF 不存在）
        assert r.status_code in (200, 400)

    @pytest.mark.asyncio
    async def test_retry_respects_concurrency_limit(self, client_with_data, test_db):
        """并发上限已满时 retry 应返回 409（与 upload 一致）。"""
        from api.jobs import _ACTIVE_STATUSES

        # 造一个 active job 占满上限（limit=1 时当前 job 改为 error 后不再活跃，
        # 需要另一个活跃 job 占位）
        await test_db.execute("INSERT OR REPLACE INTO jobs (id, filename, status, total_pages) "
                              "VALUES ('busy-job', 'busy.pdf', 'ocr_running', 5)")
        await test_db.commit()
        await test_db.execute("UPDATE jobs SET status = 'error' WHERE id = 'test-job-api'")
        await test_db.commit()

        with patch("api.jobs._MAX_CONCURRENT_JOBS", 1), \
             patch("api.jobs._ACTIVE_STATUSES", _ACTIVE_STATUSES):
            r = await client_with_data.post("/api/jobs/test-job-api/retry")
        assert r.status_code == 409

    @pytest.mark.asyncio
    async def test_retry_quota_check_and_transition_are_atomic(
        self, client_with_data, test_db, tmp_path,
    ):
        """P1-1：配额 COUNT 与 pending 迁移必须落在**同一个** db_lock 临界区。

        只钉"超限时 409"不够（旧实现同样能给出 409）。旧实现的窗口是：
        锁内只 COUNT、**出锁后**才 transition ⇒ 两个并发 retry 可以各自读到
        "未超限"再各自迁移，上限形同虚设（与 upload B2-7 同源的 TOCTOU）。

        这里用**事件序列**观察真实顺序（不依赖调度时序）：
            新实现：acquire → count → transition → release
            旧实现：acquire → count → release …… transition（另一个临界区）
        ⇒ 只要 count 与 transition 之间出现 release，即判红。
        """
        import fitz

        from core.pipeline import db_lock as real_lock
        from core.pipeline import _transition_status_unlocked as real_transition
        from api.jobs import _count_active_jobs as real_count

        doc = fitz.open()
        doc.new_page().insert_text((50, 50), "retry atomicity")
        pdf_path = tmp_path / "retry-atomic.pdf"
        doc.save(str(pdf_path))
        doc.close()
        await test_db.execute(
            "INSERT INTO jobs (id, filename, pdf_path, status) "
            "VALUES (?, ?, ?, 'error')",
            ("retry-atomic", "retry-atomic.pdf", str(pdf_path)),
        )
        await test_db.commit()

        events = []

        class _RecordingLock:
            """包住真实锁（保留互斥语义），只记录进出顺序。"""

            async def __aenter__(self):
                await real_lock.acquire()
                events.append("acquire")
                return self

            async def __aexit__(self, *exc_info):
                events.append("release")
                real_lock.release()

        async def _count_spy(db, statuses):
            events.append("count")
            return await real_count(db, statuses)

        async def _transition_spy(db, job_id, new_status, detail=""):
            events.append("transition")
            return await real_transition(db, job_id, new_status, detail)

        with patch("api.jobs.db_lock", _RecordingLock()), \
                patch("api.jobs._count_active_jobs", _count_spy), \
                patch("core.pipeline._transition_status_unlocked", _transition_spy), \
                patch("api.jobs.launch_pipeline"):
            r = await client_with_data.post("/api/jobs/retry-atomic/retry")

        assert r.status_code == 200, r.text
        assert "count" in events and "transition" in events, events
        i_count = events.index("count")
        i_trans = events.index("transition")
        assert i_trans > i_count, events
        assert "release" not in events[i_count:i_trans + 1], (
            f"配额检查与状态迁移之间释放了 db_lock（TOCTOU 窗口）：{events}"
        )


class TestHealthEndpoint:
    """健康检查。"""

    @pytest.mark.asyncio
    async def test_health(self, client_with_data):
        r = await client_with_data.get("/health")
        assert r.status_code == 200
        assert r.json()["status"] == "ok"

    @pytest.mark.asyncio
    async def test_health_has_request_id_header(self, client_with_data):
        """响应应包含 X-Request-ID 头（request_id 中间件验证）。"""
        r = await client_with_data.get("/health")
        assert "x-request-id" in r.headers or "X-Request-ID" in r.headers
