"""round-23 C2：复核反馈统计测试。

覆盖：
- _review_stats_from_rows（纯函数）：状态聚合/比率、高频驳回类型 Top-N
  与份额、按来源驳回率排序、空池与缺省值（None source/status 回退）
- get_review_stats 端点直调：404（job 不存在）/ 正常返回带 job_id
"""
import pytest
import pytest_asyncio


@pytest_asyncio.fixture
async def pipeline_db(tmp_path):
    import db.client as db_mod
    from config import config as _cfg

    db_path = tmp_path / "test.db"
    orig = (_cfg["app"].database_path, _cfg["app"].output_dir, db_mod._db)
    _cfg["app"].database_path = str(db_path)
    _cfg["app"].output_dir = str(tmp_path / "output")
    db_mod._db = None
    try:
        db = await db_mod.get_db()
        yield db
    finally:
        import core.pipeline as p_mod

        p_mod.db_lock._loop = None
        p_mod.db_lock._waiters = None
        p_mod.db_lock._locked = False
        if db_mod._db:
            await db_mod._db.close()
        db_mod._db = orig[2]
        _cfg["app"].database_path = orig[0]
        _cfg["app"].output_dir = orig[1]


def _row(source, status, ftype="completeness", **kw):
    return {"type": ftype, "severity": "warning", "source": source,
            "status": status, **kw}


class TestReviewStatsFromRows:
    def test_empty_rows(self):
        from api.review import _review_stats_from_rows

        s = _review_stats_from_rows([])
        assert s["total"] == 0
        assert s["adjudicated"] == 0
        assert s["pending"] == 0
        assert s["confirm_rate"] is None
        assert s["reject_rate"] is None
        assert s["top_rejected_types"] == []
        assert s["by_source"] == []
        assert s["by_rule"] == []

    def test_status_aggregation_and_rates(self):
        from api.review import _review_stats_from_rows

        rows = [
            _row("rule", "confirmed"),
            _row("rule", "confirmed"),
            _row("rule", "rejected"),
            _row("llm_page", "corrected"),
            _row("llm_page", "pending"),
        ]
        s = _review_stats_from_rows(rows)
        assert s["total"] == 5
        assert s["adjudicated"] == 4
        assert s["pending"] == 1
        assert s["by_status"] == {
            "pending": 1, "confirmed": 2, "rejected": 1, "corrected": 1,
        }
        assert s["confirm_rate"] == round(2 / 4, 4)
        assert s["reject_rate"] == round(1 / 4, 4)

    def test_top_rejected_types_sorted_with_share(self):
        from api.review import _review_stats_from_rows

        rows = (
            [_row("rule", "rejected", ftype="time_reversal")] * 3
            + [_row("rule", "rejected", ftype="completeness")] * 2
            + [_row("llm_page", "rejected", ftype="param_out_of_spec")]
            + [_row("rule", "confirmed")]  # 确认项不进驳回统计
        )
        s = _review_stats_from_rows(rows)
        tops = s["top_rejected_types"]
        assert [t["type"] for t in tops[:2]] == ["time_reversal", "completeness"]
        assert tops[0]["count"] == 3
        assert tops[0]["share"] == round(3 / 6, 4)
        # type_zh 中文映射就位（复核页/报告直接展示）
        assert tops[0]["type_zh"] == "时间倒序"

    def test_by_source_aggregation_and_order(self):
        from api.review import _review_stats_from_rows

        rows = (
            [_row("rule", "rejected")] * 3
            + [_row("rule", "pending")]
            + [_row("llm_page", "confirmed")] * 2
        )
        s = _review_stats_from_rows(rows)
        by_src = {x["source"]: x for x in s["by_source"]}
        # 按总量降序：rule(4) 在前
        assert [x["source"] for x in s["by_source"]] == ["rule", "llm_page"]
        assert by_src["rule"]["total"] == 4
        assert by_src["rule"]["rejected"] == 3
        assert by_src["rule"]["pending"] == 1
        assert by_src["rule"]["reject_rate"] == round(3 / 4, 4)
        assert by_src["llm_page"]["reject_rate"] == 0.0

    def test_none_source_status_fallbacks(self):
        """缺省回退：source=None → 'rule'；status=None → 'pending'。"""
        from api.review import _review_stats_from_rows

        s = _review_stats_from_rows(
            [{"type": "t", "severity": "warning", "source": None, "status": None}]
        )
        assert s["pending"] == 1
        assert s["by_source"][0]["source"] == "rule"

    def test_by_rule_precision_and_unattributed(self):
        """v21 决策回流：规则级精确率 = confirmed/(confirmed+rejected+corrected)。"""
        from api.review import _review_stats_from_rows

        rows = [
            _row("rule", "confirmed", rule_id="R2"),
            _row("rule", "rejected", rule_id="R1a"),
            _row("rule", "corrected", rule_id="R1a"),
            _row("rule", "pending", rule_id="R1a"),
            _row("rule", "pending", rule_id="R6"),
            _row("llm_page", "pending"),  # 无 rule_id → unattributed
            _row("user_rule", "confirmed", user_rule_id="abc123"),
        ]
        s = _review_stats_from_rows(rows)
        by = {x["rule_id"]: x for x in s["by_rule"]}
        assert set(by) == {"R1a", "R2", "R6", "unattributed", "user:abc123"}
        # 修正计入分母但不算确认 ⇒ R1a = 0/2
        assert by["R1a"]["total"] == 3
        assert by["R1a"]["decided"] == 2
        assert by["R1a"]["precision"] == 0.0
        assert by["R2"]["precision"] == 1.0
        # 无裁决 ⇒ precision 为 None（不是 0，避免误读为"全错"）
        assert by["R6"]["precision"] is None
        assert by["unattributed"]["total"] == 1
        assert by["user:abc123"]["precision"] == 1.0
        # 规则描述来自注册表（只读元数据）
        assert by["R1a"]["rule_desc"]

    def test_by_rule_sort_actionable_first(self):
        """有裁决的规则排前；同等样本量下低精确率优先。"""
        from api.review import _review_stats_from_rows

        rows = (
            [_row("rule", "confirmed", rule_id="R2")] * 3
            + [_row("rule", "rejected", rule_id="R1a")] * 3
            + [_row("rule", "pending", rule_id="R6")]
        )
        s = _review_stats_from_rows(rows)
        assert [x["rule_id"] for x in s["by_rule"][:2]] == ["R1a", "R2"]
        assert s["by_rule"][-1]["rule_id"] == "R6"


class TestReviewStatsEndpoint:
    @pytest.mark.asyncio
    async def test_404_for_missing_job(self, pipeline_db):
        from fastapi import HTTPException
        from api.review import get_review_stats

        with pytest.raises(HTTPException) as ei:
            await get_review_stats("no-such-job")
        assert ei.value.status_code == 404

    @pytest.mark.asyncio
    async def test_returns_stats_with_job_id(self, pipeline_db):
        from api.review import get_review_stats

        await pipeline_db.execute(
            "INSERT INTO jobs (id, filename, status, pdf_path) "
            "VALUES ('job-st', 't.pdf', 'review', '/tmp/t.pdf')"
        )
        for i, (src, st) in enumerate(
            [("rule", "confirmed"), ("rule", "rejected"), ("llm_page", "pending")]
        ):
            await pipeline_db.execute(
                "INSERT INTO findings (job_id, page, type, severity, "
                "description, source, status, created_at) VALUES "
                "('job-st', 1, 'completeness', 'warning', ?, ?, ?, "
                "datetime('now','localtime'))",
                (f"finding-{i}", src, st),
            )
        await pipeline_db.commit()

        s = await get_review_stats("job-st")
        assert s["job_id"] == "job-st"
        assert s["total"] == 3
        assert s["by_status"]["rejected"] == 1
        assert s["reject_rate"] == 0.5  # 1/2 已裁决
        assert {x["source"] for x in s["by_source"]} == {"rule", "llm_page"}

    @pytest.mark.asyncio
    async def test_returns_by_rule_from_db(self, pipeline_db):
        """端点 SELECT 必须带上 rule_id，并按规则聚合精确率。"""
        from api.review import get_review_stats

        await pipeline_db.execute(
            "INSERT INTO jobs (id, filename, status, pdf_path) "
            "VALUES ('job-rule', 't.pdf', 'review', '/tmp/t.pdf')"
        )
        for i, (rid, st) in enumerate(
            [("R1a", "confirmed"), ("R1a", "rejected"),
             ("R2", "confirmed"), (None, "pending")]
        ):
            await pipeline_db.execute(
                "INSERT INTO findings (job_id, page, type, severity, "
                "description, source, status, rule_id, created_at) VALUES "
                "('job-rule', 1, 'completeness', 'warning', ?, 'rule', ?, ?, "
                "datetime('now','localtime'))",
                (f"f-{i}", st, rid),
            )
        await pipeline_db.commit()

        s = await get_review_stats("job-rule")
        by = {x["rule_id"]: x for x in s["by_rule"]}
        assert by["R1a"]["decided"] == 2
        assert by["R1a"]["precision"] == 0.5
        assert by["R2"]["precision"] == 1.0
        assert by["unattributed"]["total"] == 1
