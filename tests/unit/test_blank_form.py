"""P0：空白模板判定（无执行证据 ⇒ 缺失类结论折叠为一条文档级提示）。"""
from __future__ import annotations

from core.blank_form import (
    content_pages,
    is_absence_claim,
    is_unfilled_page,
    reduce_blank_form_noise,
    unfilled_pages,
)
from core.finding_quality import is_document_scope, is_readability_summary


def _blank_structured(step_no="6", operation="浓缩操作"):
    """未填写的表单页：有工序，但时间/签名/勾选/读数全空。"""
    return {
        "steps": [{
            "step_no": step_no,
            "operation": operation,
            "start_time": "",
            "end_time": "",
            "operator": "",
            "reviewer": "",
            "signatures": [{"role": "operator", "name": "", "sign_time": ""}],
            "checks": [{"item": "状态是否符合", "selected": "无法识别"}],
            "parameters": [{"name": "甲苯批号", "value": "JB2067011N"}],
            "measurements": [],
        }],
    }


def _filled_structured():
    data = _blank_structured()
    data["steps"][0]["signatures"] = [{"role": "operator", "name": "张三", "sign_time": ""}]
    return data


_RAW_BLANK = (
    "<table><tr><td>序号</td><td>岗位操作指导</td><td>操作参数</td>"
    "<td>记录数据</td><td>签名</td></tr>"
    "<tr><td>6</td><td>浓缩操作</td><td>浓缩开始时间</td><td>时 分</td>"
    "<td>操作者</td></tr></table>"
)
_RAW_FILLED = _RAW_BLANK.replace("时 分", "14时 25分")


def _absence(page, desc="第6页 工序6 未识别到操作人签名"):
    return {
        "page": page, "type": "completeness", "severity": "warning",
        "description": desc, "ocr_text": "step_no=6 operator=空",
        "operator": "", "source": "rule",
    }


class TestPageClassification:
    def test_blank_page_detected(self):
        assert is_unfilled_page(_blank_structured(), _RAW_BLANK)

    def test_signature_makes_it_filled(self):
        assert not is_unfilled_page(_filled_structured(), _RAW_BLANK)

    def test_time_in_raw_makes_it_filled(self):
        """原文出现「14时 25分」⇒ 有执行证据，不判空白。"""
        assert not is_unfilled_page(_blank_structured(), _RAW_FILLED)

    def test_selected_checkbox_makes_it_filled(self):
        data = _blank_structured()
        data["steps"][0]["checks"] = [{"item": "X", "selected": "是"}]
        assert not is_unfilled_page(data, _RAW_BLANK)

    def test_measurement_actual_makes_it_filled(self):
        data = _blank_structured()
        data["steps"][0]["measurements"] = [
            {"time": "", "values": {"温度": {"actual": "25"}}},
        ]
        assert not is_unfilled_page(data, _RAW_BLANK)

    def test_start_time_makes_it_filled(self):
        data = _blank_structured()
        data["steps"][0]["start_time"] = "14:20"
        assert not is_unfilled_page(data, _RAW_BLANK)

    def test_non_dict_measurement_is_skipped(self):
        data = _blank_structured()
        data["steps"][0]["measurements"] = ["垃圾数据", {"values": {"x": "y"}}]
        assert is_unfilled_page(data, _RAW_BLANK)

    def test_cover_page_without_steps_ignored(self):
        data = {"steps": [], "page_info": {"title": "封面"}}
        assert not is_unfilled_page(data, "")
        assert content_pages({1: data}) == []

    def test_unfilled_pages_sorted(self):
        pages = {3: _blank_structured(), 1: _blank_structured(),
                 2: _filled_structured()}
        assert unfilled_pages(pages, {}) == [1, 3]


class TestAbsenceClaim:
    def test_missing_signature_is_absence(self):
        assert is_absence_claim(_absence(3))

    def test_param_out_of_spec_never_absence(self):
        assert not is_absence_claim({
            "type": "param_out_of_spec", "description": "温度超出规格",
        })

    def test_non_dict_is_not_absence(self):
        assert not is_absence_claim("垃圾数据")

    def test_batch_number_incomplete_not_folded(self):
        """「批号不完整」是内容缺陷，不因整页未填而消失。"""
        assert not is_absence_claim({
            "type": "completeness", "description": "批号不完整，仅显示后缀-04",
        })


class TestReduceBlankForm:
    def _pages(self):
        return {p: _blank_structured() for p in (3, 4, 5)}

    def test_document_folds_absence_claims(self):
        findings = [
            _absence(3), _absence(4, "第4页 工序 未填写开始时间"),
            _absence(5), {"page": 3, "type": "batch_inconsistency",
                          "severity": "critical", "description": "批号不一致"},
        ]
        kept, report = reduce_blank_form_noise(
            findings, structured_by_page=self._pages(), raw_by_page={},
        )
        assert report["folded"] == 3
        notice = report["notice"]
        assert notice is not None
        assert is_document_scope(notice)
        assert is_readability_summary(notice)
        assert notice["evidence_strength"] == "unreadable"
        # 实质缺陷保留 + 一条摘要
        assert len(kept) == 2
        assert any(f["type"] == "batch_inconsistency" for f in kept)

    def test_below_min_pages_untouched(self):
        pages = {3: _blank_structured(), 4: _blank_structured()}
        findings = [_absence(3), _absence(4)]
        kept, report = reduce_blank_form_noise(
            findings, structured_by_page=pages, raw_by_page={},
        )
        assert report["folded"] == 0
        assert kept == findings

    def test_ratio_guard_keeps_filled_documents(self):
        """未填写页占比不足 60% ⇒ 不动（真实填写记录不得被误判）。"""
        pages = {p: _blank_structured() for p in (3, 4, 5)}
        pages.update({p: _filled_structured() for p in (6, 7, 8)})
        kept, report = reduce_blank_form_noise(
            [_absence(3)], structured_by_page=pages, raw_by_page={},
        )
        assert report["folded"] == 0
        assert kept == [_absence(3)]

    def test_aggregated_summary_not_reaggregated(self):
        from core.finding_noise import completeness_family
        notice = reduce_blank_form_noise(
            [_absence(3), _absence(4), _absence(5)],
            structured_by_page=self._pages(), raw_by_page={},
        )[1]["notice"]
        assert completeness_family(notice) is None

    def test_notice_truncates_long_page_list(self):
        pages = {p: _blank_structured() for p in range(2, 16)}
        findings = [_absence(p) for p in pages]
        _, report = reduce_blank_form_noise(
            findings, structured_by_page=pages, raw_by_page={},
        )
        assert "等 14 页" in report["notice"]["description"]

    def test_no_absence_claims_leaves_findings_untouched(self):
        pages = {p: _blank_structured() for p in (3, 4, 5)}
        findings = [{"page": 3, "type": "batch_inconsistency", "description": "批号不一致"}]
        kept, report = reduce_blank_form_noise(
            findings, structured_by_page=pages, raw_by_page={},
        )
        assert report["folded"] == 0 and report["notice"] is None
        assert kept == findings
