"""文书类型分流后的规则行为（P0/P1）—— 分组生效面与回归锁。

每个用例都同时断言「分组后的结果」与「不分组会怎样」：后者证明分组确实
改变了行为（不是恒真测试），前者锁定真实语料上的期望（清洗段与生产段
合法地不同：批号、时刻链、工序编号体系）。
"""
from __future__ import annotations

import pytest

from core.finding_quality import normalize_finding_type
from core.rules.base import _normalize_pages, group_by_record_type
from core.rules.registry import RULE_REGISTRY
from core.rules.rule_doc import (
    _check_batch_consistency,
    _check_batch_consistency_in_group,
)
from core.rules.rule_gmp import _check_mass_balance
from core.rules.rule_time import (
    _check_step_number_gaps,
    _check_step_number_gaps_in_group,
    _check_time_reversal_cross_page,
    _check_time_reversal_cross_page_in_group,
)


def _pages(items):
    """items: (page, page_info, steps[, raw_html]) —— 走真实归一化。"""
    structures = []
    for item in items:
        pno, info, steps = item[0], item[1], item[2]
        row = {
            "page": pno,
            "data": {"steps": steps, "findings": [], "page_info": info},
        }
        if len(item) > 3:
            row["raw_html"] = item[3]
        structures.append(row)
    return _normalize_pages(structures)


# ── group_by_record_type / 归一化 ──────────────────────────────────────
class TestRecordTypeRouting:
    def test_grouping_keeps_original_order(self):
        pages = _pages([
            (1, {"title": "批生产记录"}, []),
            (36, {"title": "清洗指令"}, []),
            (38, {"title": "清洗记录"}, []),
        ])
        groups = group_by_record_type(pages)
        assert [[p["page"] for p in g] for g in groups] == [[1], [36], [38]]

    def test_pages_without_record_type_fall_back_to_production(self):
        pages = [
            {"page": 1, "steps": []},
            {"page": 2, "steps": []},
        ]
        groups = group_by_record_type(pages)
        assert len(groups) == 1
        assert [p["page"] for p in groups[0]] == [1, 2]

    def test_non_dict_pages_are_skipped(self):
        pages = [{"page": 1, "record_type": "production", "steps": []}, None, "x"]
        groups = group_by_record_type(pages)
        assert [p["page"] for p in groups[0]] == [1]

    def test_normalize_assigns_type_from_title_and_raw_html(self):
        pages = _pages([
            (1, {"title": "批生产记录"}, []),
            (36, {"title": "清洗记录"}, []),
            (37, {}, [], "<h2>清场记录</h2>"),
            (51, {}, []),
        ])
        assert [p["record_type"] for p in pages] == [
            "production", "cleaning_record", "line_clearance", "production",
        ]


# ── R7 批号一致性 ────────────────────────────────────────────────────
class TestBatchConsistencyRouting:
    #: 真实语料：清洗批 935701 与生产批 9357011N250101 合法地不同。
    _PRODUCTION_BATCH = "9357011N250101"
    _CLEANING_BATCH = "C20240101"

    def _pages(self):
        return _pages([
            (1, {"title": "批生产记录", "batch_no": self._PRODUCTION_BATCH}, []),
            (2, {"title": "批生产记录", "batch_no": self._PRODUCTION_BATCH}, []),
            (36, {"title": "清洗记录", "batch_no": self._CLEANING_BATCH}, []),
        ])

    def test_cross_document_types_are_not_compared(self):
        assert _check_batch_consistency(self._pages()) == []

    def test_without_grouping_the_same_pages_would_false_positive(self):
        """回归锁：证明 R7 分组不是恒真改造（旧实现会报混批）。"""
        findings = _check_batch_consistency_in_group(self._pages())
        assert findings
        assert findings[0]["type"] == "batch_inconsistency"

    def test_real_mixing_inside_one_document_type_is_still_reported(self):
        pages = _pages([
            (1, {"title": "批生产记录", "batch_no": "B202201"}, []),
            (2, {"title": "批生产记录", "batch_no": "B202202"}, []),
        ])
        findings = _check_batch_consistency(pages)
        assert len(findings) == 1
        assert findings[0]["type"] == "batch_inconsistency"


# ── R1b 跨页时序 ─────────────────────────────────────────────────────
class TestCrossPageTimeRouting:
    def _pages(self):
        return _pages([
            (1, {"title": "批生产记录"}, [{
                "step_no": 1,
                "start_time": "2025-01-20 09:00",
                "end_time": "2025-01-20 10:00",
            }]),
            (36, {"title": "清洗记录"}, [{
                "step_no": 3,
                "start_time": "2025-01-18 08:00",
                "end_time": "2025-01-18 09:00",
            }]),
        ])

    def test_cross_document_types_are_not_chained(self):
        assert _check_time_reversal_cross_page(self._pages()) == []

    def test_without_grouping_a_fake_reversal_would_be_reported(self):
        findings = _check_time_reversal_cross_page_in_group(self._pages())
        assert findings
        assert findings[0]["type"] == "time_reversal"

    def test_reversal_inside_one_document_type_is_still_reported(self):
        pages = _pages([
            (1, {"title": "批生产记录"}, [{
                "step_no": 1,
                "start_time": "2025-01-20 09:00",
                "end_time": "2025-01-20 10:00",
            }]),
            (2, {"title": "批生产记录"}, [{
                "step_no": 3,
                "start_time": "2025-01-20 08:00",
                "end_time": "2025-01-20 09:00",
            }]),
        ])
        findings = _check_time_reversal_cross_page(pages)
        assert findings
        assert findings[0]["type"] == "time_reversal"


# ── R10 工序编号缺号 ─────────────────────────────────────────────────
class TestStepNumberGapsRouting:
    def _pages(self):
        return _pages([
            (1, {"title": "批生产记录"}, [
                {"step_no": 1}, {"step_no": 2}, {"step_no": 4},
            ]),
            (36, {"title": "清洗记录"}, [
                {"step_no": 1}, {"step_no": 2}, {"step_no": 3},
            ]),
        ])

    def test_gaps_are_judged_within_each_document_type(self):
        findings = _check_step_number_gaps(self._pages())
        assert len(findings) == 1
        assert findings[0]["type"] == "step_gap"

    def test_without_grouping_the_gap_would_be_merged_away(self):
        """回归锁：清洗页的工序 3 会填上生产段的缺口 ⇒ 旧实现漏报。"""
        assert _check_step_number_gaps_in_group(self._pages()) == []

    def test_cleaning_own_numbering_is_not_masked_by_production(self):
        pages = _pages([
            (1, {"title": "批生产记录"}, [
                {"step_no": 1}, {"step_no": 2}, {"step_no": 3},
            ]),
            (36, {"title": "清洗记录"}, [
                {"step_no": 1}, {"step_no": 2}, {"step_no": 4},
            ]),
        ])
        findings = _check_step_number_gaps(pages)
        assert len(findings) == 1
        assert findings[0]["type"] == "step_gap"


# ── R11 物料平衡：清洗段「回收率」隔离 ───────────────────────────────
class TestMassBalanceCleaningIsolation:
    @staticmethod
    def _instruction(operation: str) -> list[dict]:
        return [{"step_no": 1, "operation": operation}]

    def test_recovery_rate_declaration_is_ignored_in_cleaning(self):
        pages = _pages([
            (36, {"title": "清洗指令"}, self._instruction("取样回收率应≥80%")),
        ])
        assert _check_mass_balance(pages) == []

    def test_recovery_rate_declaration_is_still_checked_in_production(self):
        pages = _pages([
            (1, {"title": "批生产记录"}, self._instruction("取样回收率应≥80%")),
        ])
        findings = _check_mass_balance(pages)
        assert len(findings) == 1
        assert findings[0]["type"] == "mass_balance"

    def test_recovery_rate_parameter_is_ignored_in_cleaning(self):
        pages = _pages([
            (36, {"title": "清洗记录"}, [{
                "step_no": 1,
                "parameters": [{
                    "name": "取样回收率", "value": "", "spec_range": "≥80%",
                }],
            }]),
        ])
        assert _check_mass_balance(pages) == []

    def test_recovery_rate_parameter_is_still_checked_in_production(self):
        pages = _pages([
            (1, {"title": "批生产记录"}, [{
                "step_no": 1,
                "parameters": [{
                    "name": "取样回收率", "value": "", "spec_range": "≥80%",
                }],
            }]),
        ])
        findings = _check_mass_balance(pages)
        assert len(findings) == 1
        assert findings[0]["type"] == "mass_balance"

    def test_true_yield_declaration_is_kept_in_cleaning(self):
        """剔除的只是「回收率」；「收率」本身仍参与物料平衡判定。"""
        pages = _pages([
            (36, {"title": "清洗指令"}, self._instruction("浓缩收率应≥50%")),
        ])
        findings = _check_mass_balance(pages)
        assert len(findings) == 1
        assert findings[0]["type"] == "mass_balance"


# ── 类型归一 + 注册表 ────────────────────────────────────────────────
class TestCleaningTypesWiring:
    @pytest.mark.parametrize(
        "raw, expected",
        [
            ("cleaning_state", "cleaning_state"),
            ("cleanliness", "cleaning_state"),
            ("清洁状态", "cleaning_state"),
            ("清洗状态", "cleaning_state"),
            ("equipment_cleanliness", "equipment_state"),
            ("cleaning_record", "cleaning_record_gap"),
            ("cleaning_record_missing", "cleaning_record_gap"),
            ("清洗记录", "cleaning_record_gap"),
        ],
    )
    def test_normalize_routes_cleaning_variants(self, raw, expected):
        assert normalize_finding_type(raw) == expected

    def test_r18_is_registered_once(self):
        specs = [s for s in RULE_REGISTRY if s.id == "R18"]
        assert len(specs) == 1
        assert specs[0].type == "cleaning_record_gap"
