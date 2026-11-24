"""B12 P0–P2 回归台账 + 探针（无 LLM / 无 IO / <2s）。

两部分：
1. **台账一致性**（`tests/fixtures/b12_regression_cases.json`，55 条人工标注）：
   唯一键、expected 归类规则、B12 各项覆盖、6#1 例外可解释。
2. **行为探针**：用**合成的最小机器事实**（结构化字段 / raw_html / 页面 dict），
   描述一律取真实原文，逐条钉住「该抑制的抑制、该保留的保留」。

探针不是"跑一遍真实 51 页"——那由 `devlogs/_verify/e2e_real_docs.py` 负责。
这里只保证判据函数本身在正负对照下行为正确，从而让 e2e 的差异可归因。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from core.cross_page_analyzer import _normalize_pages
from core.finding_quality import split_manual_check
from core.rules.llm_finding_guard import review_llm_findings
from core.rules.llm_guard_checks import (
    check_batch_subbatch_claim,
    check_na_value_claim,
    check_trailing_blank_rows,
)
from core.rules.rule_doc import (
    _check_completeness,
    _check_measurement_column_consistency,
)
from core.rules.rule_spec import _judge_param
from core.rules.rule_time import _check_time_reversal_cross_page

LEDGER_PATH = Path(__file__).resolve().parents[1] / "fixtures" / "b12_regression_cases.json"
LEDGER = json.loads(LEDGER_PATH.read_text(encoding="utf-8"))
ITEMS = LEDGER["items"]
BY_UID = {e["uid"]: e for e in ITEMS}

ABSENT_FIX = {"B12-1", "B12-3", "B12-4", "B12-6", "B12-7"}
MANUAL_FIX = {"B12-2", "B12-5", "B12-8"}
B12_ITEMS = {f"B12-{i}" for i in range(1, 9)}


# ═══════════════════════════════════════════════════════════════════════
# 1. 台账一致性
# ═══════════════════════════════════════════════════════════════════════


def _expected_for(e: dict) -> str:
    if e["uid"] == "6#1":
        return "keep"
    if e["verdict"] == "tp":
        return "keep"
    if e["fix_item"] in ABSENT_FIX:
        return "absent_from_main"
    if e["fix_item"] in MANUAL_FIX:
        return "routed_to_manual"
    return "out_of_scope"


def test_ledger_has_55_unique_entries():
    assert LEDGER["counts"]["total"] == 55 == len(ITEMS)
    assert len({e["uid"] for e in ITEMS}) == 55
    assert len({e["fingerprint"] for e in ITEMS}) == 55


def test_ledger_expected_mapping_is_consistent():
    allowed = set(LEDGER["expected_vocab"])
    for e in ITEMS:
        assert e["expected"] in allowed, e
        assert e["expected"] == _expected_for(e), e
        assert e["why"], e


def test_ledger_covers_every_b12_item():
    covered = {e["fix_item"] for e in ITEMS}
    assert B12_ITEMS <= covered, f"缺项：{sorted(B12_ITEMS - covered)}"


def test_ledger_6_1_exception_is_documented():
    e = BY_UID["6#1"]
    assert e["verdict"] == "fp" and e["fix_item"] == "B12-3"
    assert e["expected"] == "keep"
    assert "复合断言" in e["why"]


def test_known_residuals_are_documented():
    """代码有意不达成的条目必须写明原因，不能被误读成回归。"""
    for uid in ("10#1", "5#2"):
        assert "known_residual" in BY_UID[uid], uid
        assert BY_UID[uid]["known_residual"].strip()


def test_ledger_probe_refs_exist():
    for e in ITEMS:
        for pid in e["probes"]:
            assert pid in PROBES, f"{e['uid']} 引用了不存在的探针 {pid}"


def test_every_probe_is_declared_with_meta():
    assert set(PROBES) == set(PROBE_META)


def test_each_b12_item_has_a_reverse_control():
    """每个 B12 项至少一条**反向控制**：证明修复没有把真缺陷一起洗掉。"""
    for item in sorted(B12_ITEMS):
        controls = [pid for pid, (it, rev) in PROBE_META.items()
                    if it == item and rev]
        assert controls, f"{item} 缺反向控制探针"


# ═══════════════════════════════════════════════════════════════════════
# 2. 探针（合成最小机器事实）
# ═══════════════════════════════════════════════════════════════════════


def _table(rows: list[list[str]]) -> str:
    body = "".join(
        "<tr>" + "".join(f"<td>{c}</td>" for c in row) + "</tr>" for row in rows
    )
    return f"<table>{body}</table>"


def _finding(desc: str, *, page: int = 1, source: str = "llm_page",
             type_: str = "completeness", severity: str = "warning") -> dict:
    return {"page": page, "type": type_, "source": source,
            "description": desc, "severity": severity}


def _run_guard(f: dict, raw: str, structured: dict | None = None):
    return review_llm_findings(
        [f], structured_by_page={f["page"]: structured or {}},
        raw_by_page={f["page"]: raw},
    )


# ── B12-1：表单未设该栏就不要求 ───────────────────────────────────────
MATERIAL = _table([["物料名称", "规格", "数量"], ["磷酸", "分析纯", "5"]])
FULL_FORM = _table([
    ["时间", "操作人", "复核人", "QA"],
    ["09:00", "王伟力", "吴伟胜", "赵阿巧"],
])


def probe_b12_1_material():
    """3#4 / 5#5 的真实形态：材料清单没有时间/签名列 ⇒ 四类结构性缺失都不报。"""
    pages = [{
        "page": 3, "raw_html": MATERIAL,
        "steps": [{"step_no": "1", "operation": "投料"},
                  {"step_no": "2", "operation": "投料", "start_time": "09:00"}],
    }]
    assert _check_completeness(pages) == []


def probe_b12_1_explicit_columns_keep():
    """反向控制：栏明确存在且空白 ⇒ 仍须报（门控不得吞掉真缺失）。"""
    pages = [{
        "page": 33, "raw_html": FULL_FORM,
        "steps": [{"step_no": "1", "operation": "放罐"},
                  {"step_no": "2", "operation": "放罐", "start_time": "09:00"}],
    }]
    got = _check_completeness(pages)
    assert got, "显式时间/人员栏存在时，空槽位必须仍被报出"
    assert any("执行时间" in f["description"] or "签名" in f["description"]
               for f in got), got


# ── B12-2：未识别到 ≠ 缺失（分流到核对集，不删除）───────────────────
def probe_b12_2_routing():
    main, manual = split_manual_check([
        {"page": 3, "type": "completeness", "evidence_strength": "unreadable"},
    ])
    assert manual and not main


def probe_b12_2_absent_kept():
    """反向控制：确认为 `absent`（有具名签署作证）的空白仍在主清单。"""
    main, manual = split_manual_check([
        {"page": 3, "type": "completeness", "evidence_strength": "absent"},
        {"page": 3, "type": "completeness"},
    ])
    assert len(main) == 2 and not manual


# ── B12-3：LLM 自我否证抑制 ────────────────────────────────────────────
FIVE_ONE = (
    "签名栏缺少日期。根据表格结构，'交料者'与'接料者'列未明确要求日期，但页面"
    "底部有'时间'字段，签名与时间关联性不明确，建议人工复核签名与时间的对应关系。"
)
SIX_ONE = (
    "步骤3中，签名栏‘吴伟胜’旁无日期，但表头仅为‘签名’，未要求日期，此条不视为缺失。"
    "步骤1、2、4、5签名栏均无日期，但表头仅为‘签名’，未要求日期，此条不视为缺失。"
    "步骤5中，签名栏‘王伟’旁出现数字‘1’，疑似粘连或误识，签名信息不完整。"
)
SIG_ONLY_HEADER = _table([["序号", "操作参数", "记录数据", "签名"],
                          ["1", "按 SOP", "09:00", "王伟力"]])
#: 真实 p5 放罐通知单的表头：交料者 / 接料者 + 独立「时间」栏，没有「签名」二字。
HANDOVER = _table([["批号", "11270111/250101-02"],
                   ["交料者", "杨文旋", "接料者", "丁伟力"],
                   ["时间", "09:50"]])
SIG_DATE_HEADER = _table([["步骤", "执行人签名和日期", "检查人签名和日期"],
                          ["1", "王伟力 2025.01.21", "吴伟胜 2025.01.21"]])


def probe_b12_3_5_1():
    kept, _down, suppressed = _run_guard(
        _finding(FIVE_ONE, page=5), HANDOVER)
    assert kept == [] and suppressed
    assert "表头只写" in suppressed[0]["reason"]


def probe_b12_3_sig_header_pure():
    """原判据（表头只写「签名」）仍生效：纯日期断言必须抑制。"""
    kept, _down, suppressed = _run_guard(
        _finding("签名栏缺少日期。", page=2), SIG_ONLY_HEADER)
    assert kept == [] and suppressed


def probe_b12_3_6_1_keep():
    """6#1 例外：同一段还断言「数字 1 粘连 / 签名信息不完整」⇒ 复合缺陷不得连坐。"""
    kept, down, suppressed = _run_guard(
        _finding(SIX_ONE, page=6), SIG_ONLY_HEADER)
    assert suppressed == []
    assert len(kept) + len(down) == 1


def probe_b12_3_header_date_keep():
    """反向控制：表头写明「签名和日期」⇒ 缺日期是真缺陷，必须保留。"""
    kept, _down, suppressed = _run_guard(
        _finding("签名栏缺少日期。", page=2), SIG_DATE_HEADER)
    assert len(kept) == 1 and not suppressed


# ── B12-4：N/A / 末尾空白行不是「缺失」──────────────────────────────
NA_DESC = "批信息选项中，'上批产品名称/批号：'字段内容为空。"
BLANK_DESC = "表格中存在多行空白数据行（从第8行开始），表明记录不完整或存在未使用的记录行。"


def _na_structured(value) -> dict:
    return {"page_info": {}, "steps": [{
        "step_no": "1",
        "parameters": [{"name": "上批产品名称/批号", "value": value}],
    }]}


def probe_b12_4_na():
    assert check_na_value_claim(
        _finding(NA_DESC, page=3), _na_structured("n/a")) is not None


def probe_b12_4_na_kept():
    """反向控制：真空白（不是 N/A）不得被归一洗掉。"""
    assert check_na_value_claim(
        _finding(NA_DESC, page=3), _na_structured("")) is None


_BLANK_ROWS = [["10:38", "35"]] * 3 + [["", ""]] * 3
_MID_BLANK_ROWS = [["10:38", "35"], ["", ""],
                   ["11:34", "36"], ["", ""], ["", ""]]


def probe_b12_4_blank_rows():
    raw = _table([["时间", "流量"], *_BLANK_ROWS])
    reason = check_trailing_blank_rows(_finding(BLANK_DESC, page=8), raw)
    assert reason and "印刷表单" in reason


def probe_b12_4_blank_rows_kept():
    """反向控制：中段夹空白行可能是真漏填 ⇒ 不抑制。"""
    raw = _table([["时间", "流量"], *_MID_BLANK_ROWS])
    assert check_trailing_blank_rows(_finding(BLANK_DESC, page=8), raw) is None


# ── B12-5：缺锚点 = 检查没做成 → 核对集；格式坏了仍留主清单 ──────────
def _pages(pairs) -> list[dict]:
    structures = []
    for item in pairs:
        pno, steps = item[0], item[1]
        info = item[2] if len(item) > 2 else {}
        structures.append({"page": pno,
                           "data": {"steps": steps, "findings": [],
                                    "page_info": info}})
    return _normalize_pages(structures)


def probe_b12_5_needs_anchor():
    """8#2 真实形态：时刻可读、但页上没有可定位日期的锚点。"""
    findings = _check_time_reversal_cross_page(
        _pages([(8, [{"step_no": "1", "operation": "丝裂霉素预处理岗位操作",
                      "start_time": "10:38", "end_time": "16:22"}])]))
    assert len(findings) == 1
    f = findings[0]
    assert "未找到可用于定位日期的生产日期" in f["description"]
    assert f["severity"] == "info"
    assert f["evidence_strength"] == "unreadable"
    main, manual = split_manual_check(findings)
    assert not main and len(manual) == 1


def probe_b12_5_format_kept():
    """反向控制：字面量确实坏了（不是缺锚点）⇒ 仍进主清单由人工核对。"""
    findings = _check_time_reversal_cross_page(
        _pages([(8, [{"step_no": "1", "operation": "放罐",
                      "start_time": "坏时间", "end_time": ""}])]))
    assert len(findings) == 1
    assert findings[0]["description"].startswith("第8页")
    assert "时间格式无法解析" in findings[0]["description"]
    assert findings[0].get("evidence_strength") is None
    main, manual = split_manual_check(findings)
    assert main and not manual


# ── B12-6：跨页矩阵按工序分组 + 续页跳过 ─────────────────────────────
def _matrix_page(pno: int, op: str, rows: list[dict], step_no="1") -> dict:
    return {"page": pno, "steps": [{
        "step_no": step_no, "operation": op, "measurements": rows,
    }]}


def _rows(*cols: str) -> list[dict]:
    return [{"values": {c: {"actual": "1"} for c in cols}} for _ in range(3)]


def probe_b12_6_continuation_skip():
    """8#3 / 9#2：续页只有 2 行数据（未重印表头）⇒ 不参与列集合比对。"""
    pages = [
        _matrix_page(8, "丝裂霉素预处理岗位操作",
                     [{"values": {"A": {"actual": "1"}}} for _ in range(2)]),
        _matrix_page(9, "丝裂霉素预处理岗位操作", _rows("A", "B")),
    ]
    assert _check_measurement_column_consistency(pages) == []


def probe_b12_6_same_op_missing_kept():
    """反向控制：同工序两页都有 3 行，且一页真缺整列 ⇒ 仍须报。"""
    pages = [
        _matrix_page(9, "吸附", _rows("A")),
        _matrix_page(10, "吸附", _rows("A", "B")),
    ]
    got = _check_measurement_column_consistency(pages)
    assert len(got) == 1 and got[0]["page"] == 9
    assert "缺列" in got[0]["description"]


def probe_b12_6_cross_op_kept():
    """反向控制（分组）：同号不同工序是两张表，不得互比。"""
    pages = [
        _matrix_page(8, "预处理岗位操作", _rows("A")),
        _matrix_page(9, "吸附", _rows("B")),
    ]
    assert _check_measurement_column_consistency(pages) == []


# ── B12-7：子批后缀 / 跨文书类型不是混批 ─────────────────────────────
NINE_FOUR = (
    "SP-1树脂吸附岗位批号 '1127011N250101-04' 是主批号的合理子批，但与预处理"
    "岗位子批 '-03' 序列衔接，需确认工序顺序和批号分配逻辑是否正确。"
)
ELEVEN_FIVE = (
    "第11页批号 '1127011N·250101-04' 与第9页 '1127011N250101-04' 实质相同但"
    "格式略有差异（多了一个点），可能为OCR或书写格式不一致，需确认是否为同一子批。"
)
FOURTEEN_FIVE = (
    "浓缩、过滤岗位批号 '1127011N250101 -05'（有空格）与检验报告单批号 "
    "'1127011/250101-05' 类似但格式不同，可能指向同一中间品，但记录不一致。"
)


def _batch_f(desc: str, page: int, source="llm_cross") -> dict:
    return _finding(desc, page=page, source=source, type_="batch_inconsistency")


def probe_b12_7_9_4():
    assert check_batch_subbatch_claim(_batch_f(NINE_FOUR, 9), {})


def probe_b12_7_14_5():
    pages = {14: {"record_type": "production",
                  "page_info": {"batch_no": "1127011N250101-05"}},
             20: {"record_type": "inspection",
                  "page_info": {"batch_no": "1127011/250101-05"}}}
    assert check_batch_subbatch_claim(_batch_f(FOURTEEN_FIVE, 14), pages)


def probe_b12_7_11_5_keep():
    """反向控制（11#5 tp）：只差一个 `·` 的书写格式仍应提示。"""
    pages = {9: {"record_type": "production",
                 "page_info": {"batch_no": "1127011N250101-04"}},
             11: {"record_type": "production",
                  "page_info": {"batch_no": "1127011N·250101-04"}}}
    assert check_batch_subbatch_claim(_batch_f(ELEVEN_FIVE, 11), pages) is None


def probe_b12_7_diff_main_keep():
    """反向控制：主批号本体不同 ⇒ 必须保留（真混批）。"""
    desc = "第9页批号 'B202201' 与第11页 'B202202' 不一致。"
    pages = {9: {"record_type": "production", "page_info": {"batch_no": "B202201"}},
             11: {"record_type": "production", "page_info": {"batch_no": "B202202"}}}
    assert check_batch_subbatch_claim(_batch_f(desc, 9), pages) is None


def probe_b12_7_denial_keep():
    """反向控制：文案自己否证「同一主批号」⇒ 不得按自我承认的子批豁免。"""
    desc = ("第9页批号 '1127011N250101-04' 与预处理岗位批号不同；"
            "并非同一主批号，确实是两个批号。")
    assert check_batch_subbatch_claim(_batch_f(desc, 9), {}) is None


# ── B12-8：规格符号约定存疑 → info + 核对集；真超差仍 warning ────────
def probe_b12_8_sign():
    findings, queue = [], []
    p = {"name": "浓缩结束真空度", "spec_range": "≤0.08MPa",
         "value": "-0.090 MPa", "unit": "MPa"}
    _judge_param(p, 14, "1", "浓缩结束真空度", findings, queue)
    assert len(findings) == 1 and queue == []
    f = findings[0]
    assert f["type"] == "spec_unverifiable"
    assert f["severity"] == "info"
    assert f["evidence_strength"] == "unreadable"
    assert "in_spec" not in p
    main, manual = split_manual_check(findings)
    assert not main and len(manual) == 1


def probe_b12_8_true_overspec_keep():
    """反向控制：符号无歧义的真超差仍是 warning、留在主清单。"""
    findings, queue = [], []
    p = {"name": "浓缩结束真空度", "spec_range": "≥0.08MPa",
         "value": "0.05 MPa", "unit": "MPa"}
    _judge_param(p, 14, "1", "浓缩结束真空度", findings, queue)
    assert len(findings) == 1
    assert findings[0]["type"] == "param_out_of_spec"
    assert findings[0]["severity"] == "warning"
    assert findings[0].get("evidence_strength") is None


# ── 注册表 ─────────────────────────────────────────────────────────────
PROBES = {
    "p_b12_1_material": probe_b12_1_material,
    "p_b12_1_explicit_columns_keep": probe_b12_1_explicit_columns_keep,
    "p_b12_2_routing": probe_b12_2_routing,
    "p_b12_2_absent_kept": probe_b12_2_absent_kept,
    "p_b12_3_5_1": probe_b12_3_5_1,
    "p_b12_3_sig_header_pure": probe_b12_3_sig_header_pure,
    "p_b12_3_6_1_keep": probe_b12_3_6_1_keep,
    "p_b12_3_header_date_keep": probe_b12_3_header_date_keep,
    "p_b12_4_na": probe_b12_4_na,
    "p_b12_4_na_kept": probe_b12_4_na_kept,
    "p_b12_4_blank_rows": probe_b12_4_blank_rows,
    "p_b12_4_blank_rows_kept": probe_b12_4_blank_rows_kept,
    "p_b12_5_needs_anchor": probe_b12_5_needs_anchor,
    "p_b12_5_format_kept": probe_b12_5_format_kept,
    "p_b12_6_continuation_skip": probe_b12_6_continuation_skip,
    "p_b12_6_same_op_missing_kept": probe_b12_6_same_op_missing_kept,
    "p_b12_6_cross_op_kept": probe_b12_6_cross_op_kept,
    "p_b12_7_9_4": probe_b12_7_9_4,
    "p_b12_7_14_5": probe_b12_7_14_5,
    "p_b12_7_11_5_keep": probe_b12_7_11_5_keep,
    "p_b12_7_diff_main_keep": probe_b12_7_diff_main_keep,
    "p_b12_7_denial_keep": probe_b12_7_denial_keep,
    "p_b12_8_sign": probe_b12_8_sign,
    "p_b12_8_true_overspec_keep": probe_b12_8_true_overspec_keep,
}

#: (B12 项, 是否反向控制)
PROBE_META = {
    "p_b12_1_material": ("B12-1", False),
    "p_b12_1_explicit_columns_keep": ("B12-1", True),
    "p_b12_2_routing": ("B12-2", False),
    "p_b12_2_absent_kept": ("B12-2", True),
    "p_b12_3_5_1": ("B12-3", False),
    "p_b12_3_sig_header_pure": ("B12-3", False),
    "p_b12_3_6_1_keep": ("B12-3", True),
    "p_b12_3_header_date_keep": ("B12-3", True),
    "p_b12_4_na": ("B12-4", False),
    "p_b12_4_na_kept": ("B12-4", True),
    "p_b12_4_blank_rows": ("B12-4", False),
    "p_b12_4_blank_rows_kept": ("B12-4", True),
    "p_b12_5_needs_anchor": ("B12-5", False),
    "p_b12_5_format_kept": ("B12-5", True),
    "p_b12_6_continuation_skip": ("B12-6", False),
    "p_b12_6_same_op_missing_kept": ("B12-6", True),
    "p_b12_6_cross_op_kept": ("B12-6", True),
    "p_b12_7_9_4": ("B12-7", False),
    "p_b12_7_14_5": ("B12-7", False),
    "p_b12_7_11_5_keep": ("B12-7", True),
    "p_b12_7_diff_main_keep": ("B12-7", True),
    "p_b12_7_denial_keep": ("B12-7", True),
    "p_b12_8_sign": ("B12-8", False),
    "p_b12_8_true_overspec_keep": ("B12-8", True),
}


@pytest.mark.parametrize("pid", sorted(PROBES))
def test_probe(pid):
    PROBES[pid]()
