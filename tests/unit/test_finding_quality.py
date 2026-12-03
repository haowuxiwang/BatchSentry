"""core/finding_quality.py 单测（M2/T2.4 + T2.6）。

覆盖：类型白名单归一（规范/别名/中文/关键词/未知）、置信度评分（各来源与
页标记、上下界钳制）、页完整性判据，以及"规范类型必有中文映射"不变式。
"""
from __future__ import annotations

import json

import pytest

from core import finding_quality as fq
from core.zh_map import FINDING_TYPE_ZH, zh_finding_type


@pytest.fixture(autouse=True)
def _no_real_snapshot(monkeypatch):
    """默认无真实校准信号：本模块测试不依赖仓库 docs/ 真实快照的当前状态。

    需要真实快照语义的用例（TestRealCalibration）自行覆盖。
    """
    monkeypatch.setattr(fq, "_real_calibration_cache", {})
    monkeypatch.setattr(fq, "_real_calibration_broken", False)


class TestNormalizeFindingType:
    @pytest.mark.parametrize("t", fq.CANONICAL_TYPES)
    def test_canonical_passthrough(self, t):
        assert fq.normalize_finding_type(t) == t

    def test_alias_mapping(self):
        assert fq.normalize_finding_type("time_anomaly") == "signature_time_anomaly"
        assert fq.normalize_finding_type("param_out_of_range") == "param_out_of_spec"
        assert fq.normalize_finding_type("missing_step") == "step_gap"

    def test_chinese_alias(self):
        assert fq.normalize_finding_type("时间倒序") == "time_reversal"
        assert fq.normalize_finding_type("批号不一致") == "batch_inconsistency"

    def test_keyword_fallback(self):
        assert fq.normalize_finding_type("signature_date_conflict") == \
            "signature_time_anomaly"
        assert fq.normalize_finding_type("batch_no_mismatch") == "batch_inconsistency"
        assert fq.normalize_finding_type("ocr_low_quality") == "ocr_noise"

    def test_case_and_whitespace_insensitive(self):
        assert fq.normalize_finding_type("  COMPLETENESS  ") == "completeness"

    @pytest.mark.parametrize("raw", [None, "", "   ", "totally_unknown_xyz"])
    def test_unmappable_goes_uncategorized(self, raw):
        assert fq.normalize_finding_type(raw) == fq.UNCATEGORIZED

    def test_is_canonical(self):
        assert fq.is_canonical("completeness")
        assert not fq.is_canonical("totally_unknown_xyz")
        assert not fq.is_canonical(None)


class TestConfidenceFor:
    def test_rule_base(self):
        assert fq.confidence_for({"source": "rule"}) == 0.85

    def test_missing_source_defaults_to_rule(self):
        assert fq.confidence_for({}) == 0.85

    def test_llm_page_penalty(self):
        assert fq.confidence_for({"source": "llm_page"}) == 0.75

    @pytest.mark.parametrize("src", ["llm_cross", "llm_fallback", "user_rule"])
    def test_llm_generated_penalty(self, src):
        assert fq.confidence_for({"source": src}) == 0.70

    def test_page_flag_penalty(self):
        assert fq.confidence_for({"source": "rule"}, page_flagged=True) == 0.65

    def test_clamped_at_min(self):
        # 0.85 - 0.15(gen) - 0.20(flag) = 0.50；再压也不会低于 0.30
        assert fq.confidence_for({"source": "llm_cross"}, page_flagged=True) == 0.50
        assert fq._CONF_MIN == 0.30

    def test_clamped_at_max(self):
        assert fq.confidence_for({"source": "rule"}, page_flagged=False) <= fq._CONF_MAX

    def test_rounding_two_decimals(self):
        v = fq.confidence_for({"source": "llm_page"}, page_flagged=True)
        assert v == 0.55


class TestPageIsFlagged:
    @pytest.mark.parametrize("key", fq.PAGE_FLAG_KEYS)
    def test_each_flag_key(self, key):
        assert fq.page_is_flagged({key: True})

    def test_no_flags(self):
        assert not fq.page_is_flagged({"page_number": 1, "findings": []})

    @pytest.mark.parametrize("bad", [None, "str", 123, []])
    def test_non_dict_is_false(self, bad):
        assert not fq.page_is_flagged(bad)

    def test_falsy_flag_value_not_flagged(self):
        assert not fq.page_is_flagged({"_ocr_warning": ""})


class TestCanonicalTypeZhInvariant:
    def test_every_canonical_type_has_zh(self):
        """规范类型必须都有中文映射 —— 否则前端会回落成英文原文。"""
        missing = [t for t in fq.CANONICAL_TYPES if t not in FINDING_TYPE_ZH]
        assert missing == []

    def test_zh_lookup_no_english_fallback_for_canonical(self):
        for t in fq.CANONICAL_TYPES:
            assert zh_finding_type(t) != t


def _mk(fid: int, page: int, ftype: str, severity: str = "info") -> dict:
    return {"id": fid, "page": page, "type": ftype, "severity": severity}


class TestManualTypeRouting:
    """2026-11-23：`signature_unreadable` 类型级全量分流（含历史数据）。"""

    def test_signature_unreadable_routes_without_flag(self):
        """字段为空也要分流 —— r14 及更早的数据没有 evidence_strength 列。"""
        f = {"id": 1, "type": "signature_unreadable", "evidence_strength": None}
        main, manual = fq.split_manual_check([f])
        assert main == [] and manual == [f]

    def test_other_types_stay_main(self):
        rows = [
            {"id": 1, "type": "completeness"},
            {"id": 2, "type": "param_out_of_spec"},
            {"id": 3, "type": "signature_time_anomaly"},
        ]
        main, manual = fq.split_manual_check(rows)
        assert manual == [] and main == rows

    def test_unreadable_flag_still_routes_any_type(self):
        f = {"id": 1, "type": "completeness", "evidence_strength": "unreadable"}
        assert fq.needs_manual_check(f)

    def test_unknown_type_falls_back_to_main(self):
        assert not fq.needs_manual_check({"id": 1, "type": "something_new"})


class TestGroupFindings:
    """P0-2 同页同类型聚合：只改呈现，不改条目集合。"""

    def test_empty(self):
        assert fq.group_findings([]) == []

    def test_same_page_same_type_merges(self):
        items = [_mk(1, 8, "completeness"), _mk(2, 8, "completeness")]
        groups = fq.group_findings(items)
        assert len(groups) == 1
        assert groups[0]["page"] == 8 and groups[0]["type"] == "completeness"
        assert [f["id"] for f in groups[0]["items"]] == [1, 2]

    def test_different_page_or_type_not_merged(self):
        items = [
            _mk(1, 8, "completeness"),
            _mk(2, 9, "completeness"),
            _mk(3, 8, "param_out_of_spec"),
        ]
        assert len(fq.group_findings(items)) == 3

    def test_group_order_follows_first_appearance(self):
        items = [
            _mk(1, 3, "param_out_of_spec"),
            _mk(2, 3, "completeness"),
            _mk(3, 3, "param_out_of_spec"),
        ]
        groups = fq.group_findings(items)
        assert [g["type"] for g in groups] == ["param_out_of_spec", "completeness"]
        assert [f["id"] for f in groups[0]["items"]] == [1, 3]

    def test_group_severity_is_max_not_first(self):
        """按置信度排序的输入里，critical 可能不在组首 —— 组级色点不能漏。"""
        items = [
            _mk(1, 5, "completeness", "info"),
            _mk(2, 5, "completeness", "critical"),
        ]
        assert fq.group_findings(items)[0]["severity"] == "critical"

    def test_unknown_severity_does_not_escalate(self):
        items = [
            _mk(1, 5, "completeness", "weird"),
            _mk(2, 5, "completeness", "info"),
        ]
        assert fq.group_findings(items)[0]["severity"] == "info"

    def test_items_conserved(self):
        """分组只改结构：所有输入条目必须原样出现在某个组里（防假删）。

        注意：聚合会**重排**（组按首次出现排序、组内保序），故只能比较
        多重集合，不能比较扁平后的列表顺序。
        """
        items = [
            {"id": i, "page": i % 3, "type": f"t{i % 2}", "severity": "info"}
            for i in range(20)
        ]
        groups = fq.group_findings(items)
        flat = [f for g in groups for f in g["items"]]
        assert sorted(f["id"] for f in flat) == sorted(f["id"] for f in items)

    def test_missing_keys_not_merged_with_each_other(self):
        """缺 page/type 的条目各自成组 —— 否则批量裁决会误伤无关条目。"""
        items = [
            {"id": 1, "type": "completeness", "severity": "info"},
            {"id": 2, "type": "completeness", "severity": "info"},
            {"id": 3, "page": 1, "severity": "info"},
            {"id": 4, "page": 1, "severity": "info"},
        ]
        groups = fq.group_findings(items)
        assert len(groups) == 4
        assert all(len(g["items"]) == 1 for g in groups)

    def test_non_dict_skipped(self):
        assert fq.group_findings([None, "x", _mk(1, 1, "completeness")]) == [
            {"page": 1, "type": "completeness", "severity": "info",
             "items": [_mk(1, 1, "completeness")]}
        ]


def _rule_finding(**over) -> dict:
    base = {
        "id": 1, "page": 1, "type": "time_reversal", "severity": "warning",
        "source": "rule", "rule_id": "R-TIME-01",
        "ocr_text": "10:00 开始 / 09:00 结束", "evidence_strength": "strong",
        "description": "时间倒序",
    }
    base.update(over)
    return base


@pytest.fixture
def calibrated(monkeypatch):
    """注入校准缓存：R-TIME-01 sufficient（真实快照不含测试用 rule_id）。"""
    monkeypatch.setattr(fq, "_calibration_cache", {"R-TIME-01": True})


class TestReviewAssurance:
    """N2 免复核分层：auto = 确定性规则 + 强证据 + 金标校准 sufficient（P2）。"""

    def test_rule_with_evidence_is_auto(self, calibrated):
        level, reason = fq.review_assurance(_rule_finding())
        assert level == "auto"
        assert reason

    @pytest.mark.parametrize("over", [
        {"rule_id": None},
        {"ocr_text": ""},
        {"ocr_text": "   "},
        {"evidence_strength": "unreadable"},
    ])
    def test_rule_missing_evidence_never_auto(self, over, calibrated):
        level, _ = fq.review_assurance(_rule_finding(**over))
        assert level != "auto"

    @pytest.mark.parametrize("src", ["llm_cross", "llm_fallback"])
    def test_cross_and_fallback_llm_are_manual(self, src):
        level, _ = fq.review_assurance(_rule_finding(source=src))
        assert level == "manual"

    @pytest.mark.parametrize("src", ["llm_page", "vlm", "user_rule"])
    def test_assisted_sources_are_suggest(self, src):
        level, _ = fq.review_assurance(_rule_finding(source=src))
        assert level == "suggest"

    def test_guard_reason_is_manual(self):
        level, _ = fq.review_assurance(_rule_finding(guard_reason="降级"))
        assert level == "manual"

    def test_page_flagged_is_manual(self):
        level, _ = fq.review_assurance(_rule_finding(), page_flagged=True)
        assert level == "manual"

    def test_extraction_uncertain_is_manual(self):
        level, _ = fq.review_assurance(
            _rule_finding(), extraction_uncertain=True
        )
        assert level == "manual"

    def test_unverifiable_type_is_manual(self):
        level, _ = fq.review_assurance(_rule_finding(type="spec_unverifiable"))
        assert level == "manual"

    def test_aggregate_summary_is_manual(self):
        level, _ = fq.review_assurance(
            _rule_finding(aggregate_meta={"member_ids": [1, 2]})
        )
        assert level == "manual"

    def test_attach_writes_fields_and_flag_demotes(self, calibrated):
        ok = _rule_finding(id=1, page=1)
        flagged = _rule_finding(id=2, page=2)
        fq.attach_assurance([ok, flagged], {2})
        assert ok["assurance"] == "auto"
        assert flagged["assurance"] == "manual"
        assert ok["assurance_reason"] and flagged["assurance_reason"]
        assert ok["extraction_uncertain"] is False

    def test_attach_extraction_uncertain_on_flagged_page(self):
        f = _rule_finding(
            type="completeness", ocr_text="time=空",
            description="缺少时间", rule_id=None,
        )
        fq.attach_assurance([f], {1})
        assert f["extraction_uncertain"] is True
        assert f["assurance"] == "manual"

    def test_counts(self, calibrated):
        a = _rule_finding(id=1)
        b = _rule_finding(id=2, source="llm_page")
        c = _rule_finding(id=3, source="llm_cross")
        fq.attach_assurance([a, b, c])
        assert fq.assurance_counts([a, b, c]) == {
            "auto": 1, "suggest": 1, "manual": 1
        }

    def test_vlm_tier_and_confidence(self):
        assert fq.REVIEW_TIER_BY_SOURCE["vlm"] == "llm"
        assert fq.confidence_for({"source": "vlm"}) == 0.75


class TestAssuranceCalibration:
    """P2：auto 必须绑定金标校准快照，且**fail-closed**。

    读不到/解析不出/缺条目/sufficient 非显式 True ⇒ 一律降 suggest，
    绝不因"没查到校准"而放行免复核。
    """

    def test_uncalibrated_rule_demotes_to_suggest(self, monkeypatch):
        monkeypatch.setattr(fq, "_calibration_cache", {"R-OTHER": True})
        level, reason = fq.review_assurance(_rule_finding())
        assert level == "suggest"
        assert "校准" in reason

    def test_insufficient_rule_demotes_to_suggest(self, monkeypatch):
        monkeypatch.setattr(fq, "_calibration_cache", {"R-TIME-01": False})
        level, reason = fq.review_assurance(_rule_finding())
        assert level == "suggest"
        assert "校准" in reason

    def test_missing_file_fail_closed(self, monkeypatch, tmp_path):
        monkeypatch.setattr(fq, "_calibration_cache", None)
        monkeypatch.setattr(fq, "_CALIBRATION_PATH", tmp_path / "absent.json")
        assert fq.review_assurance(_rule_finding())[0] == "suggest"

    def test_broken_json_fail_closed(self, monkeypatch, tmp_path):
        p = tmp_path / "cal.json"
        p.write_text("{not json", encoding="utf-8")
        monkeypatch.setattr(fq, "_calibration_cache", None)
        monkeypatch.setattr(fq, "_CALIBRATION_PATH", p)
        assert fq.review_assurance(_rule_finding())[0] == "suggest"

    def test_valid_file_lazy_load(self, monkeypatch, tmp_path):
        p = tmp_path / "cal.json"
        p.write_text(json.dumps(
            {"per_rule": {"R-TIME-01": {"sufficient": True}}}), encoding="utf-8")
        monkeypatch.setattr(fq, "_calibration_cache", None)
        monkeypatch.setattr(fq, "_CALIBRATION_PATH", p)
        assert fq.review_assurance(_rule_finding())[0] == "auto"

    def test_sufficient_must_be_explicit_true(self, monkeypatch, tmp_path):
        """1 / "true" 等真值不算 —— 快照契约是显式布尔 True。"""
        p = tmp_path / "cal.json"
        p.write_text(json.dumps(
            {"per_rule": {"R-TIME-01": {"sufficient": 1}}}), encoding="utf-8")
        monkeypatch.setattr(fq, "_calibration_cache", None)
        monkeypatch.setattr(fq, "_CALIBRATION_PATH", p)
        assert fq.review_assurance(_rule_finding())[0] == "suggest"

    def test_rule_is_calibrated_unknown_id(self, monkeypatch):
        monkeypatch.setattr(fq, "_calibration_cache", {"R-TIME-01": True})
        assert fq.rule_is_calibrated("R-TIME-01")
        assert not fq.rule_is_calibrated("R-NOPE")
        assert not fq.rule_is_calibrated(None)
        assert not fq.rule_is_calibrated("")


class TestRealCalibration:
    """P0b 双快照：真实 veto 否决合成 sufficient；真实 sufficient 独立授权。

    缺真实文件 ⇒ 现状不变（回落合成）；真实快照损坏 ⇒ 全部降级（fail-closed）。
    """

    def _real_file(self, monkeypatch, tmp_path, payload):
        p = tmp_path / "real.json"
        p.write_text(payload if isinstance(payload, str)
                     else json.dumps(payload), encoding="utf-8")
        monkeypatch.setattr(fq, "_real_calibration_cache", None)
        monkeypatch.setattr(fq, "_real_calibration_broken", False)
        monkeypatch.setattr(fq, "_REAL_CALIBRATION_PATH", p)

    def test_real_veto_overrides_synthetic_sufficient(self, monkeypatch, tmp_path):
        monkeypatch.setattr(fq, "_calibration_cache", {"R-TIME-01": True})
        self._real_file(monkeypatch, tmp_path,
                        {"per_rule": {"R-TIME-01": {"veto": True}}})
        level, reason = fq.review_assurance(_rule_finding())
        assert level == "suggest" and "校准" in reason

    def test_real_sufficient_grants_auto_without_synthetic(self, monkeypatch, tmp_path):
        monkeypatch.setattr(fq, "_calibration_cache", {})
        self._real_file(monkeypatch, tmp_path,
                        {"per_rule": {"R-TIME-01": {"sufficient": True}}})
        assert fq.review_assurance(_rule_finding())[0] == "auto"

    def test_missing_real_file_keeps_synthetic_verdict(self, monkeypatch, tmp_path):
        monkeypatch.setattr(fq, "_calibration_cache", {"R-TIME-01": True})
        monkeypatch.setattr(fq, "_real_calibration_cache", None)
        monkeypatch.setattr(fq, "_real_calibration_broken", False)
        monkeypatch.setattr(fq, "_REAL_CALIBRATION_PATH", tmp_path / "absent.json")
        assert fq.review_assurance(_rule_finding())[0] == "auto"

    def test_broken_real_file_fail_closed(self, monkeypatch, tmp_path):
        monkeypatch.setattr(fq, "_calibration_cache", {"R-TIME-01": True})
        self._real_file(monkeypatch, tmp_path, "{not json")
        assert fq.review_assurance(_rule_finding())[0] == "suggest"
        assert not fq.rule_is_calibrated("R-TIME-01")

    def test_non_dict_payload_fail_closed(self, monkeypatch, tmp_path):
        monkeypatch.setattr(fq, "_calibration_cache", {"R-TIME-01": True})
        self._real_file(monkeypatch, tmp_path, "[1, 2]")
        assert fq.review_assurance(_rule_finding())[0] == "suggest"

    def test_real_sufficient_must_be_explicit_true(self, monkeypatch, tmp_path):
        monkeypatch.setattr(fq, "_calibration_cache", {})
        self._real_file(monkeypatch, tmp_path,
                        {"per_rule": {"R-TIME-01": {"sufficient": 1}}})
        assert fq.review_assurance(_rule_finding())[0] == "suggest"

    def test_real_entry_without_flags_falls_back_to_synthetic(self, monkeypatch, tmp_path):
        """真实条目 n 不足（无 sufficient/veto）⇒ 不改变合成判据。"""
        monkeypatch.setattr(fq, "_calibration_cache", {"R-TIME-01": True})
        self._real_file(monkeypatch, tmp_path,
                        {"per_rule": {"R-TIME-01": {"n": 3, "precision": 1.0}}})
        assert fq.review_assurance(_rule_finding())[0] == "auto"
