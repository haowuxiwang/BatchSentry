"""R121 / TODO 0-64：**已落库**的文档级事实不得逐页重复。

## 缺陷（实测，不是推演）

`4cffb358`（10 页）复核页上出现两张一模一样的卡片：

    第 5 页   completeness  「批生产记录缺少生产日期信息。」
    第 10 页  completeness  「批生产记录缺少生产日期信息。」

缺陷为真（10 页 `raw_html` 里没有任何一页有「生产日期」字段），但**报告了两遍**。
根因不是"没有聚合逻辑"，而是**聚合逻辑看不见它们**：
`reduce_document_level_facts`（CR-10）只跑在 Stage 3 的**内存** findings 上，
而 `llm_page` 在 Stage 2 每页完成时就已落库、不在那个列表里。

## 判据

1. 同一 job、同一条文档级事实（`document_fact_kind` 同组）、**跨页** ⇒ 收敛为 1 条，
   保留行改写成聚合摘要并挂 `guard_reason`（R120 起界面上可见）；
2. **同页**两条不合并 —— 那是「同页重复插入」这个**另一个缺陷**（历史数据，
   A9 之前产生），合并会把它的症状静默掩盖掉；
3. 已裁决（confirmed/rejected/corrected）的行**不动** —— 那是复核结论；
4. 规则层来源不动 —— 它已有 `reduce_completeness_noise` 的阈值治理；
5. 非文档级文案（如「第 5 页缺少签名」）不动。
"""
from __future__ import annotations

import pytest
import pytest_asyncio

from core.finding_noise import plan_document_level_collapse


def _row(fid, page, desc="批生产记录缺少生产日期信息。", *, status="pending",
         source="llm_page", ftype="completeness", severity="warning"):
    return {"id": fid, "page": page, "type": ftype, "severity": severity,
            "description": desc, "source": source, "status": status}


class TestPlanner:
    def test_cross_page_doc_fact_is_merged(self):
        plan = plan_document_level_collapse([_row(1590, 5), _row(1595, 10)])
        assert plan["delete_ids"] == [1595]
        assert set(plan["update"]) == {1590}
        cols = plan["update"][1590]
        assert "全份记录" in cols["description"], "保留行必须改写成聚合摘要"
        assert cols["severity"] == "info", "文档级事实是模板属性，与内存路径同一口径"
        assert "5、10" in cols["guard_reason"]
        assert plan["groups"]["missing_production_date"]["pages"] == [5, 10]

    def test_same_page_duplicate_is_not_merged(self):
        """同页重复是**另一个缺陷**（A9 之前的历史数据），不能被这里掩盖。"""
        plan = plan_document_level_collapse([_row(1, 5), _row(2, 5)])
        assert plan["update"] == {} and plan["delete_ids"] == []

    def test_single_row_is_noop(self):
        plan = plan_document_level_collapse([_row(1, 5)])
        assert plan["update"] == {} and plan["delete_ids"] == []

    def test_already_aggregated_row_is_not_remerged(self):
        """幂等（T9 实测）：摘要行不得被二次折叠 —— 重跑会重建 meta 丢成员页。"""
        summary = _row(1590, 5)
        summary["aggregate_meta"] = {
            "family": "missing_production_date", "count": 2,
            "members": [{"page": 5}, {"page": 10}],
        }
        plan = plan_document_level_collapse([summary, _row(1600, 15)])
        assert plan["update"] == {} and plan["delete_ids"] == []

    def test_reviewed_rows_are_untouched(self):
        """已裁决的行是复核结论 —— 聚合不得让它消失。"""
        plan = plan_document_level_collapse(
            [_row(1, 5, status="confirmed"), _row(2, 10, status="pending")]
        )
        assert plan["update"] == {}, "只剩 1 条 pending ⇒ 达不到门槛，不得合并"

    def test_confirmed_plus_two_pending_still_merges_pending_only(self):
        plan = plan_document_level_collapse([
            _row(1, 5, status="confirmed"),
            _row(2, 10), _row(3, 11),
        ])
        assert plan["delete_ids"] == [3]
        assert set(plan["update"]) == {2}
        assert 1 not in plan["update"], "已裁决那条不得被改写"

    def test_rule_source_is_untouched(self):
        plan = plan_document_level_collapse(
            [_row(1, 5, source="rule"), _row(2, 10, source="rule")]
        )
        assert plan["update"] == {} and plan["delete_ids"] == []

    def test_non_document_level_text_is_untouched(self):
        plan = plan_document_level_collapse([
            _row(1, 5, "第5页 缺少签名"),
            _row(2, 10, "第5页 缺少签名"),
        ])
        assert plan["update"] == {} and plan["delete_ids"] == []

    def test_existing_guard_reason_is_preserved(self):
        """保留行可能已有 R97 的降级理由 —— 合并**追加**，不得覆盖。

        实测 `4cffb358` p1/p8 的行就带着"文案为推测性表述 ⇒ 降级为待人工核对"。
        覆盖会让复核员看到 info 却不知道为什么（R120 刚把这条接上界面）。
        """
        rows = [_row(1, 5), _row(2, 10)]
        rows[0]["guard_reason"] = "文案为推测性表述 ⇒ 降级为待人工核对"
        plan = plan_document_level_collapse(rows)
        merged = plan["update"][1]["guard_reason"]
        assert "推测性表述" in merged, "原有理由被覆盖 —— 解释链断了"
        assert "已合并为 1 条" in merged

    def test_three_pages_collapse_to_one(self):
        plan = plan_document_level_collapse([_row(1, 5), _row(2, 10), _row(3, 11)])
        assert plan["delete_ids"] == [2, 3]
        assert plan["groups"]["missing_production_date"]["count"] == 3


# ─────────────────────────────────────────────────────────────────────────────
# DB 层：计划真的被执行（改保留行 + 删多余行 + 落审计）
# ─────────────────────────────────────────────────────────────────────────────

@pytest_asyncio.fixture
async def doc_db(tmp_path):
    import db.client as db_mod
    from config import config as _cfg

    orig = (_cfg["app"].database_path, _cfg["app"].output_dir, db_mod._db)
    _cfg["app"].database_path = str(tmp_path / "doc.db")
    _cfg["app"].output_dir = str(tmp_path / "output")
    db_mod._db = None
    try:
        db = await db_mod.get_db()
        await db.execute(
            "INSERT INTO jobs (id, filename, status, pdf_path) "
            "VALUES ('job-doc', 't.pdf', 'review', '/tmp/t.pdf')"
        )
        await db.commit()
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


async def _seed(db, page, desc, *, status="pending", source="llm_page"):
    await db.execute(
        "INSERT INTO findings (job_id, page, type, severity, description, "
        "source, status) VALUES ('job-doc', ?, 'completeness', 'warning', ?, ?, ?)",
        (page, desc, source, status),
    )


class TestPersistedLlmNoise:
    """R133：已落库 llm 行的同源噪声（Stage 3 内存护栏看不见这些行）。"""

    async def test_unfounded_self_review_is_deleted(self, doc_db):
        db = doc_db
        await db.execute(
            "INSERT INTO findings (job_id, page, type, severity, description, "
            "source, status) VALUES ('job-doc', 4, 'signature_unreadable', 'info', "
            "'签名辨认不可靠', 'rule', 'pending')")
        await db.execute(
            "INSERT INTO findings (job_id, page, type, severity, description, "
            "source, status) VALUES ('job-doc', 4, 'self_review', 'warning', "
            "'执行人与检查人均为同一人', 'llm_page', 'pending')")
        await db.commit()

        from core.pipeline.stage3_persisted import _suppress_persisted_llm_noise

        res = await _suppress_persisted_llm_noise(db, "job-doc")
        assert res["deleted"] == 1
        rows = [dict(r) for r in await (
            await db.execute("SELECT type, source FROM findings WHERE job_id='job-doc'")
        ).fetchall()]
        assert [r["type"] for r in rows] == ["signature_unreadable"]
        assert rows[0]["source"] == "rule", "只删 LLM 那条，规则层判据必须保留"

    async def test_deleted_noise_registered_in_suppression_ledger(self, doc_db):
        """T3-7：删除 ≠ 静默抑制 —— 必须同步登记 finding_suppressions。

        台账是"可回退、可抽检"的唯一依据；只删不登记 ⇒ 误抑永久不可见。
        """
        db = doc_db
        await db.execute(
            "INSERT INTO findings (job_id, page, type, severity, description, "
            "source, status) VALUES ('job-doc', 4, 'signature_unreadable', 'info', "
            "'签名辨认不可靠', 'rule', 'pending')")
        await db.execute(
            "INSERT INTO findings (job_id, page, type, severity, description, "
            "source, status) VALUES ('job-doc', 4, 'self_review', 'warning', "
            "'执行人与检查人均为同一人', 'llm_cross', 'pending')")
        await db.commit()

        from core.pipeline.stage3_persisted import _suppress_persisted_llm_noise

        assert (await _suppress_persisted_llm_noise(db, "job-doc"))["deleted"] == 1
        rows = [dict(r) for r in await (await db.execute(
            "SELECT job_id, page, type, description, source, reason, evidence "
            "FROM finding_suppressions WHERE job_id='job-doc'")).fetchall()]
        assert len(rows) == 1, "被删的 LLM 行必须留下抑制台账"
        s = rows[0]
        assert s["page"] == 4 and s["type"] == "self_review"
        assert s["source"] == "llm_cross", (
            "来源必须保留真实值 —— 用 llm_cross 钉住，落成默认 llm_page 即漂移"
        )
        assert s["description"] == "执行人与检查人均为同一人"
        assert s["reason"].strip() and "signature_unreadable" in s["reason"]
        import json as _json
        ev = _json.loads(s["evidence"])
        assert ev["rule"].endswith("_suppress_persisted_llm_noise")
        assert "finding_id" in ev

        # 幂等：重跑不再删、台账不重复（UNIQUE 索引 + INSERT OR IGNORE）
        assert (await _suppress_persisted_llm_noise(db, "job-doc"))["deleted"] == 0
        cur = await db.execute(
            "SELECT COUNT(*) AS n FROM finding_suppressions WHERE job_id='job-doc'")
        assert (await cur.fetchone())["n"] == 1

    async def test_same_literal_keeps_heaviest(self, doc_db):
        db = doc_db
        for ftype, sev, desc in (
            ("signature_time_anomaly", "warning", "复核日期 2015.6.03 早于检查人日期"),
            ("suspicious_date", "info", "复核日期 2015.6.03 早于 2000 年"),
        ):
            await db.execute(
                "INSERT INTO findings (job_id, page, type, severity, description, "
                "source, status) VALUES ('job-doc', 8, ?, ?, ?, 'llm_page', 'pending')",
                (ftype, sev, desc))
        await db.commit()

        from core.pipeline.stage3_persisted import _suppress_persisted_llm_noise

        res = await _suppress_persisted_llm_noise(db, "job-doc")
        assert res["deleted"] == 1
        kept = [dict(r) for r in await (
            await db.execute(
                "SELECT type, severity FROM findings WHERE job_id='job-doc'")
        ).fetchall()]
        assert [k["type"] for k in kept] == ["signature_time_anomaly"]
        assert kept[0]["severity"] == "warning", "保留更重的一条"

    async def test_rule_same_type_covers_llm_duplicate(self, doc_db):
        """规则层已在同页用同类型判据报过 ⇒ LLM 那条是同一处证据的第二张卡。"""
        db = doc_db
        for source, sev, desc in (
            ("rule", "info", "本文档日期年份出现 1 种读法（2015 ⇒ 2025 误读）"),
            ("llm_page", "info", "复核人日期2015.6.03早于当前年份超过10年"),
        ):
            await db.execute(
                "INSERT INTO findings (job_id, page, type, severity, description, "
                "source, status) VALUES ('job-doc', 8, 'suspicious_date', ?, ?, ?, "
                "'pending')",
                (sev, desc, source))
        await db.commit()

        from core.pipeline.stage3_persisted import _suppress_persisted_llm_noise

        res = await _suppress_persisted_llm_noise(db, "job-doc")
        assert res["deleted"] == 1
        rows = [dict(r) for r in await (
            await db.execute(
                "SELECT type, source FROM findings WHERE job_id='job-doc'")
        ).fetchall()]
        assert [r["source"] for r in rows] == ["rule"], "规则层判据必须保留"

    async def test_rule_other_type_does_not_suppress(self, doc_db):
        """`year_contradiction` 断言的是**关系**（两处年份相互矛盾），不是同一件事。"""
        db = doc_db
        await db.execute(
            "INSERT INTO findings (job_id, page, type, severity, description, "
            "source, status) VALUES ('job-doc', 8, 'year_contradiction', "
            "'warning', '同页事件年份矛盾', 'rule', 'pending')")
        await db.execute(
            "INSERT INTO findings (job_id, page, type, severity, description, "
            "source, status) VALUES ('job-doc', 8, 'suspicious_date', 'info', "
            "'复核日期 2015.6.03 早于 2000 年', 'llm_page', 'pending')")
        await db.commit()

        from core.pipeline.stage3_persisted import _suppress_persisted_llm_noise

        assert (await _suppress_persisted_llm_noise(db, "job-doc"))["deleted"] == 0

    async def test_rule_balance_row_removes_llm_duplicate(self, doc_db):
        """规则层已按领用/使用/损耗表判定 ⇒ LLM 对同表的描述是第二张卡。"""
        db = doc_db
        await db.execute(
            "INSERT INTO findings (job_id, page, type, severity, description, "
            "ocr_text, source, status) VALUES ('job-doc', 9, 'mass_balance', 'info', "
            "'使用数30 超过领用数20（手写读数…）', "
            "'balance_row=PE袋: 领用=20 使用=30 损耗=0', 'rule', 'pending')")
        await db.execute(
            "INSERT INTO findings (job_id, page, type, severity, description, "
            "source, status) VALUES ('job-doc', 9, 'mass_balance', 'info', "
            "'PE袋物料平衡数据异常，使用数可能大于领用数', 'llm_cross', 'pending')")
        await db.commit()

        from core.pipeline.stage3_persisted import _suppress_persisted_llm_noise

        assert (await _suppress_persisted_llm_noise(db, "job-doc"))["deleted"] == 1
        rows = [dict(r) for r in await (
            await db.execute(
                "SELECT source FROM findings WHERE job_id='job-doc'")
        ).fetchall()]
        assert [r["source"] for r in rows] == ["rule"]

    async def test_rule_balance_row_on_other_page_keeps_llm(self, doc_db):
        """不同页的平衡结论可能讲的是另一张表 ⇒ 不得跨页吞。"""
        db = doc_db
        await db.execute(
            "INSERT INTO findings (job_id, page, type, severity, description, "
            "ocr_text, source, status) VALUES ('job-doc', 9, 'mass_balance', 'info', "
            "'使用数30 超过领用数20', 'balance_row=PE袋', 'rule', 'pending')")
        await db.execute(
            "INSERT INTO findings (job_id, page, type, severity, description, "
            "source, status) VALUES ('job-doc', 4, 'mass_balance', 'info', "
            "'第4页 损耗原因需确认', 'llm_cross', 'pending')")
        await db.commit()

        from core.pipeline.stage3_persisted import _suppress_persisted_llm_noise

        assert (await _suppress_persisted_llm_noise(db, "job-doc"))["deleted"] == 0

    async def test_rule_aggregated_date_covers_cross_type(self, doc_db):
        """聚合行声明「日期类判定不可信」⇒ 同页 LLM 的另一日期类型是同源重复。

        实测 sy_r7 p8：规则层聚合出一条 `suspicious_date`（info），LLM 把同一处
        OCR 年份误读标成 `signature_time_anomaly`（warning）—— 旧判据只比"同页
        **同类型**"，压不住这两张卡。
        """
        db = doc_db
        await db.execute(
            "INSERT INTO findings (job_id, page, type, severity, description, "
            "ocr_text, source, status) VALUES ('job-doc', 8, 'suspicious_date', 'info', "
            "'本文档日期年份出现 2 种读法……日期类判定不可信', "
            "'aggregated kind=year_baseline_today count=1 years=[2000, 2015] pages=[8]', "
            "'rule', 'pending')")
        await db.execute(
            "INSERT INTO findings (job_id, page, type, severity, description, "
            "source, status) VALUES ('job-doc', 8, 'signature_time_anomaly', 'warning', "
            "'复核人签名日期（2015.6.03）早于检查人签名日期（2025.06.30）', "
            "'llm_page', 'pending')")
        await db.commit()

        from core.pipeline.stage3_persisted import _suppress_persisted_llm_noise

        assert (await _suppress_persisted_llm_noise(db, "job-doc"))["deleted"] == 1
        rows = [dict(r) for r in await (
            await db.execute(
                "SELECT source FROM findings WHERE job_id='job-doc'")
        ).fetchall()]
        assert [r["source"] for r in rows] == ["rule"], "规则层聚合行必须保留"

    async def test_rule_aggregated_date_covers_pages_from_page_list(self, doc_db):
        """聚合行落在 `page_list` 的首/任一页，其余页的 LLM 日期行同样收敛。"""
        db = doc_db
        await db.execute(
            "INSERT INTO findings (job_id, page, type, severity, description, "
            "ocr_text, source, status) VALUES ('job-doc', 2, 'suspicious_date', 'info', "
            "'日期类判定不可信', "
            "'aggregated kind=year_baseline_today count=2 years=[2015] pages=[2, 16]', "
            "'rule', 'pending')")
        await db.execute(
            "INSERT INTO findings (job_id, page, type, severity, description, "
            "source, status) VALUES ('job-doc', 16, 'suspicious_date', 'warning', "
            "'复核日期2015.6.03早于当前年份超过10年', 'llm_page', 'pending')")
        await db.commit()

        from core.pipeline.stage3_persisted import _suppress_persisted_llm_noise

        assert (await _suppress_persisted_llm_noise(db, "job-doc"))["deleted"] == 1

    async def test_rule_unreadable_completeness_covers_same_label(self, doc_db):
        """B12-9：规则层已判同栏「只识别到日期」⇒ LLM 同栏 completeness 是第二张卡。

        实测 r12/r13 p12：规则层 `completeness`+`unreadable` 进核对集，
        LLM 仍以 warning 说同一件事留在主清单。判据只到精确同类型 + 同栏名。
        """
        db = doc_db
        await db.execute(
            "INSERT INTO findings (job_id, page, type, severity, description, "
            "ocr_text, evidence_strength, source, status) VALUES "
            "('job-doc', 12, 'completeness', 'info', "
            "'第12页 「负责人」栏只识别到日期（2015.07.21），没有签名姓名', "
            "'label=负责人 date_only=1', 'unreadable', 'rule', 'pending')")
        await db.execute(
            "INSERT INTO findings (job_id, page, type, severity, description, "
            "source, status) VALUES ('job-doc', 12, 'completeness', 'warning', "
            "'工序负责人签名栏有日期但无签名人姓名。', 'llm_page', 'pending')")
        await db.commit()

        from core.pipeline.stage3_persisted import _suppress_persisted_llm_noise

        assert (await _suppress_persisted_llm_noise(db, "job-doc"))["deleted"] == 1
        rows = [dict(r) for r in await (
            await db.execute(
                "SELECT source FROM findings WHERE job_id='job-doc'")
        ).fetchall()]
        assert [r["source"] for r in rows] == ["rule"], "规则层的诚实判据必须保留"

    async def test_rule_unreadable_completeness_other_label_keeps_llm(self, doc_db):
        """反向控制：规则层说的是**另一栏**（接料者）⇒ 不得吞掉负责人的 LLM 条目。"""
        db = doc_db
        await db.execute(
            "INSERT INTO findings (job_id, page, type, severity, description, "
            "ocr_text, evidence_strength, source, status) VALUES "
            "('job-doc', 5, 'completeness', 'info', "
            "'第5页 「接料者」栏只识别到日期（09:50），没有签名姓名', "
            "'label=接料者 date_only=1', 'unreadable', 'rule', 'pending')")
        await db.execute(
            "INSERT INTO findings (job_id, page, type, severity, description, "
            "source, status) VALUES ('job-doc', 5, 'completeness', 'warning', "
            "'工序负责人签名栏有日期但无签名人姓名。', 'llm_page', 'pending')")
        await db.commit()

        from core.pipeline.stage3_persisted import _suppress_persisted_llm_noise

        assert (await _suppress_persisted_llm_noise(db, "job-doc"))["deleted"] == 0

    async def test_rule_readable_completeness_does_not_suppress(self, doc_db):
        """反向控制：规则层**没判**证据不足（`evidence_strength` 为空）⇒ 不压 LLM。"""
        db = doc_db
        await db.execute(
            "INSERT INTO findings (job_id, page, type, severity, description, "
            "ocr_text, source, status) VALUES ('job-doc', 12, 'completeness', "
            "'warning', '第12页 「负责人」栏签名缺失', "
            "'label=负责人 date_only=1', 'rule', 'pending')")
        await db.execute(
            "INSERT INTO findings (job_id, page, type, severity, description, "
            "source, status) VALUES ('job-doc', 12, 'completeness', 'warning', "
            "'工序负责人签名栏有日期但无签名人姓名。', 'llm_page', 'pending')")
        await db.commit()

        from core.pipeline.stage3_persisted import _suppress_persisted_llm_noise

        assert (await _suppress_persisted_llm_noise(db, "job-doc"))["deleted"] == 0

    async def test_rule_unreadable_completeness_does_not_touch_signature_type(
        self, doc_db
    ):
        """反向控制：不套类型族 —— `signature_time_anomaly` 是另一个缺陷，不得被吞。"""
        db = doc_db
        await db.execute(
            "INSERT INTO findings (job_id, page, type, severity, description, "
            "ocr_text, evidence_strength, source, status) VALUES "
            "('job-doc', 12, 'completeness', 'info', "
            "'第12页 「负责人」栏只识别到日期（2015.07.21），没有签名姓名', "
            "'label=负责人 date_only=1', 'unreadable', 'rule', 'pending')")
        await db.execute(
            "INSERT INTO findings (job_id, page, type, severity, description, "
            "source, status) VALUES ('job-doc', 12, 'signature_time_anomaly', "
            "'warning', '工序负责人签名日期 2015.07.21 缺失，早于生产日期，时间逻辑异常。', "
            "'llm_cross', 'pending')")
        await db.commit()

        from core.pipeline.stage3_persisted import _suppress_persisted_llm_noise

        assert (await _suppress_persisted_llm_noise(db, "job-doc"))["deleted"] == 0

    async def test_rule_unreadable_completeness_other_subject_keeps_llm(self, doc_db):
        """反向控制：同页同栏名，但 LLM 说的是**批号**不是签名 ⇒ 不得吞。"""
        db = doc_db
        await db.execute(
            "INSERT INTO findings (job_id, page, type, severity, description, "
            "ocr_text, evidence_strength, source, status) VALUES "
            "('job-doc', 12, 'completeness', 'info', "
            "'第12页 「负责人」栏只识别到日期（2015.07.21），没有签名姓名', "
            "'label=负责人 date_only=1', 'unreadable', 'rule', 'pending')")
        await db.execute(
            "INSERT INTO findings (job_id, page, type, severity, description, "
            "source, status) VALUES ('job-doc', 12, 'completeness', 'warning', "
            "'工序负责人栏批号 93570111 缺失。', 'llm_page', 'pending')")
        await db.commit()

        from core.pipeline.stage3_persisted import _suppress_persisted_llm_noise

        assert (await _suppress_persisted_llm_noise(db, "job-doc"))["deleted"] == 0

    async def test_rule_unreadable_completeness_label_alias(self, doc_db):
        """栏名书写别名：规则层「QC批准/日期」⇒ 也认 LLM 的「QC批准人」。"""
        db = doc_db
        await db.execute(
            "INSERT INTO findings (job_id, page, type, severity, description, "
            "ocr_text, evidence_strength, source, status) VALUES "
            "('job-doc', 29, 'completeness', 'info', "
            "'第29页 「QC批准/日期」栏只识别到日期（2025.02.21），没有签名姓名', "
            "'label=QC批准/日期 date_only=1', 'unreadable', 'rule', 'pending')")
        await db.execute(
            "INSERT INTO findings (job_id, page, type, severity, description, "
            "source, status) VALUES ('job-doc', 29, 'completeness', 'warning', "
            "'QC批准人签名栏为空，仅填写了日期。', 'llm_page', 'pending')")
        await db.commit()

        from core.pipeline.stage3_persisted import _suppress_persisted_llm_noise

        assert (await _suppress_persisted_llm_noise(db, "job-doc"))["deleted"] == 1

    async def test_rule_unreadable_completeness_signature_prev_clause(self, doc_db):
        """实测 r14 p12 原话：签名在逗号前、缺陷在逗号后 ⇒ 仍算同一处。

        首版判据要求三元组落在**同一分句**，于是在真实文案上漏判；缺陷分句
        「负责人姓名缺失」自带栏名，签名由紧邻前一分句提供，属同一栏的描述。
        """
        db = doc_db
        await db.execute(
            "INSERT INTO findings (job_id, page, type, severity, description, "
            "ocr_text, evidence_strength, source, status) VALUES "
            "('job-doc', 12, 'completeness', 'info', "
            "'第12页 「负责人」栏只识别到日期（2015.07.21），没有签名姓名', "
            "'label=负责人 date_only=1', 'unreadable', 'rule', 'pending')")
        await db.execute(
            "INSERT INTO findings (job_id, page, type, severity, description, "
            "source, status) VALUES ('job-doc', 12, 'completeness', 'warning', "
            "'工序负责人检查签名栏中，负责人姓名缺失。', 'llm_page', 'pending')")
        await db.commit()

        from core.pipeline.stage3_persisted import _suppress_persisted_llm_noise

        assert (await _suppress_persisted_llm_noise(db, "job-doc"))["deleted"] == 1

    async def test_rule_unreadable_completeness_label_with_space(self, doc_db):
        """实测 r14 p30 原话：LLM 写「QC 批准人」（带空格）⇒ 归一后仍认别名。"""
        db = doc_db
        await db.execute(
            "INSERT INTO findings (job_id, page, type, severity, description, "
            "ocr_text, evidence_strength, source, status) VALUES "
            "('job-doc', 30, 'completeness', 'info', "
            "'第30页 「QC批准/日期」栏只识别到日期（2025.02.21），没有签名姓名', "
            "'label=QC批准/日期 date_only=1', 'unreadable', 'rule', 'pending')")
        await db.execute(
            "INSERT INTO findings (job_id, page, type, severity, description, "
            "source, status) VALUES ('job-doc', 30, 'completeness', 'warning', "
            "'QC 批准人签名栏日期存在但签名人姓名缺失。', 'llm_page', 'pending')")
        await db.commit()

        from core.pipeline.stage3_persisted import _suppress_persisted_llm_noise

        assert (await _suppress_persisted_llm_noise(db, "job-doc"))["deleted"] == 1

    async def test_rule_unreadable_completeness_sentence_binding(self, doc_db):
        """反向控制：另一栏的真缺陷不得被首页标签连坐。

        「QC批准人签名齐全，复核人签名缺失」里，有缺陷断言的分句带的是**别的**
        栏名（复核人）⇒ 不得被首页标签连坐吞掉。
        """
        db = doc_db
        await db.execute(
            "INSERT INTO findings (job_id, page, type, severity, description, "
            "ocr_text, evidence_strength, source, status) VALUES "
            "('job-doc', 29, 'completeness', 'info', "
            "'第29页 「QC批准/日期」栏只识别到日期（2025.02.21），没有签名姓名', "
            "'label=QC批准/日期 date_only=1', 'unreadable', 'rule', 'pending')")
        await db.execute(
            "INSERT INTO findings (job_id, page, type, severity, description, "
            "source, status) VALUES ('job-doc', 29, 'completeness', 'warning', "
            "'QC批准人签名齐全，复核人签名缺失。', 'llm_page', 'pending')")
        await db.commit()

        from core.pipeline.stage3_persisted import _suppress_persisted_llm_noise

        assert (await _suppress_persisted_llm_noise(db, "job-doc"))["deleted"] == 0

    async def test_no_rows_is_noop(self, doc_db):
        from core.pipeline.stage3_persisted import _suppress_persisted_llm_noise

        assert (await _suppress_persisted_llm_noise(doc_db, "job-doc"))["deleted"] == 0


class TestPersistedVerdictFence:
    """R141 P1：T3-7 折叠删行不得触碰已裁决行（SELECT 围栏 + DELETE 兜底）。

    已 confirmed/rejected 的人工裁决是复核结论（审计证据）；折叠是噪声治理，
    方向上绝不能删复核结论 —— 两道围栏各有一条判别力用例钉住。
    """

    @pytest.mark.parametrize("verdict", ["confirmed", "rejected"])
    async def test_adjudicated_row_survives_select_fence(self, doc_db, verdict):
        """满足折叠判据但已裁决 ⇒ 不进计划、不删行、也不登记抑制台账。"""
        db = doc_db
        await db.execute(
            "INSERT INTO findings (job_id, page, type, severity, description, "
            "source, status) VALUES ('job-doc', 4, 'signature_unreadable', 'info', "
            "'签名辨认不可靠', 'rule', 'pending')")
        await db.execute(
            "INSERT INTO findings (job_id, page, type, severity, description, "
            "source, status, reviewer_note) VALUES ('job-doc', 4, 'self_review', "
            "'warning', '执行人与检查人均为同一人', 'llm_page', ?, "
            "'人工裁决理由（合成占位）')",
            (verdict,))
        await db.commit()

        from core.pipeline.stage3_persisted import _suppress_persisted_llm_noise

        res = await _suppress_persisted_llm_noise(db, "job-doc")
        assert res["deleted"] == 0, "已裁决行不得进入折叠计划（SELECT 缺 pending 围栏）"
        cur = await db.execute(
            "SELECT status FROM findings WHERE job_id='job-doc' AND type='self_review'")
        row = await cur.fetchone()
        assert row is not None and row["status"] == verdict, "人工裁决行被折叠删除"
        cur = await db.execute(
            "SELECT COUNT(*) AS n FROM finding_suppressions WHERE job_id='job-doc'")
        assert (await cur.fetchone())["n"] == 0, "不进计划 ⇒ 也不得登记抑制台账"

    async def test_delete_fence_blocks_verdict_racing_in(self, doc_db, monkeypatch):
        """SELECT 后、DELETE 前插入人工裁决 ⇒ SQL 兜底必须保住该行。

        SELECT 围栏挡不住这个时序（计划时该行还是 pending）；靠的是 DELETE
        自带的 status='pending' 条件（与文档级折叠「SQL 再挡一次」同一纪律）。
        注入点：首条抑制台账 INSERT 执行前，模拟复核员在共享连接上确认该行。
        """
        db = doc_db
        await db.execute(
            "INSERT INTO findings (job_id, page, type, severity, description, "
            "source, status) VALUES ('job-doc', 4, 'signature_unreadable', 'info', "
            "'签名辨认不可靠', 'rule', 'pending')")
        await db.execute(
            "INSERT INTO findings (job_id, page, type, severity, description, "
            "source, status) VALUES ('job-doc', 4, 'self_review', 'warning', "
            "'执行人与检查人均为同一人', 'llm_page', 'pending')")
        await db.commit()

        from core.rules.spec_guard import SUPPRESSION_INSERT_SQL
        from core.pipeline.stage3_persisted import _suppress_persisted_llm_noise

        orig_execute = db.execute
        raced = False

        async def _execute_with_race(sql, *args, **kwargs):
            nonlocal raced
            if not raced and sql == SUPPRESSION_INSERT_SQL:
                raced = True
                # 模拟：台账登记前一刻，复核员确认了该行（先行提交）。
                await orig_execute(
                    "UPDATE findings SET status='confirmed', "
                    "reviewer_note='人工确认（合成占位）' "
                    "WHERE job_id='job-doc' AND type='self_review'")
                await db.commit()
            return await orig_execute(sql, *args, **kwargs)

        monkeypatch.setattr(db, "execute", _execute_with_race)
        await _suppress_persisted_llm_noise(db, "job-doc")

        cur = await db.execute(
            "SELECT status FROM findings WHERE job_id='job-doc' AND type='self_review'")
        row = await cur.fetchone()
        assert row is not None, "计划与执行之间被确认的行遭删除 —— DELETE 缺 pending 兜底"
        assert row["status"] == "confirmed"
        # 台账登记逻辑保持：进了计划就留痕（可回退、可抽检），不因围栏而丢失。
        cur = await db.execute(
            "SELECT COUNT(*) AS n FROM finding_suppressions WHERE job_id='job-doc'")
        assert (await cur.fetchone())["n"] == 1


class TestPersistedCollapse:
    async def test_rows_are_merged_in_the_database(self, doc_db):
        db = doc_db
        await _seed(db, 5, "批生产记录缺少生产日期信息。")
        await _seed(db, 10, "批生产记录缺少生产日期信息。")
        await db.commit()

        from core.pipeline.stage3_persisted import _collapse_persisted_document_facts

        plan = await _collapse_persisted_document_facts(db, "job-doc")
        assert plan["delete_ids"], "计划为空 —— 后面查库的断言会变成空转"

        rows = [dict(r) for r in await (
            await db.execute(
                "SELECT id, page, severity, description, guard_reason FROM findings "
                "WHERE job_id='job-doc'"
            )
        ).fetchall()]
        assert len(rows) == 1, f"应只剩 1 条，实际 {len(rows)} 条"
        kept = rows[0]
        assert kept["page"] == 5, "保留最早出现的那条（页序稳定，便于复核定位）"
        assert kept["severity"] == "info"
        assert "全份记录" in kept["description"]
        assert "5、10" in (kept["guard_reason"] or "")

        audit = [dict(r) for r in await (
            await db.execute(
                "SELECT action, detail FROM audit_log WHERE job_id='job-doc' "
                "AND action='findings_doc_level_collapsed'"
            )
        ).fetchall()]
        assert audit, "合并必须落审计（GMP 可追溯「为什么少了一条」）"
        assert "missing_production_date" in audit[0]["detail"]

    async def test_confirmed_row_survives_the_pass(self, doc_db):
        db = doc_db
        await _seed(db, 5, "批生产记录缺少生产日期信息。", status="confirmed")
        await _seed(db, 10, "批生产记录缺少生产日期信息。")
        await _seed(db, 11, "批生产记录缺少生产日期信息。")
        await db.commit()

        from core.pipeline.stage3_persisted import _collapse_persisted_document_facts

        await _collapse_persisted_document_facts(db, "job-doc")

        rows = [dict(r) for r in await (
            await db.execute("SELECT page, status FROM findings WHERE job_id='job-doc'")
        ).fetchall()]
        assert len(rows) == 2, f"应剩「已裁决 1 + 合并后 1」，实际 {rows}"
        assert {r["status"] for r in rows} == {"confirmed", "pending"}

    async def test_noop_when_nothing_to_merge(self, doc_db):
        db = doc_db
        await _seed(db, 5, "第5页 缺少签名")
        await _seed(db, 10, "第10页 缺少复核人")
        await db.commit()

        from core.pipeline.stage3_persisted import _collapse_persisted_document_facts

        plan = await _collapse_persisted_document_facts(db, "job-doc")
        assert plan["update"] == {}
        n = (await (await db.execute(
            "SELECT COUNT(*) FROM findings WHERE job_id='job-doc'")).fetchone())[0]
        assert n == 2, "不该动无关条目"


# ─────────────────────────────────────────────────────────────────────────────
# 管道层：**stage3 真的会调用它**（判据写好了但没接线 = R105 形态）
# ─────────────────────────────────────────────────────────────────────────────

async def _seed_job(db, job_id: str, pages: list[int]) -> None:
    import json as _json

    await db.execute(
        "INSERT INTO jobs (id, filename, status, pdf_path) VALUES (?, 't.pdf', 'analyzing', '/tmp/t.pdf')",
        (job_id,),
    )
    for pg in pages:
        await db.execute(
            "INSERT INTO page_cache (job_id, page, raw_html, structured_json) "
            "VALUES (?, ?, ?, ?)",
            (job_id, pg, "<p>x</p>",
             _json.dumps({"page_info": {}, "steps": [], "findings": [],
                          "overall_confidence": "high"}, ensure_ascii=False)),
        )
    await db.commit()


async def _run_stage3(db, job_id: str) -> None:
    import time as _time
    from unittest.mock import AsyncMock, patch

    from core.pipeline import _run_stage3_cross_analysis

    with patch("core.rules._llm_fallback_check", new=AsyncMock(return_value=[])), \
            patch("core.rules._llm_based_check", new=AsyncMock(return_value=[])), \
            patch("core.pipeline._is_cancelled", new=AsyncMock(return_value=False)):
        await _run_stage3_cross_analysis(db, job_id, 100, 200, [], _time.time())


class TestPipelineWiring:
    """`TestPersistedCollapse` 直接调 helper ⇒ 即使 stage3 不调用它，那些用例照样绿。

    变异 M5（把调用点删掉）实测**没有被抓住**，正是这个原因。本类补上：
    真跑 `_run_stage3_cross_analysis`，再查 findings 表。
    """

    async def test_stage3_merges_persisted_duplicates(self, doc_db):
        db = doc_db
        await _seed_job(db, "job-pipe", [5, 10])
        await db.execute(
            "INSERT INTO findings (job_id, page, type, severity, description, "
            "source, status) VALUES "
            "('job-pipe', 5, 'completeness', 'warning', '批生产记录缺少生产日期信息。', 'llm_page', 'pending')"
        )
        await db.execute(
            "INSERT INTO findings (job_id, page, type, severity, description, "
            "source, status) VALUES "
            "('job-pipe', 10, 'completeness', 'warning', '批生产记录缺少生产日期信息。', 'llm_page', 'pending')"
        )
        await db.commit()

        await _run_stage3(db, "job-pipe")

        rows = [dict(r) for r in await (
            await db.execute(
                "SELECT page, severity, description, guard_reason FROM findings "
                "WHERE job_id='job-pipe' AND source='llm_page' AND type='completeness'"
            )
        ).fetchall()]
        assert len(rows) == 1, f"stage3 跑完应只剩 1 条，实际 {rows}"
        assert "全份记录" in rows[0]["description"]
        assert "5、10" in (rows[0]["guard_reason"] or "")
