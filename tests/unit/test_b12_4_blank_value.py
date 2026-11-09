"""B12-4：N/A 与划线行 —— 「不适用」不是「没填」。

判据分两层（都是**机器事实**，不是按描述关键词猜）：
  · `core.blank_value` —— 值的三态归一（空 / N/A / struck）；
  · `core.rules.llm_guard_checks` —— 用同页结构化值与原表形态反证 LLM 断言。
"""
from __future__ import annotations

import pytest

from core.blank_value import (
    is_blank_or_na,
    is_empty_value,
    is_na_value,
    is_struck,
)
from core.rules.llm_finding_guard import review_llm_findings
from core.rules.llm_guard_checks import check_na_value_claim, check_trailing_blank_rows


class TestBlankValue:
    @pytest.mark.parametrize("value", [None, "", "   ", "\n\t"])
    def test_empty(self, value):
        assert is_empty_value(value) is True
        assert is_na_value(value) is False
        assert is_blank_or_na(value) is True

    @pytest.mark.parametrize("value", [
        "n/a", "N/A", "n／a", "NA", "na", "n.a.", "无", "没有",
        "不适用", "不适用（n/a）", "—", "－", "-", "/", "／", "空", "未填", "略",
    ])
    def test_na(self, value):
        assert is_na_value(value) is True
        assert is_empty_value(value) is False   # N/A 是**已填的答案**
        assert is_blank_or_na(value) is True

    @pytest.mark.parametrize("value", ["0", "否", "是", "不合格", "null", "N A 1"])
    def test_not_na(self, value):
        assert is_na_value(value) is False
        assert is_empty_value(value) is False

    def test_numeric_zero_is_a_value(self):
        """`0` 是读数，不是空（最容易写错的一条）。"""
        assert is_blank_or_na(0) is False

    def test_struck_fail_open(self):
        assert is_struck({"struck": True}) is True
        assert is_struck({"struck": "true"}) is True     # 抽取器偶尔给字符串
        assert is_struck({"struck": False}) is False
        assert is_struck({}) is False
        assert is_struck(None) is False
        assert is_struck("struck") is False


class TestNaValueClaim:
    def _finding(self, desc, source="llm_page"):
        return {"page": 3, "type": "completeness", "description": desc,
                "source": source, "severity": "warning"}

    def _structured(self, name, value):
        return {"page_info": {}, "steps": [{
            "step_no": "1", "parameters": [{"name": name, "value": value}],
        }]}

    def test_named_field_with_na_is_contradicted(self):
        f = self._finding("第3页「上批产品名称/批号」字段内容为空。")
        s = self._structured("上批产品名称/批号", "n/a")
        reason = check_na_value_claim(f, s)
        assert reason and "N/A" in reason

    def test_truly_empty_field_is_kept(self):
        """负向对照：真空白**不得**被 N/A 归一洗掉。"""
        f = self._finding("第3页「上批产品名称/批号」字段内容为空。")
        s = self._structured("上批产品名称/批号", "")
        assert check_na_value_claim(f, s) is None

    def test_unnamed_field_is_kept(self):
        f = self._finding("第3页 某栏内容为空。")
        s = self._structured("上批产品名称/批号", "n/a")
        assert check_na_value_claim(f, s) is None

    def test_rule_source_is_not_suppressed(self):
        """规则层是确定性判据，守卫链不得替它收权。"""
        f = self._finding("第3页「上批产品名称/批号」字段内容为空。", source="rule")
        s = self._structured("上批产品名称/批号", "n/a")
        assert check_na_value_claim(f, s) is None

    def test_no_structured_data_fails_open(self):
        f = self._finding("第3页「上批产品名称/批号」字段内容为空。")
        assert check_na_value_claim(f, None) is None

    def test_measurement_column_with_na(self):
        f = self._finding("「回流_压力」栏内容为空。")
        s = {"steps": [{"measurements": [{"values": {
            "回流_压力": {"actual": "N/A"}}}]}]}
        assert check_na_value_claim(f, s) is not None


def _table(rows: list[str]) -> str:
    body = "".join(f"<tr>{r}</tr>" for r in rows)
    return f"<table border=1><tr><td>时间</td><td>流量</td></tr>{body}</table>"


_FILLED = "<td>10:38</td><td>35</td>"
_BLANK = "<td></td><td></td>"


class TestTrailingBlankRows:
    def _finding(self, desc, source="llm_page"):
        return {"page": 8, "type": "completeness", "description": desc,
                "source": source, "severity": "warning"}

    def test_trailing_blank_rows_are_unused_template(self):
        raw = _table([_FILLED, _FILLED, _FILLED, _BLANK, _BLANK, _BLANK])
        f = self._finding("第8页 表格中存在多行空白数据行（从第8行开始）。")
        reason = check_trailing_blank_rows(f, raw)
        assert reason and "印刷表单" in reason

    def test_mid_table_blank_rows_are_kept(self):
        """正向对照：夹在已填记录中间的空白行可能是真漏填 ⇒ 不动。"""
        raw = _table([_FILLED, _BLANK, _FILLED, _BLANK, _BLANK])
        f = self._finding("第8页 表格中存在多行空白数据行。")
        assert check_trailing_blank_rows(f, raw) is None

    def test_single_trailing_blank_row_is_kept(self):
        raw = _table([_FILLED, _FILLED, _BLANK])
        f = self._finding("第8页 表格中存在空白数据行。")
        assert check_trailing_blank_rows(f, raw) is None

    def test_row_marker_only_row_counts_as_blank(self):
        """只写了行号 `9` 的行是模板行号，不是数据。"""
        raw = _table([_FILLED, _FILLED, "<td>9</td><td></td>", "<td>10</td><td></td>"])
        f = self._finding("第8页 表格末尾存在多行空白数据行。")
        assert check_trailing_blank_rows(f, raw) is not None

    def test_no_blank_row_claim_is_kept(self):
        raw = _table([_FILLED, _BLANK, _BLANK])
        f = self._finding("第8页 表格中有一处读数可疑。")
        assert check_trailing_blank_rows(f, raw) is None

    def test_struck_measurement_row_suppresses(self):
        raw = "<table><tr><td>时间</td></tr></table>"
        f = self._finding("第8页 表格中存在多行空白数据行。")
        s = {"steps": [{"measurements": [{"struck": True, "values": {}}]}]}
        assert check_trailing_blank_rows(f, raw, s) is not None


class TestGuardIntegration:
    def test_na_claim_is_suppressed_end_to_end(self):
        f = {"page": 3, "type": "completeness", "source": "llm_page",
             "severity": "warning",
             "description": "第3页「上批产品名称/批号」字段内容为空。"}
        s = {"steps": [{"parameters": [
            {"name": "上批产品名称/批号", "value": "n/a"}]}]}
        kept, _down, suppressed = review_llm_findings(
            [f], structured_by_page={3: s}, raw_by_page={3: ""})
        assert kept == []
        assert suppressed and suppressed[0]["evidence"]["guard_layer"] == "L1-na-value"

    def test_real_blank_rows_still_kept_end_to_end(self):
        f = {"page": 8, "type": "completeness", "source": "llm_page",
             "severity": "warning",
             "description": "第8页 表格中存在多行空白数据行。"}
        raw = _table([_FILLED, _BLANK, _FILLED, _BLANK, _BLANK])
        kept, _down, suppressed = review_llm_findings(
            [f], structured_by_page={8: {}}, raw_by_page={8: raw})
        assert len(kept) == 1 and not suppressed
