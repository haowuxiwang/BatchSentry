"""R18 清洗指令 → 清洗记录落实比对（P2）—— 判据与弃权边界。

R18 的保守性红线：证据不足必须弃权（指令工序 <2 或无清洗记录），
绝不把 OCR/结构失败当成"记录缺失"；也不比页数、不判多做、不判批次。
"""
from __future__ import annotations

from core.rules.rule_cleaning import (
    _check_cleaning_record_gap,
    _instruction_stages,
    _norm,
    _record_evidence,
)


def _page(pno: int, record_type: str, ops: list[str], title: str = "") -> dict:
    """构造规则层页字典（R18 只读 record_type / page_info / steps）。"""
    return {
        "page": pno,
        "record_type": record_type,
        "page_info": {"title": title},
        "steps": [
            {"step_no": i + 1, "operation": op} for i, op in enumerate(ops)
        ],
    }


def test_norm_strips_whitespace_and_punctuation():
    assert _norm("SP-1 树脂吸附") == "sp1树脂吸附"
    assert _norm(" 制备 / 浓缩 、过滤 ") == "制备浓缩过滤"
    assert _norm(None) == ""
    assert _norm(123) == ""


def test_instruction_stages_filters_meta_rows_and_dedupes():
    page = _page(37, "cleaning_instruction", [
        "批信息选项",      # 表单元信息
        "签名",            # 签批区
        "制备",
        "SP-1 树脂吸附",
        "sp1树脂吸附",     # 标点/大小写归一后重复
        "x",               # 过短噪声
        "浓缩、过滤",
    ])
    assert _instruction_stages(page) == ["制备", "sp1树脂吸附", "浓缩过滤"]


def test_instruction_stages_skips_non_dict_steps():
    page = {
        "page": 37,
        "steps": [None, "制备", 42, {"operation": "浓缩"}],
    }
    assert _instruction_stages(page) == ["浓缩"]


def test_record_evidence_concatenates_title_and_stage_names():
    page = _page(38, "cleaning_record", ["SP-1 树脂吸附"], title="清洗记录")
    assert _record_evidence([page]) == "清洗记录sp1树脂吸附"


def test_record_evidence_empty_pages_yield_empty_string():
    assert _record_evidence([_page(38, "cleaning_record", [], title="")]) == ""
    assert _record_evidence([{"page": 38, "steps": [None, "x"]}]) == ""


def test_gap_abstains_without_instruction_pages():
    records = [_page(38, "cleaning_record", ["制备"], title="清洗记录")]
    assert _check_cleaning_record_gap(records) == []


def test_gap_abstains_without_record_pages():
    instructions = [_page(37, "cleaning_instruction", ["制备", "浓缩"])]
    assert _check_cleaning_record_gap(instructions) == []


def test_gap_abstains_when_instruction_has_fewer_than_two_stages():
    instructions = [_page(37, "cleaning_instruction", ["制备"])]
    records = [_page(38, "cleaning_record", [], title="清洗记录")]
    assert _check_cleaning_record_gap(instructions + records) == []


def test_gap_abstains_when_record_has_no_evidence():
    instructions = [_page(37, "cleaning_instruction", ["制备", "浓缩"])]
    records = [_page(38, "cleaning_record", [], title="")]
    assert _check_cleaning_record_gap(instructions + records) == []


def test_gap_not_emitted_when_all_stages_are_recorded():
    instructions = [_page(37, "cleaning_instruction", ["制备", "SP-1 树脂吸附"])]
    # 记录页用不同标点/大小写写法，归一后仍算"已落实"
    records = [_page(38, "cleaning_record", ["sp1树脂吸附", " 制备 "], title="清洗记录")]
    assert _check_cleaning_record_gap(instructions + records) == []


def test_gap_emitted_for_missing_stage():
    instructions = [_page(37, "cleaning_instruction", ["制备", "SP-1 树脂吸附", "浓缩"])]
    records = [_page(38, "cleaning_record", ["制备", "sp1树脂吸附"], title="清洗记录")]

    findings = _check_cleaning_record_gap(instructions + records)

    assert len(findings) == 1
    f = findings[0]
    assert f["page"] == 37
    assert f["type"] == "cleaning_record_gap"
    assert f["severity"] == "warning"
    assert f["source"] == "rule"
    assert f["operator"] == ""
    assert "浓缩" in f["description"]
    assert f["ocr_text"] == "浓缩"


def test_gap_description_truncates_after_six_missing_stages():
    ops = [f"工序{i}" for i in range(1, 9)]
    instructions = [_page(37, "cleaning_instruction", ops)]
    records = [_page(38, "cleaning_record", [], title="清洗记录")]

    findings = _check_cleaning_record_gap(instructions + records)

    assert len(findings) == 1
    assert "…" in findings[0]["description"]
    # 截断只影响描述，ocr_text 保留完整缺失清单供追溯
    assert findings[0]["ocr_text"].count("工序") == 8


def test_each_instruction_page_is_judged_independently():
    pages = [
        _page(37, "cleaning_instruction", ["制备"]),           # 仅 1 条 ⇒ 弃权
        _page(39, "cleaning_instruction", ["制备", "浓缩"]),   # 缺「浓缩」⇒ 发射
        _page(40, "cleaning_record", ["制备"], title="清洗记录"),
    ]
    findings = _check_cleaning_record_gap(pages)
    assert [f["page"] for f in findings] == [39]


def test_pages_without_record_type_are_treated_as_production():
    """旧数据没有 record_type 字段 ⇒ 不得被当成清洗段。"""
    pages = [
        {"page": 37, "steps": [{"operation": "制备"}, {"operation": "浓缩"}]},
        {"page": 38, "steps": [], "page_info": {"title": "清洗记录"}},
    ]
    assert _check_cleaning_record_gap(pages) == []
