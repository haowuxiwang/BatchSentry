"""B12-1：字段存在性由表头/表单标签决定（三态门控）。

为什么单写一组：
- 新模块 `core.table_headers` 的判据本身（True/False/None）要逐槽位钉住；
- 规则层 `_check_completeness` 必须在**四个**出口（time/operator/reviewer/qa）
  都接上同一份 presence —— 只接一个出口时，其余三类的误报会原样留下；
- 还有一条**反向**护栏：`_blank_slot_findings` 的空槽位不许被门控吞掉
  （它有"同角色另有具名签署"作证，与"整类缺失"不是同一族事实）。

样本取自 51 页丝裂霉素记录（job `21c764aa-70e`）的真实表头形态：
材料清单没有时间/QA 列；岗位记录表是 `序号/…/记录数据/签名`（单签名列同时
承载操作者与复核者）；p33 明确有 `时间/操作者/复核者`。
"""
from __future__ import annotations

from core.rules.rule_doc import _check_completeness
from core.table_headers import SLOT_KINDS, field_presence


def _table(rows: list[list[str]]) -> str:
    body = "".join(
        "<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows
    )
    return f"<table>{body}</table>"


MATERIAL = _table([["物料名称", "规格", "数量"], ["磷酸", "分析纯", "5"]])
RECORD_FORM = _table([
    ["序号", "岗位操作指导", "操作参数", "记录数据", "签名"],
    ["1", "放罐", "按 SOP 执行", "09:00", "王伟力"],
])
TIME_FORM = _table([
    ["时间", "D2101", "D2102", "操作者", "复核者"],
    ["09:00", "0.8", "0.7", "王伟力", "吴伟胜"],
])
FULL_FORM = _table([
    ["时间", "操作人", "复核人", "QA"],
    ["09:00", "王伟力", "吴伟胜", "赵阿巧"],
])


def _step(step_no: str, *, with_time: bool, sigs: list[dict] | None = None) -> dict:
    step: dict = {"step_no": step_no, "operation": "放罐"}
    if with_time:
        step["start_time"] = "09:00"
    if sigs:
        step["signatures"] = sigs
    return step


def _descs(findings: list[dict]) -> str:
    return "\n".join(f["description"] for f in findings)


# ===========================================================================
# 判据本身
# ===========================================================================
class TestFieldPresence:
    def test_no_table_is_unknown_for_every_slot(self):
        """纯文本页/扫描页：读不到表 ⇒ 全部 None（保持旧行为，绝不抑制）。"""
        assert field_presence("") == dict.fromkeys(SLOT_KINDS)
        assert field_presence("第 6 页 岗位操作指导 放罐 09:00 王伟力") == dict.fromkeys(
            SLOT_KINDS
        )

    def test_material_list_has_none_of_the_four_slots(self):
        got = field_presence(MATERIAL)
        assert got == {"time": False, "operator": False, "reviewer": False, "qa": False}

    def test_record_form_with_signature_column_keeps_operator_and_reviewer(self):
        """单签名列同时承载操作者与复核者（实测 p6 数据格写“操作者…复核者…”）。"""
        got = field_presence(RECORD_FORM)
        assert got["operator"] is True
        assert got["reviewer"] is True
        assert got["time"] is False, "「记录数据」不是时间栏 —— 那是抽取问题，别当模板缺失"
        assert got["qa"] is False

    def test_explicit_columns_are_present(self):
        got = field_presence(TIME_FORM)
        assert got["time"] is True
        assert got["operator"] is True
        assert got["reviewer"] is True
        assert got["qa"] is False

    def test_key_value_signature_block_counts(self):
        """签名区常是 key-value 表（标签在首列），表头识别看不到，必须兜底。"""
        raw = _table([["复核人", ""], ["操作人", ""]])
        got = field_presence(raw)
        assert got["operator"] is True
        assert got["reviewer"] is True

    def test_long_narrative_is_not_a_column_label(self):
        """长单元格是叙述，不是栏名 —— 否则每一页都会“存在 QA 栏”。"""
        raw = _table([["说明", "▲有下划线标志的为质量控制点"]])
        assert field_presence(raw)["qa"] is False


# ===========================================================================
# 规则层四个出口
# ===========================================================================
class TestCompletenessGating:
    def test_material_page_reports_no_structural_missing(self):
        """材料清单页：time/operator/reviewer/qa 四类全部不报。"""
        pages = [{
            "page": 3,
            "raw_html": MATERIAL,
            "steps": [_step("1", with_time=False), _step("2", with_time=True)],
        }]
        got = _check_completeness(pages)
        assert got == [], got

    def test_explicit_columns_still_report_all_four(self):
        """正对照：栏明确存在（且空白）⇒ 四条都必须报，不得被门控误伤。"""
        pages = [{
            "page": 33,
            "raw_html": FULL_FORM,
            "steps": [
                _step("1", with_time=False),
                _step("2", with_time=True),
            ],
        }]
        text = _descs(_check_completeness(pages))
        assert "缺少执行时间记录" in text
        assert "未识别到操作人签名" in text
        assert "未识别到复核人签名" in text
        assert "未识别到 QA 签名" in text

    def test_without_raw_html_behaviour_is_unchanged(self):
        """老路径（无 raw_html）必须原样：三态里的 None 不抑制任何一条。"""
        pages = [{"page": 8, "steps": [_step("1", with_time=True)]}]
        text = _descs(_check_completeness(pages))
        assert "未识别到操作人签名" in text
        assert "未识别到复核人签名" in text
        assert "未识别到 QA 签名" in text

    def test_signature_column_keeps_signature_findings_but_drops_qa(self):
        pages = [{
            "page": 6,
            "raw_html": RECORD_FORM,
            "steps": [_step("1", with_time=True)],
        }]
        text = _descs(_check_completeness(pages))
        assert "未识别到操作人签名" in text
        assert "未识别到复核人签名" in text
        assert "未识别到 QA 签名" not in text

    def test_blank_slot_findings_are_not_gated(self):
        """反向护栏：空槽位有内部证据，模板无签名栏也不许吞。"""
        sigs = [
            {"role": "reviewer", "name": "陈一", "sign_time": "2025.06.30"},
            {"role": "reviewer", "name": "", "sign_time": ""},
        ]
        pages = [{
            "page": 8,
            "raw_html": MATERIAL,
            "steps": [_step("1", with_time=True, sigs=sigs)],
        }]
        text = _descs(_check_completeness(pages))
        assert "复核人签名栏" in text
