"""定向互证（`core/vision_crosscheck.py`）的报告渲染与比对口径护栏。

`test_vision_crosscheck.py` 已锁判定语义；这里补其余可观察分支：

- `format_report` 的四种状态标记、计数汇总、空结果文案；
- `_stringify` 对 None / dict / list / 标量的归一化；
- 数值/时间解析失败时退回字符串比较（口径不能崩）；
- text 类型只做字符串归一（不得按数值裁决）；
- 空 `cells` 直接返回空结果、不发模型请求。

无网络：使用记录调用的假客户端。
"""
import json

import pytest

from core.vision_crosscheck import (
    AGREE, DISAGREE, MUST_VERIFY, UNREADABLE,
    Cell, CellVerdict, CrossCheckResult, _stringify, crosscheck_cells, values_agree,
)


def _verdicts():
    return [
        CellVerdict("温度", "number", "30", "30.0", AGREE),
        CellVerdict("温度2", "number", "32", "54", DISAGREE, reason="两侧读数不同"),
        CellVerdict("时间", "time", "02:03", "", UNREADABLE, reason="视觉未读出"),
        CellVerdict("姓名", "text", "眭东鹏", "薛东鹏", MUST_VERIFY, reason="姓名不可自动裁决"),
    ]


# ── 1. 报告渲染 ───────────────────────────────────────────────────────


class TestFormatReport:
    def test_empty_result_has_explicit_wording(self):
        assert CrossCheckResult().format_report() == "（无可互证的单元格）"

    def test_all_status_marks_and_summary_counts(self):
        report = CrossCheckResult(verdicts=_verdicts()).format_report()
        assert "[agree" in report
        assert "!!" in report, "不一致必须有醒目标记"
        assert " ?" in report, "未读出不得显示为一致"
        assert " 。" in report, "不可裁决项需单独标记"
        assert "一致 1" in report
        assert "不一致 1" in report
        assert "待人工核对 3" in report
        assert "共 4" in report

    def test_counts_are_derived_from_status_not_from_input_order(self):
        only_agree = CrossCheckResult(verdicts=[_verdicts()[0]]).format_report()
        assert "一致 1" in only_agree
        assert "不一致 0" in only_agree
        assert "待人工核对 0" in only_agree

    def test_needs_human_covers_all_non_agree_statuses(self):
        vs = _verdicts()
        assert [v.needs_human for v in vs] == [False, True, True, True]
        res = CrossCheckResult(verdicts=vs)
        assert [v.key for v in res.needs_human] == ["温度2", "时间", "姓名"]
        assert [v.key for v in res.discrepancies] == ["温度2"]


# ── 2. _stringify 归一化 ──────────────────────────────────────────────


class TestStringify:
    def test_none_becomes_empty(self):
        assert _stringify(None) == ""

    def test_container_is_json_encoded_not_repr(self):
        assert _stringify({"a": 1}) == '{"a": 1}'
        assert _stringify(["x", "y"]) == '["x", "y"]'

    def test_scalar_is_stripped(self):
        assert _stringify("  30.0  ") == "30.0"
        assert _stringify(30) == "30"
        assert _stringify(False) == "False"


# ── 3. 比对口径的退路 ─────────────────────────────────────────────────


class TestComparisonFallbacks:
    def test_non_numeric_numbers_fall_back_to_string_equality(self):
        assert values_agree("number", "甲", "甲") is True
        assert values_agree("number", "甲", "乙") is False

    def test_non_matching_time_falls_back_to_string_equality(self):
        assert values_agree("time", "2:3", "2:3") is True, "解析不了的口径应退回字面比较"
        assert values_agree("time", "2:3", "02:03") is False

    def test_text_kind_is_string_normalized_only(self):
        """text 类型不做数值等价：`30.0kg` 与 `30` 不视为一致（避免越权裁决）。"""
        assert values_agree("text", "SOP-001 ", "SOP-001") is True
        assert values_agree("text", "文件编号：X", "文件编号:X") is True
        assert values_agree("text", "30.0kg", "30") is False

    def test_units_are_stripped_before_comparison(self):
        assert values_agree("number", "5%", "5")
        assert values_agree("time", "02:03", "02:03")


# ── 4. 空输入短路 ─────────────────────────────────────────────────────


class TestEmptyCellsShortCircuit:
    @pytest.mark.asyncio
    async def test_empty_cells_return_empty_result_without_model_call(self):
        class _Client:
            model = "fake-vlm"

            def __init__(self):
                self.calls = 0

            async def chat_json(self, *a, **k):
                self.calls += 1
                return {"unexpected": "1"}

        client = _Client()
        res = await crosscheck_cells(client, b"jpeg-bytes", [])

        assert res.verdicts == []
        assert res.model == ""
        assert res.raw_response == ""
        assert client.calls == 0, "无单元格时不得调用视觉模型（成本随字段数走）"


# ── 5. raw_response 可观测 ───────────────────────────────────────────


class TestRawResponseAudit:
    @pytest.mark.asyncio
    async def test_raw_response_records_parsed_payload_and_model(self):
        class _Client:
            model = "fake-vlm"

            async def chat_json(self, *a, **k):
                return {"温度": "54", "姓名": "薛东鹏"}

        cells = [Cell("温度", "number", "32"), Cell("姓名", "text", "眭东鹏")]
        res = await crosscheck_cells(_Client(), b"img", cells)

        assert res.model == "fake-vlm"
        assert json.loads(res.raw_response) == {"温度": "54", "姓名": "薛东鹏"}
        assert res.needs_human, "不一致 + 姓名均须人工核对"
