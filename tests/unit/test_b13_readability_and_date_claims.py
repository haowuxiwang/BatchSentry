"""B13：可读性分族聚合（unreadable ≠ missing）与日期先后断言自证校验。"""
from __future__ import annotations

from core.date_claim_guard import strip_contradictory_date_claims
from core.finding_quality import (
    aggregate_scope,
    is_document_scope,
    is_readability_summary,
)
from core.readability import (
    FAMILY_CHECKBOX,
    FAMILY_DATE_WITHOUT_SIGNATURE,
    FAMILY_SIGNATURE,
    readability_family,
    reduce_readability_noise,
)


def _f(page, desc, *, marker="", ftype="completeness", strength="unreadable"):
    return {
        "page": page,
        "type": ftype,
        "severity": "info",
        "description": desc,
        "ocr_text": marker,
        "operator": "",
        "source": "rule",
        "evidence_strength": strength,
    }


class TestReadabilityFamily:
    def test_checkbox(self):
        f = _f(3, "第3页 检查项「X」勾选状态无法识别（手绘勾选）",
               marker="item=X selected=无法识别")
        assert readability_family(f) == FAMILY_CHECKBOX

    def test_checkbox_marker_only(self):
        """结构化标记优先：描述改写不影响分族。"""
        f = _f(3, "某选项不可信", marker="item=X selected=无法识别 marker=□")
        assert readability_family(f) == FAMILY_CHECKBOX

    def test_date_without_signature(self):
        f = _f(8, "第8页 「操作者」栏只识别到日期（2025.01.01），没有签名姓名")
        assert readability_family(f) == FAMILY_DATE_WITHOUT_SIGNATURE

    def test_signature_unreadable_type(self):
        f = _f(9, "签名辨认不可靠", ftype="signature_unreadable", strength=None)
        assert readability_family(f) == FAMILY_SIGNATURE

    def test_param_readout_not_family(self):
        """参数读数逐条证据不同 → 不聚合（保守）。"""
        assert readability_family(_f(4, "读数无法识别", marker="value=?")) is None

    def test_readable_absent_not_family(self):
        assert readability_family(_f(4, "勾选状态无法识别", strength="absent")) is None

    def test_aggregated_skipped(self):
        f = _f(4, "勾选状态无法识别", marker="selected=无法识别")
        f["aggregated"] = True
        assert readability_family(f) is None


class TestReduceReadability:
    def test_groups_and_preserves_members(self):
        items = (
            [_f(p, "勾选无法识别", marker="selected=无法识别") for p in (1, 2, 3)]
            + [_f(p, "只识别到日期（2025.01.01），没有签名姓名") for p in (4, 5, 6)]
        )
        kept, rep = reduce_readability_noise(items)
        assert set(rep["aggregated"]) == {FAMILY_CHECKBOX, FAMILY_DATE_WITHOUT_SIGNATURE}
        assert rep["aggregated_total"] == 6
        assert len(kept) == 2
        for s in kept:
            assert s["aggregated"] is True
            assert s["severity"] == "info"
            # 摘要仍留在核对集：绝不回流主清单
            assert s["evidence_strength"] == "unreadable"
            assert s["aggregate_meta"]["scope"] == "document"
            assert s["aggregate_meta"]["readability"] is True
            assert is_readability_summary(s)
        assert sorted(p for s in kept for p in s["page_list"]) == [1, 2, 3, 4, 5, 6]

    def test_below_threshold_kept_as_is(self):
        items = [_f(p, "勾选无法识别", marker="selected=无法识别") for p in (1, 2)]
        kept, rep = reduce_readability_noise(items)
        assert kept == items and rep["aggregated"] == {}

    def test_input_not_mutated_and_idempotent(self):
        items = [_f(p, "勾选无法识别", marker="selected=无法识别") for p in (1, 2, 3)]
        snapshot = [dict(f) for f in items]
        once, _ = reduce_readability_noise(items)
        assert items == snapshot
        twice, rep2 = reduce_readability_noise(once)
        assert twice == once and rep2["aggregated"] == {}


class TestDateClaimGuard:
    def test_contradiction_stripped(self):
        desc = (
            "记录发放人签字日期（2020.01.17）早于批量生产记录的生产日期（2015.01.20），"
            "属文件版本错误。"
        )
        cleaned, reasons = strip_contradictory_date_claims(desc)
        assert cleaned == ""
        assert reasons and "矛盾" in reasons[0]

    def test_valid_claim_untouched(self):
        desc = "记录发放人签字日期（2015.01.17）早于生产日期（2020.01.20）。"
        cleaned, reasons = strip_contradictory_date_claims(desc)
        assert cleaned == desc and reasons == []

    def test_negated_claim(self):
        bad = "A（2015.01.01）不早于B（2020.01.01）。"
        cleaned, reasons = strip_contradictory_date_claims(bad)
        assert reasons and cleaned == ""
        ok = "A（2020.01.01）不早于B（2015.01.01）。"
        assert strip_contradictory_date_claims(ok) == (ok, [])

    def test_same_date_early_claim_is_contradiction(self):
        desc = "A（2020.01.01）早于B（2020.01.01）。"
        cleaned, reasons = strip_contradictory_date_claims(desc)
        assert reasons and cleaned == ""

    def test_single_date_untouched(self):
        desc = "生产日期（2015.01.20）早于本次复核。"
        assert strip_contradictory_date_claims(desc) == (desc, [])

    def test_only_offending_sentence_dropped(self):
        desc = "批号 A 与 B 不一致。发放日期（2020.01.17）早于生产日期（2015.01.20）。"
        cleaned, reasons = strip_contradictory_date_claims(desc)
        assert cleaned == "批号 A 与 B 不一致。"
        assert reasons

    def test_no_text(self):
        assert strip_contradictory_date_claims("") == ("", [])


class TestAggregateScopeHelpers:
    def test_scope_from_dict_and_json(self):
        assert aggregate_scope({"scope": "document"}) == "document"
        assert aggregate_scope('{"scope": "page"}') == "page"
        assert aggregate_scope('{"broken"') is None
        assert aggregate_scope(None) is None

    def test_document_scope(self):
        assert is_document_scope({"aggregate_meta": {"scope": "document"}})
        assert not is_document_scope({"aggregate_meta": {"scope": "page"}})
        assert not is_document_scope({})

    def test_historical_summary_without_scope(self):
        """历史行（W1 早期/自指摘要）没有 scope 键，按 ocr_text 机器前缀判定。"""
        hist = {"aggregated": True,
                "ocr_text": "aggregated kind=handwritten count=68 pages=[1, 2, 3]"}
        assert is_document_scope(hist)
        hist_meta = {"aggregated": True, "ocr_text": "aggregated kind=reviewer count=9",
                     "aggregate_meta": {"family": "reviewer", "count": 9}}
        assert is_document_scope(hist_meta)
        page = {"aggregated": True,
                "ocr_text": "aggregated scope=page kind=reviewer page=5 count=3"}
        assert not is_document_scope(page)


class TestApplyReviewDateClaim:
    """apply_review（落库唯一写路径）对日期断言的收口。"""

    def test_whole_description_contradiction_suppressed(self):
        from core.rules.llm_finding_guard import apply_review

        f = {
            "page": 2, "type": "doc_version", "severity": "warning",
            "description": (
                "记录发放人签字日期（2020.01.17）早于批量生产记录的生产日期（2015.01.20）。"
            ),
            "ocr_text": "", "source": "llm_page",
        }
        out, suppressed = apply_review([f])
        assert out == []
        assert suppressed and suppressed[0]["evidence"]["guard_layer"] == "L3-date-claim"

    def test_partial_description_keeps_valid_sentence(self):
        from core.rules.llm_finding_guard import apply_review

        f = {
            "page": 2, "type": "doc_version", "severity": "warning",
            "description": (
                "批号 A 与 B 不一致。"
                "发放日期（2020.01.17）早于生产日期（2015.01.20）。"
            ),
            "ocr_text": "", "source": "llm_page",
        }
        out, suppressed = apply_review([f])
        assert len(out) == 1
        assert out[0]["description"].startswith("批号 A 与 B 不一致。")
        assert "日期" in out[0]["guard_reason"]
        assert suppressed == []

    def test_rule_source_is_not_rewritten(self):
        from core.rules.llm_finding_guard import apply_review

        f = {
            "page": 2, "type": "doc_version", "severity": "warning",
            "description": "发放日期（2020.01.17）早于生产日期（2015.01.20）。",
            "ocr_text": "", "source": "rule",
        }
        out, _ = apply_review([f])
        assert out[0]["description"] == f["description"]


class TestReportDocumentScope:
    def test_document_scope_has_its_own_section(self):
        from api.report import _generate_markdown

        job = {
            "id": "job-1", "filename": "record.pdf", "status": "review",
            "total_pages": 10, "created_at": "2026-01-01 00:00",
        }
        doc = {
            "id": 9, "page": 5, "type": "completeness", "severity": "info",
            "source": "rule", "status": "pending",
            "description": "全份记录共 9 处可读性提示：勾选/手绘标记无法判读。",
            "evidence_strength": "unreadable",
            "aggregate_meta": {
                "scope": "document", "readability": True, "count": 9,
                "pages": [1, 2], "members": [],
            },
        }
        md = _generate_markdown(job, [doc], total_pages=10)
        assert "### 全份记录（跨页汇总，不计入单页）" in md
        assert "可读性提示，不计为记录缺陷" in md
        # 不得按"第5页"归因
        assert "**第5页**" not in md
        # 摘要也不再混进「需人工核对」附录
        assert "## 需人工核对" not in md
