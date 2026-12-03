"""core/finding_noise.py 单测（M2 + R1 降噪）。

覆盖：结构性 kind 识别、抽取不确定降级、文档级聚合阈值、非目标类型零改动、
报告字段与确定性；R1 自指元噪声的分组/聚合/幂等/不丢信息；并锁定 rule_doc 的
标记与文案契约（防止降噪静默失效）。
"""
from __future__ import annotations

from pathlib import Path

import pytest

from core.finding_noise import (
    STRUCTURAL_MARKERS,
    SELF_REFERENTIAL_TYPES,
    _SELF_REF_MARKERS,
    reduce_completeness_noise,
    reduce_self_referential_noise,
    self_referential_kind,
    structural_kind,
)

_REPO = Path(__file__).resolve().parents[2]


def _c(page: int, ocr_text: str, severity: str = "warning") -> dict:
    return {"page": page, "type": "completeness", "severity": severity,
            "description": "x", "ocr_text": ocr_text, "source": "rule"}


class TestStructuralKind:
    @pytest.mark.parametrize("marker,kind", [
        ("step_no=1 time=空", "time"),
        ("step_no=1 operator=空", "operator"),
        ("step_no=1 reviewer=空", "reviewer"),
        ("step_no=1 qa=空", "qa"),
    ])
    def test_markers(self, marker, kind):
        assert structural_kind(_c(1, marker)) == kind

    def test_non_completeness_is_none(self):
        f = {"type": "time_reversal", "ocr_text": "step_no=1 time=空"}
        assert structural_kind(f) is None

    def test_completeness_without_marker_is_none(self):
        assert structural_kind(_c(1, "其它说明")) is None

    def test_missing_ocr_text_is_none(self):
        assert structural_kind({"type": "completeness"}) is None


class TestPassThrough:
    def test_non_structural_untouched(self):
        other = {"page": 1, "type": "time_reversal", "severity": "critical",
                 "description": "y", "ocr_text": "", "source": "rule"}
        kept, rep = reduce_completeness_noise([other], total_pages=5)
        assert kept == [other]
        assert rep["aggregated_total"] == 0 and rep["downgraded_extraction_uncertain"] == 0

    def test_small_group_not_aggregated(self):
        items = [_c(p, "step_no=1 time=空") for p in range(1, 5)]
        kept, rep = reduce_completeness_noise(items, total_pages=10)
        assert len(kept) == 4 and rep["aggregated"] == {}


class TestExtractionDowngrade:
    def test_time_warning_on_flagged_page_downgraded(self):
        items = [_c(1, "step_no=1 time=空", "warning")]
        kept, rep = reduce_completeness_noise(
            items, flagged_pages={1}, total_pages=10)
        assert kept[0]["severity"] == "info"
        assert kept[0]["extraction_uncertain"] is True
        assert rep["downgraded_extraction_uncertain"] == 1

    def test_time_on_unflagged_page_not_downgraded(self):
        items = [_c(1, "step_no=1 time=空", "warning")]
        kept, _ = reduce_completeness_noise(items, flagged_pages={2}, total_pages=10)
        assert kept[0]["severity"] == "warning"
        assert "extraction_uncertain" not in kept[0]

    def test_non_extraction_kind_not_downgraded(self):
        items = [_c(1, "step_no=1 operator=空", "warning")]
        kept, rep = reduce_completeness_noise(
            items, flagged_pages={1}, total_pages=10)
        assert kept[0]["severity"] == "warning"
        assert rep["downgraded_extraction_uncertain"] == 0

    def test_originals_not_mutated(self):
        original = _c(1, "step_no=1 time=空", "warning")
        reduce_completeness_noise([original], flagged_pages={1}, total_pages=10)
        assert original["severity"] == "warning"  # 不可变


class TestAggregation:
    def test_pervasive_kind_aggregated(self):
        # 10 条覆盖 5 页 / 共 5 页 → 条数≥8 且广度≥30%
        items = [_c(p, "step_no=1 time=空") for p in [1, 1, 2, 2, 3, 3, 4, 4, 5, 5]]
        kept, rep = reduce_completeness_noise(items, total_pages=5)
        comp = [f for f in kept if f["type"] == "completeness"]
        assert len(comp) == 1 and comp[0]["aggregated"] is True
        assert comp[0]["page_list"] == [1, 2, 3, 4, 5]
        assert "10 处" in comp[0]["description"]
        assert rep["aggregated"]["time"]["count"] == 10

    def test_below_page_ratio_merged_on_same_page(self):
        # 10 条集中在 1 页 → 不满足整单广度门槛，但同页重复 ≥2 ⇒ 同页合并。
        items = [_c(1, "step_no=1 time=空") for _ in range(10)]
        kept, rep = reduce_completeness_noise(items, total_pages=10)
        assert rep["aggregated"] == {}
        assert rep["page_merged"]["time"] == {1: 10}
        assert len(kept) == 1 and kept[0]["aggregated"] is True

    def test_sparse_pages_kept_individual(self):
        # 10 条分散在 10 页 / 共 100 页（10% < 20%）⇒ 整单与同页都不触发。
        items = [_c(p, "step_no=1 time=空") for p in range(1, 11)]
        kept, rep = reduce_completeness_noise(items, total_pages=100)
        assert len(kept) == 10 and rep["aggregated"] == {}
        assert rep["page_merged"] == {}

    def test_multiple_kinds_aggregate_independently(self):
        items = ([_c(p, "step_no=1 time=空") for p in range(1, 6)] * 2 +
                 [_c(p, "step_no=1 qa=空", "info") for p in range(1, 6)] * 2)
        kept, rep = reduce_completeness_noise(items, total_pages=5)
        # qa/operator/reviewer 在**展示层**统一并入签名族（2026-11-24），
        # 但 time 与签名仍是两张互不干扰的摘要 —— 本用例锁的是"不同族不串组"。
        assert set(rep["aggregated"]) == {"time", "signature"}
        assert len(kept) == 2  # 两条摘要

    def test_non_structural_preserved_alongside_aggregation(self):
        items = ([_c(p, "step_no=1 time=空") for p in range(1, 6)] * 2 +
                 [{"page": 1, "type": "time_reversal", "severity": "critical",
                   "description": "z", "ocr_text": "", "source": "rule"}])
        kept, _ = reduce_completeness_noise(items, total_pages=5)
        assert any(f["type"] == "time_reversal" for f in kept)

    def test_deterministic(self):
        items = [_c(p, "step_no=1 time=空") for p in range(1, 6)] * 2
        a, _ = reduce_completeness_noise(items, total_pages=5)
        b, _ = reduce_completeness_noise(items, total_pages=5)
        assert a == b


class TestSpecUnverifiableGrouping:
    """M2：spec_unverifiable 也参与聚合（按 type 归组）。"""

    @staticmethod
    def _su(page: int) -> dict:
        return {"page": page, "type": "spec_unverifiable", "severity": "warning",
                "description": "d", "ocr_text": "PN: spec= actual=3.0",
                "source": "rule"}

    def test_grouped_and_aggregated(self):
        items = [self._su(p) for p in range(1, 6)] * 2  # 10 条 / 5 页
        kept, rep = reduce_completeness_noise(items, total_pages=5)
        assert "spec_unverifiable" in rep["aggregated"]
        assert rep["aggregated"]["spec_unverifiable"]["count"] == 10
        assert len(kept) == 1 and kept[0]["type"] == "spec_unverifiable"
        assert kept[0]["aggregated"] is True

    def test_not_grouped_when_sparse(self):
        items = [self._su(1) for _ in range(3)]  # 条数 < min_group
        kept, rep = reduce_completeness_noise(items, total_pages=50)
        assert rep["aggregated"] == {} and len(kept) == 3

    def test_param_out_of_spec_never_aggregated(self):
        """高价值越界项绝不被聚合掉。"""
        items = [{"page": p, "type": "param_out_of_spec",
                  "severity": "critical", "description": "d",
                  "ocr_text": "", "source": "rule"} for p in range(1, 21)]
        kept, rep = reduce_completeness_noise(items, total_pages=5)
        assert len(kept) == 20 and rep["aggregated"] == {}


class TestKeyParamNeverAggregated:
    """0-85 实测回归：关键参数提示被 spec_unverifiable 摘要整组吞掉。

    真实 51 页（r6）：33 条「单位不一致」触发文档级聚合，p6 的
    「中和后 pH」提示与它们同类型 ⇒ 一并消失，复核队列看不到最致命的一条。
    """

    @staticmethod
    def _noise(page: int) -> dict:
        return {"page": page, "type": "spec_unverifiable", "severity": "info",
                "description": "单位不一致", "ocr_text": f"p{page}: spec= actual=1",
                "source": "rule"}

    def test_key_param_unverified_survives_summary(self):
        keyp = {"page": 6, "type": "spec_unverifiable", "severity": "info",
                "description": "第6页 参数 中和后 pH 来自手写…请对照原页核对原值",
                "ocr_text": "中和后 pH: spec=6.8~7.0 value=6.88", "source": "rule",
                "_agg_cause": "key_param_unverified"}
        items = [self._noise(p) for p in range(1, 21)] + [keyp]
        kept, rep = reduce_completeness_noise(items, total_pages=20)
        assert rep["aggregated"]["spec_unverifiable"]["count"] == 20
        assert keyp in kept, "关键参数提示不得被摘要吞掉"
        assert len(kept) == 2

    def test_marker_lost_card_survives_summary(self):
        card = {"page": 6, "type": "spec_unverifiable", "severity": "info",
                "description": "第6页 有 2 个手写参数…",
                "ocr_text": "key_marker_lost page=6 count=2", "source": "rule",
                "_agg_cause": "key_marker_lost"}
        items = [self._noise(p) for p in range(1, 21)] + [card]
        kept, rep = reduce_completeness_noise(items, total_pages=20)
        assert card in kept
        assert rep["aggregated"]["spec_unverifiable"]["count"] == 20

    def test_plain_spec_unverifiable_still_aggregated(self):
        """无关键参数回带字段的条目仍按原策略聚合（不误伤既有降噪）。"""
        items = [self._noise(p) for p in range(1, 21)]
        kept, rep = reduce_completeness_noise(items, total_pages=20)
        assert len(kept) == 1 and rep["aggregated"]


class TestMarkerContract:
    def test_rule_doc_still_emits_markers(self):
        """降噪依赖 rule_doc 的 ocr_text 标记；标记漂移则本测试失败。"""
        src = (_REPO / "core" / "rules" / "rule_doc.py").read_text(encoding="utf-8")
        for marker in STRUCTURAL_MARKERS:
            assert marker in src, f"rule_doc 已不再产出标记 {marker!r}"


# ---------------------------------------------------------------------------
# R1 自指元噪声（handwritten / 整体识别置信度较低）
# ---------------------------------------------------------------------------


def _hw(page: int, severity: str = "info") -> dict:
    return {"page": page, "type": "handwritten", "severity": severity,
            "description": f"第{page}页 工序 含 3 条手写内容，手写体 OCR 易误读",
            "ocr_text": "张三", "source": "rule"}


def _lowconf(page: int) -> dict:
    return {"page": page, "type": "completeness", "severity": "info",
            "description": (f"第{page}页 整体识别置信度较低，"
                            "建议人工核对 OCR 结果（可能存在手写体或印章干扰）"),
            "ocr_text": "overall_confidence=low", "source": "rule"}


class TestSelfReferentialKind:
    @pytest.mark.parametrize("finding,kind", [
        (_hw(1), "handwritten"),
        (_lowconf(2), "ocr_confidence"),
        (_c(3, "step_no=1 time=空"), None),            # 结构缺失不是自指噪声
        (_c(3, "step_no=1 time=空", "info"), None),
        ({"page": 4, "type": "param_out_of_spec", "severity": "critical",
          "description": "越界", "ocr_text": "", "source": "rule"}, None),
    ])
    def test_kind(self, finding, kind):
        assert self_referential_kind(finding) is kind

    def test_structural_completeness_not_taken_even_with_similar_words(self):
        """结构缺失的 completeness 不得被自指规则误捕（两者聚合粒度不同）。"""
        f = {"page": 1, "type": "completeness", "severity": "warning",
             "description": "第1页 识别置信度较低 x", "ocr_text": "step_no=1 time=空",
             "source": "rule"}
        assert self_referential_kind(f) is None


class TestReduceSelfReferential:
    def test_aggregates_each_kind_into_one(self):
        items = [_hw(p) for p in range(1, 11)] + [_lowconf(p) for p in range(1, 4)]
        kept, rep = reduce_self_referential_noise(items)
        assert set(rep["aggregated"]) == {"handwritten", "ocr_confidence"}
        assert rep["aggregated"]["handwritten"]["count"] == 10
        assert rep["aggregated"]["ocr_confidence"]["count"] == 3
        assert len(kept) == 2                      # 两条摘要
        assert all(f["aggregated"] is True for f in kept)

    def test_page_list_is_complete_evidence(self):
        """不丢信息：摘要必须携带完整页清单（逐页可追溯）。"""
        items = [_hw(p) for p in (3, 7, 11, 42)]
        kept, rep = reduce_self_referential_noise(items)
        assert rep["aggregated"]["handwritten"]["pages"] == [3, 7, 11, 42]
        assert kept[0]["page_list"] == [3, 7, 11, 42]
        assert "4 处" in kept[0]["description"]

    def test_single_item_not_aggregated(self):
        """1 条不构成噪声 → 原样保留（逐字不变）。"""
        item = _hw(5)
        kept, rep = reduce_self_referential_noise([item])
        assert kept == [item] and rep["aggregated"] == {}

    def test_non_target_types_untouched(self):
        other = {"page": 1, "type": "time_reversal", "severity": "critical",
                 "description": "z", "ocr_text": "", "source": "rule"}
        items = [_hw(p) for p in range(1, 5)] + [other]
        kept, _ = reduce_self_referential_noise(items)
        assert other in kept

    def test_no_information_loss_on_pages(self):
        """页级证据闭合：原始出现过的页，降噪后要么仍有条目，要么在摘要页清单里。"""
        items = ([_hw(p) for p in range(1, 21)] + [_lowconf(p) for p in range(1, 6)]
                 + [{"page": 99, "type": "time_reversal", "severity": "critical",
                     "description": "z", "ocr_text": "", "source": "rule"}])
        kept, _ = reduce_self_referential_noise(items)
        before = {f["page"] for f in items}
        after = {f["page"] for f in kept}
        summarized = set()
        for f in kept:
            summarized |= set(f.get("page_list") or [])
        assert before <= after | summarized

    def test_empty_input(self):
        kept, rep = reduce_self_referential_noise([])
        assert kept == [] and rep["aggregated_total"] == 0

    def test_deterministic(self):
        items = [_hw(p) for p in range(1, 8)]
        a, _ = reduce_self_referential_noise(items)
        b, _ = reduce_self_referential_noise(items)
        assert a == b

    def test_idempotent_second_pass(self):
        """再跑一次不得继续聚合（摘要本身是 1 条，低于阈值）。"""
        items = [_hw(p) for p in range(1, 8)]
        once, _ = reduce_self_referential_noise(items)
        twice, rep2 = reduce_self_referential_noise(once)
        assert twice == once and rep2["aggregated"] == {}

    def test_input_not_mutated(self):
        items = [_hw(p) for p in range(1, 8)]
        snapshot = [dict(f) for f in items]
        reduce_self_referential_noise(items)
        assert items == snapshot


class TestSelfReferentialMarkerContract:
    def test_rule_doc_still_emits_low_confidence_wording(self):
        """自指契约：`_SELF_REF_MARKERS` 必须仍是 rule_doc 实际产出的文案，
        否则 R8 的低置信度条目会静默漏收（降噪看着有效、实际没生效）。"""
        src = (_REPO / "core" / "rules" / "rule_doc.py").read_text(encoding="utf-8")
        for marker in _SELF_REF_MARKERS:
            assert marker in src, f"rule_doc 已不再产出文案 {marker!r}"

    def test_handwritten_type_is_canonical(self):
        """`handwritten` 必须是规范类型（聚合后仍用它，六面同步才不会漂）。"""
        from core.finding_quality import CANONICAL_TYPES

        assert "handwritten" in CANONICAL_TYPES
        assert SELF_REFERENTIAL_TYPES <= set(CANONICAL_TYPES)


class TestIsExtractionUncertain:
    """N2：读路径重建"抽取存疑"判据（与写入期降级同源）。"""

    def test_time_completeness_on_flagged_page(self):
        from core.finding_noise import is_extraction_uncertain

        f = {"type": "completeness", "ocr_text": "time=空",
             "description": "缺少时间", "severity": "warning"}
        assert is_extraction_uncertain(f, True) is True
        assert is_extraction_uncertain(f, False) is False

    def test_structural_family_not_uncertain(self):
        from core.finding_noise import is_extraction_uncertain

        f = {"type": "completeness", "ocr_text": "operator=空",
             "description": "缺少操作人签名", "severity": "warning"}
        # 操作人/复核是结构性存在判断，OCR 差也在 → 不属于"抽取存疑"
        assert is_extraction_uncertain(f, True) is False

    def test_existing_flag_short_circuits(self):
        from core.finding_noise import is_extraction_uncertain

        assert is_extraction_uncertain({"extraction_uncertain": True}, False) is True

    def test_non_completeness_not_uncertain(self):
        from core.finding_noise import is_extraction_uncertain

        f = {"type": "time_reversal", "description": "时间倒序"}
        assert is_extraction_uncertain(f, True) is False
