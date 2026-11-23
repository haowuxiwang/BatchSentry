"""p19 佐证逻辑（同页多值矛盾 / 单字符形近误读）的判别力护栏。

每个用例都对应一条可变异点：
- 去掉"多数"条件 ⇒ `test_single_outlier_without_peers_not_flagged` 之外的
  正例仍过、但 `test_majority_requires_two_in_spec_peers` 变红；
- 把判据套到印刷体 ⇒ `test_printed_outlier_not_downgraded` 变红；
- 去掉形近替换 ⇒ p19 集成用例与 `confusable_in_spec` 用例同时变红；
- 越界结论未挂到读数上 ⇒ p19 集成用例变红（仍进主清单）。
"""
from __future__ import annotations

from core.rules.finding_aggregate import (
    CAUSE_CORROBORATION_CONFLICT,
    CAUSE_OCR_DIGIT_CONFUSION,
)
from core.rules.rule_spec import _check_param_out_of_spec
from core.rules.spec_corroboration import (
    SpecReading,
    confusable_in_spec,
    uncorroborated,
)
from core.rules.spec_guard import _triple_state, drop_unfounded_spec_findings


def _r(page, name, spec, raw, *, source="handwritten", in_spec):
    return SpecReading(page=page, name=name, spec=spec, raw=raw,
                       value_source=source, in_spec=in_spec)


# ---------------------------------------------------------------------------
# 判据 1：同页同名同规格的多数矛盾（实测 p26）
# ---------------------------------------------------------------------------

class TestMajorityConflict:
    def _p26_readings(self, outlier_source="handwritten"):
        rs = [
            _r(26, "温度（0~5°C）", "0~5", v, in_spec=True)
            for v in ("4.8", "4.3", "4.1", "4.0", "3.9", "3.9")
        ]
        rs.append(_r(26, "温度（0~5°C）", "0~5", "45.6",
                     source=outlier_source, in_spec=False))
        return rs

    def test_flags_minority_outlier(self):
        hit = uncorroborated(self._p26_readings())
        assert len(hit) == 1
        assert hit[0].reading.raw == "45.6"
        assert hit[0].cause == CAUSE_CORROBORATION_CONFLICT
        assert "6 个" in hit[0].detail

    def test_printed_outlier_not_downgraded(self):
        """印刷体读数比手写可靠：不能用"少数派"推翻（会掩盖真实偏差）。"""
        assert uncorroborated(self._p26_readings(outlier_source="printed")) == []

    def test_single_in_spec_peer_is_not_enough(self):
        rs = [
            _r(26, "温度（0~5°C）", "0~5", "4.8", in_spec=True),
            _r(26, "温度（0~5°C）", "0~5", "45.6", in_spec=False),
        ]
        assert uncorroborated(rs) == []

    def test_different_page_or_spec_not_grouped(self):
        rs = [
            _r(26, "温度（0~5°C）", "0~5", "4.8", in_spec=True),
            _r(27, "温度（0~5°C）", "0~5", "4.3", in_spec=True),
            _r(26, "温度（0~5°C）", "0~10", "4.1", in_spec=True),
            _r(26, "温度（0~5°C）", "0~5", "45.6", in_spec=False),
        ]
        assert uncorroborated(rs) == []

    def test_majority_requires_in_spec_peers_to_outnumber_outliers(self):
        """两个合规 + 两个越界 ⇒ 不是"多数"，不降级（防止把成片偏差洗白）。"""
        rs = [
            _r(26, "温度（0~5°C）", "0~5", "4.8", in_spec=True),
            _r(26, "温度（0~5°C）", "0~5", "4.3", in_spec=True),
            _r(26, "温度（0~5°C）", "0~5", "45.6", in_spec=False),
            _r(26, "温度（0~5°C）", "0~5", "46.1", in_spec=False),
        ]
        assert uncorroborated(rs) == []


# ---------------------------------------------------------------------------
# 判据 2：单字符形近误读（实测 p19：手写 99.0 被读成 49.0）
# ---------------------------------------------------------------------------

class TestDigitConfusion:
    def test_p19_salvage(self):
        assert confusable_in_spec("49.0", "≥98%") == "99.0"

    def test_comparator_literal_not_salvaged(self):
        """``<99`` 是检测限写法，归 bound_plausibility_reason，不在这里处理。"""
        assert confusable_in_spec("<99ppm", "≤50") is None

    def test_no_substitution_needed(self):
        assert confusable_in_spec("99.0", "≥98%") is None

    def test_flags_handwritten_reading_alone(self):
        rs = [_r(19, "洗脱液纯度", "≥98%", "49.0", in_spec=False)]
        hit = uncorroborated(rs)
        assert len(hit) == 1
        assert hit[0].cause == CAUSE_OCR_DIGIT_CONFUSION
        assert hit[0].detail == "99.0"

    def test_printed_reading_not_salvaged(self):
        rs = [_r(19, "洗脱液纯度", "≥98%", "49.0",
                 source="printed", in_spec=False)]
        assert uncorroborated(rs) == []

    def test_triple_state_stays_out_without_source(self):
        """旧调用点（不带来源）口径不变 —— 否则 spec_guard 会把真超差全删。"""
        assert _triple_state("≥98%", "49.0") == "out"
        assert _triple_state("≥98%", "49.0", "handwritten") == "unverifiable"


# ---------------------------------------------------------------------------
# 规则层接入：p19 转核对集、p26 只降孤立点、真超差不动
# ---------------------------------------------------------------------------

def _p19_page():
    return [{
        "page": 19,
        "steps": [{
            "step_no": "8",
            "parameters": [{
                "name": "洗脱液纯度", "spec_range": "≥98%", "value": "49.0",
                "unit": "%", "value_source": "handwritten",
            }],
        }],
    }]


def _p26_page():
    values = [("12:10", "45.6"), ("13:23", "4.8"), ("15:22", "4.3"),
              ("17:24", "4.1"), ("19:21", "4.0"), ("21:20", "3.9"),
              ("23:20", "3.9")]
    return [{
        "page": 26,
        "steps": [{
            "step_no": "5",
            "measurements": [
                {"time": t, "values": {
                    "温度（0~5°C）": {"spec": "0~5", "actual": v, "unit": "°C",
                                      "value_source": "handwritten"},
                }}
                for t, v in values
            ],
        }],
    }]


class TestRuleIntegration:
    def test_p19_becomes_unverifiable_manual(self):
        findings = _check_param_out_of_spec(_p19_page(), [])
        assert len(findings) == 1
        f = findings[0]
        assert f["type"] == "spec_unverifiable"
        assert f["severity"] == "info"
        assert f["evidence_strength"] == "unreadable"
        assert "99.0" in f["description"]

    def test_p26_outlier_downgraded_rest_untouched(self):
        findings = _check_param_out_of_spec(_p26_page(), [])
        assert len(findings) == 1
        f = findings[0]
        assert f["type"] == "spec_unverifiable"
        assert f["evidence_strength"] == "unreadable"
        assert "45.6" in f["description"]

    def test_genuine_out_of_spec_stays(self):
        """p45「水洗压力 0-14」对 0.1~0.2MPa：不是形近误读，必须保持主清单。"""
        pages = [{
            "page": 45,
            "steps": [{"step_no": "2", "parameters": [{
                "name": "水洗压力", "spec_range": "0.1~0.2MPa", "value": "0-14",
                "unit": "MPa", "value_source": "handwritten",
            }]}],
        }]
        findings = _check_param_out_of_spec(pages, [])
        assert [f["type"] for f in findings] == ["param_out_of_spec"]


# ---------------------------------------------------------------------------
# LLM 复核层同源：p19 的 llm_page 重复条目必须一并抑制（留痕）
# ---------------------------------------------------------------------------

class TestSpecGuardCorroboration:
    def _p19_structured(self, source="handwritten"):
        return {"steps": [{"parameters": [{
            "name": "洗脱液纯度", "spec_range": "≥98%", "value": "49.0",
            "value_source": source,
        }]}]}

    def _p19_llm_finding(self):
        return {
            "page": 19, "type": "param_out_of_spec", "source": "llm_page",
            "severity": "warning",
            "description": "洗脱液纯度实测值49.0%低于规格要求≥98%",
            "ocr_text": "洗脱液★纯度应≥98%。 日期 洗脱液纯度 2015.01.23 49.0 %",
        }

    def test_p19_duplicate_suppressed_with_reason(self):
        kept, sup = drop_unfounded_spec_findings(
            [self._p19_llm_finding()], self._p19_structured())
        assert kept == []
        assert len(sup) == 1
        assert sup[0]["reason"]
        assert sup[0]["evidence"]["states"] == ["unverifiable"]

    def test_printed_value_keeps_llm_finding(self):
        kept, sup = drop_unfounded_spec_findings(
            [self._p19_llm_finding()], self._p19_structured("printed"))
        assert len(kept) == 1
        assert sup == []

    def test_p26_duplicate_suppressed_by_majority(self):
        structured = {
            "steps": [{"measurements": [
                {"values": {"温度（0~5°C）": {
                    "spec": "0~5", "actual": v, "value_source": "handwritten"}}}
                for v in ("45.6", "4.8", "4.3", "4.1", "4.0", "3.9", "3.9")
            ]}],
        }
        f = {
            "page": 26, "type": "param_out_of_spec", "source": "llm_page",
            "severity": "warning",
            "description": "步骤5中，时间12:10的温度记录值45.6°C超出规格范围0~5°C。",
            "ocr_text": "温度（0~5°C） 12:10 45.6",
        }
        kept, sup = drop_unfounded_spec_findings([f], structured)
        assert kept == []
        assert len(sup) == 1
