"""E3：N/A 划线约定的四个证据型判据 —— 合成样本回归。

实证背景（job 3a1b6095，5 条 rejected 误报）：原页既无 N/A 字符串、结构化
也无 struck 标记，既有 B12-4 判据够不着。四个新判据只认**表格形态**的机器
证据，全部 fail-open（无证据不抑制）：

- A ``check_anomaly_checkbox_claim``：同表「☐ 有 / ☑ 无」已勾「无」⇒
  异常现象栏留白属正常填写（p7 形态；p27 双未勾 ⇒ 必须保留）；
- B ``check_sig_covered_blank_rows``：末尾空白行全被签名 rowspan 覆盖 ⇒
  未用模板行（p22 形态：含日期+噪声收尾行与合并格汇总行）；
- C ``check_tail_date_claim``：收尾行日期 = 页头生产日期 + 签名覆盖 ⇒
  收尾签署日期不是误置数据（p17 形态）；
- D ``check_label_row_filled_claim``：标签行签名与日期均已填写 ⇒
  「需确认是否完整」无缺失事实支撑（p36 形态）。

全部样本为合成数据（张三/李四、2024.03.xx），不含真实批号/人名。
"""
from __future__ import annotations

from core.rules.llm_guard_checks import (
    _sig_blocks,
    _span_grid,
    check_anomaly_checkbox_claim,
    check_label_row_filled_claim,
    check_sig_covered_blank_rows,
    check_tail_date_claim,
)
from core.rules.llm_finding_guard import _layer_of, review_llm_findings


def _f(desc, *, page=1, ftype="completeness", source="llm_page", sev="warning"):
    return {"page": page, "type": ftype, "description": desc,
            "source": source, "severity": sev}


def _sig_meas_table(n_data=2, trailing=(), *, rowspan=None, summary=False):
    """合成测量表：表头 时间|读数|操作者|复核者 + n_data 数据行 + trailing 行。

    签名格挂在首条数据行，rowspan 默认覆盖全部后续行（含 trailing/summary）。
    ``rowspan=1`` 表示逐行签名（无跨行覆盖）。trailing 元素是原样 HTML 格串。
    """
    trailing = list(trailing)
    total = n_data + len(trailing) + (1 if summary else 0)
    rs = total if rowspan is None else rowspan
    head = "<tr><td>时间</td><td>读数</td><td>操作者</td><td>复核者</td></tr>"
    rows = []
    for i in range(n_data):
        if rs == 1:
            sig = "<td>张三</td><td>李四</td>"
        else:
            sig = (f'<td rowspan="{rs}">张三</td><td rowspan="{rs}">李四</td>'
                   if i == 0 else "")
        rows.append(f"<tr><td>10:0{i}</td><td>0.{i + 1}</td>{sig}</tr>")
    rows.extend(f"<tr>{cells}</tr>" for cells in trailing)
    if summary:
        rows.append('<tr><td colspan="2">物料用量汇总：10.5 kg</td></tr>')
    return "<table>" + head + "".join(rows) + "</table>"


_BLANK2 = "<td></td><td></td>"
_EMPTY_CLAIM = "步骤7中异常现象栏的报告人、处理措施和处理人字段留白未填写"
_BLANK_ROW_CLAIM = "表格中存在空白数据行（第5、6行），可能为记录中断。"


# ── A：异常现象栏空白 ⇄ 勾「无」────────────────────────────────────────

class TestAnomalyCheckbox:
    def test_checked_no_suppresses(self):
        raw = ("<table><tr><td>生产有无异常</td><td>☐ 有 / ☑ 无</td></tr>"
               "<tr><td>异常现象</td><td>发现问题：报告人：</td>"
               "<td>处理措施：处理人：</td></tr></table>")
        reason = check_anomaly_checkbox_claim(_f(_EMPTY_CLAIM), raw)
        assert reason is not None and "已勾选「无」" in reason

    def test_both_unchecked_kept(self):
        # p27 形态：□有/□无 双未勾 ⇒ 无机器证据，不抑制（fail-open）。
        raw = ("<table><tr><td>生产有无异常</td><td>□有/□无</td></tr>"
               "<tr><td>异常现象</td><td>发现问题：报告人：</td></tr></table>")
        assert check_anomaly_checkbox_claim(_f(_EMPTY_CLAIM), raw) is None

    def test_checked_yes_kept(self):
        raw = ("<table><tr><td>生产有无异常</td><td>☑ 有 / ☐ 无</td></tr>"
               "<tr><td>异常现象</td><td>发现问题：报告人：</td></tr></table>")
        assert check_anomaly_checkbox_claim(_f(_EMPTY_CLAIM), raw) is None

    def test_checkbox_in_other_table_kept(self):
        raw = ("<table><tr><td>☐ 有 / ☑ 无</td></tr></table>"
               "<table><tr><td>异常现象</td><td>报告人：</td></tr></table>")
        assert check_anomaly_checkbox_claim(_f(_EMPTY_CLAIM), raw) is None

    def test_non_llm_source_untouched(self):
        raw = "<table><tr><td>☐ 有 / ☑ 无</td><td>异常现象 报告人</td></tr></table>"
        assert check_anomaly_checkbox_claim(
            _f(_EMPTY_CLAIM, source="rule"), raw) is None


# ── B：末尾空白行 ⇄ 签名 rowspan 覆盖 ──────────────────────────────────

class TestSigCoveredBlankRows:
    def test_trailing_blanks_covered_suppresses(self):
        raw = _sig_meas_table(trailing=[_BLANK2, _BLANK2])
        reason = check_sig_covered_blank_rows(_f(_BLANK_ROW_CLAIM), raw)
        assert reason is not None and "签名栏跨行覆盖" in reason

    def test_closing_row_and_summary_between(self):
        # p22 形态：空白 + 日期噪声收尾行 + 空白，签名 rowspan 连合并格
        # 汇总行一起覆盖 —— 汇总行不是数据行，不破坏"末尾"判定。
        raw = _sig_meas_table(
            trailing=[_BLANK2, "<td></td><td>1V 5 143 2024.03.05</td>", _BLANK2],
            summary=True,
        )
        assert check_sig_covered_blank_rows(_f(_BLANK_ROW_CLAIM), raw) is not None

    def test_mid_block_blanks_kept(self):
        # 中段空行：数据行之间夹空白（签名 rowspan 覆盖到空白后的数据行）
        # ⇒ 不是未用模板行，保留。
        raw = _sig_meas_table(n_data=1, trailing=[_BLANK2, _BLANK2], rowspan=4)
        raw = raw.replace(
            "</table>",
            "<tr><td>11:00</td><td>0.9</td></tr></table>",
        )
        assert check_sig_covered_blank_rows(_f(_BLANK_ROW_CLAIM), raw) is None

    def test_single_blank_kept(self):
        raw = _sig_meas_table(trailing=[_BLANK2])
        assert check_sig_covered_blank_rows(_f(_BLANK_ROW_CLAIM), raw) is None

    def test_no_signature_columns_kept(self):
        raw = ("<table><tr><td>时间</td><td>读数</td></tr>"
               "<tr><td>10:00</td><td>0.1</td></tr>"
               f"<tr>{_BLANK2}</tr><tr>{_BLANK2}</tr></table>")
        assert check_sig_covered_blank_rows(_f(_BLANK_ROW_CLAIM), raw) is None

    def test_per_row_signature_kept(self):
        # 逐行签名（无 rowspan）：空白行没有被任何签署覆盖 ⇒ 保留。
        raw = _sig_meas_table(trailing=[_BLANK2, _BLANK2], rowspan=1)
        assert check_sig_covered_blank_rows(_f(_BLANK_ROW_CLAIM), raw) is None

    def test_unrelated_claim_kept(self):
        raw = _sig_meas_table(trailing=[_BLANK2, _BLANK2])
        assert check_sig_covered_blank_rows(_f("温度超出范围"), raw) is None

    def test_non_llm_source_untouched(self):
        raw = _sig_meas_table(trailing=[_BLANK2, _BLANK2])
        assert check_sig_covered_blank_rows(
            _f(_BLANK_ROW_CLAIM, source="rule"), raw) is None


# ── C：收尾行日期 ⇄ 页头生产日期 ───────────────────────────────────────

_TAIL_CLAIM = ("表格末尾出现日期'2024.03.05'，与生产日期一致，但位置在数据行之后，"
               "可能为记录日期或误置，需人工核查。")
_HEADER = "<div>生产日期：2024年03月05日</div>"
_CLOSING = "<td></td><td>n 4 2024.03.05</td>"


def _tail_raw(closing=_CLOSING, header=_HEADER, **kw):
    return header + _sig_meas_table(trailing=[closing], **kw)


class TestTailDate:
    def test_tail_date_matches_header_suppresses(self):
        reason = check_tail_date_claim(
            _f(_TAIL_CLAIM, ftype="suspicious_date"), _tail_raw())
        assert reason is not None and "收尾签署日期" in reason

    def test_date_mismatch_kept(self):
        raw = _tail_raw(closing="<td></td><td>n 4 2024.03.09</td>")
        assert check_tail_date_claim(
            _f(_TAIL_CLAIM, ftype="suspicious_date"), raw) is None

    def test_no_header_date_kept(self):
        assert check_tail_date_claim(
            _f(_TAIL_CLAIM, ftype="suspicious_date"),
            _tail_raw(header="")) is None

    def test_no_tail_wording_kept(self):
        desc = "日期'2024.03.05'与规格不符，需人工核查。"
        assert check_tail_date_claim(
            _f(desc, ftype="suspicious_date"), _tail_raw()) is None

    def test_wrong_type_kept(self):
        assert check_tail_date_claim(_f(_TAIL_CLAIM), _tail_raw()) is None

    def test_closing_not_sig_covered_kept(self):
        raw = (_HEADER + "<table><tr><td>时间</td><td>读数</td></tr>"
               "<tr><td>10:00</td><td>0.1</td></tr>"
               f"<tr>{_CLOSING}</tr></table>")
        assert check_tail_date_claim(
            _f(_TAIL_CLAIM, ftype="suspicious_date"), raw) is None

    def test_closing_with_real_data_kept(self):
        # 末行除日期外还有真实读数 ⇒ 不是收尾行，保留。
        raw = _tail_raw(closing="<td>10:09</td><td>0.77 2024.03.05</td>")
        assert check_tail_date_claim(
            _f(_TAIL_CLAIM, ftype="suspicious_date"), raw) is None

    def test_no_cited_date_kept(self):
        desc = "表格末尾存在可疑记录，需人工核查。"
        assert check_tail_date_claim(
            _f(desc, ftype="suspicious_date"), _tail_raw()) is None

    def test_cited_date_not_header_kept(self):
        # 描述引用的日期 ≠ 页头生产日期 ⇒ 无"收尾签署"证据，保留。
        desc = "表格末尾出现日期'2024.03.09'，位置在数据行之后，需人工核查。"
        assert check_tail_date_claim(
            _f(desc, ftype="suspicious_date"), _tail_raw()) is None

    def test_non_llm_source_untouched(self):
        assert check_tail_date_claim(
            _f(_TAIL_CLAIM, ftype="suspicious_date", source="rule"),
            _tail_raw()) is None


# ── D：标签行签名日期齐全 ⇄ 「需确认是否完整」──────────────────────────

_LABEL_CLAIM = ("记录审核信息栏中，表头为'车间负责人审核/日期'，需确认签名和日期"
                "是否完整；当前OCR显示签名和日期分开，但日期格式正常。")
_LABEL_ROW = ("<table><tr><td>车间负责人审核/日期：</td>"
              "<td>张三</td><td>2024.03.06</td></tr></table>")


class TestLabelRowFilled:
    def test_label_row_filled_suppresses(self):
        reason = check_label_row_filled_claim(_f(_LABEL_CLAIM), _LABEL_ROW)
        assert reason is not None and "签名与日期均已填写" in reason

    def test_label_row_missing_date_kept(self):
        raw = ("<table><tr><td>车间负责人审核/日期：</td>"
               "<td>张三</td><td></td></tr></table>")
        assert check_label_row_filled_claim(_f(_LABEL_CLAIM), raw) is None

    def test_label_row_missing_name_kept(self):
        raw = ("<table><tr><td>车间负责人审核/日期：</td>"
               "<td></td><td>2024.03.06</td></tr></table>")
        assert check_label_row_filled_claim(_f(_LABEL_CLAIM), raw) is None

    def test_label_not_in_table_kept(self):
        raw = "<table><tr><td>别的栏目：</td><td>张三</td><td>2024.03.06</td></tr></table>"
        assert check_label_row_filled_claim(_f(_LABEL_CLAIM), raw) is None

    def test_no_quoted_label_kept(self):
        assert check_label_row_filled_claim(
            _f("需确认签名和日期是否完整。"), _LABEL_ROW) is None

    def test_wrong_type_kept(self):
        assert check_label_row_filled_claim(
            _f(_LABEL_CLAIM, ftype="missing_value"), _LABEL_ROW) is None

    def test_non_llm_source_untouched(self):
        assert check_label_row_filled_claim(
            _f(_LABEL_CLAIM, source="rule"), _LABEL_ROW) is None


# ── 网格助手：防御分支（合成网格直测）──────────────────────────────────

class TestGridHelpers:
    def test_empty_tr_skipped(self):
        grid = _span_grid("<table><tr></tr><tr><td>x</td></tr></table>")
        assert len(grid) == 1

    def test_sig_blocks_skip_narrow_row(self):
        # 表头后的窄行（colspan 备注行）跳过，不挡后续数据块。
        grid = [
            [("时间", 0, False), ("操作者", 0, False)],
            [("备注", 1, False)],
            [("10:00", 2, False), ("张三", 2, False)],
            [("", 3, False), ("张三", 2, False)],
        ]
        blocks = list(_sig_blocks(grid))
        assert len(blocks) == 1
        assert [r for r, _ in blocks[0][1]] == [2, 3]

    def test_sig_blocks_skip_empty_signature(self):
        grid = [
            [("时间", 0, False), ("操作者", 0, False)],
            [("10:00", 1, False), ("", 1, False)],
            [("10:01", 2, False), ("张三", 2, False)],
            [("", 3, False), ("张三", 2, False)],
        ]
        blocks = list(_sig_blocks(grid))
        assert [r for r, _ in blocks[0][1]] == [2, 3]

    def test_sig_blocks_skip_continuation_origin(self):
        # 签名格是上方 rowspan 的延续（origin ≠ 本行）⇒ 不是块起点。
        grid = [
            [("时间", 0, False), ("操作者", 0, False)],
            [("10:00", 1, False), ("张三", 0, False)],
        ]
        assert list(_sig_blocks(grid)) == []

    def test_sig_blocks_break_on_narrow_block_row(self):
        # 块内遇到窄行即止；单行块（<2 行）不产出。
        grid = [
            [("时间", 0, False), ("读数", 0, False), ("操作者", 0, False)],
            [("10:00", 1, False), ("0.1", 1, False), ("张三", 1, False)],
            [("备注", 2, False)],
        ]
        assert list(_sig_blocks(grid)) == []


# ── 接线：抑制台账 + 层级标记 ──────────────────────────────────────────

class TestWiring:
    def test_review_suppresses_with_layer_tags(self):
        cases = [
            (_f(_EMPTY_CLAIM, page=1),
             "<table><tr><td>☐ 有 / ☑ 无</td><td>异常现象 报告人</td></tr></table>",
             "L1-anomaly-checkbox"),
            (_f(_BLANK_ROW_CLAIM, page=2),
             # p22 形态（收尾行+汇总行）：既有 check_trailing_blank_rows
             # 够不着，必须由新判据抑制，层级标记才可判别。
             _sig_meas_table(
                 trailing=[_BLANK2, "<td></td><td>1V 5 2024.03.05</td>", _BLANK2],
                 summary=True),
             "L1-sig-covered-blank-rows"),
            (_f(_TAIL_CLAIM, page=3, ftype="suspicious_date"),
             _tail_raw(), "L3-tail-date"),
            (_f(_LABEL_CLAIM, page=4), _LABEL_ROW, "L1-label-row-filled"),
        ]
        findings = [f for f, _raw, _tag in cases]
        raw_by_page = {f["page"]: raw for f, raw, _tag in cases}
        kept, _down, suppressed = review_llm_findings(
            findings, raw_by_page=raw_by_page)
        assert kept == []
        assert len(suppressed) == 4
        for s, (_f_, _raw, tag) in zip(suppressed, cases):
            assert s["evidence"]["guard_layer"] == tag
            assert _layer_of(s["reason"]) == tag

    def test_unchecked_checkbox_still_kept_end_to_end(self):
        # p27 形态端到端：双未勾 ⇒ 不抑制（fail-open 边界）。
        raw = ("<table><tr><td>生产有无异常</td><td>□有/□无</td></tr>"
               "<tr><td>异常现象</td><td>发现问题：报告人：</td></tr></table>")
        kept, _down, suppressed = review_llm_findings(
            [_f(_EMPTY_CLAIM)], raw_by_page={1: raw})
        assert suppressed == []
        assert len(kept) == 1