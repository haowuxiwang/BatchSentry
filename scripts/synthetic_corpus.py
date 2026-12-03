"""合成批记录语料生成器（M2/T2.2 + P1a 机器标注扩量）—— 缺陷"答案键"的输入侧。

为什么需要它
------------
真实批记录极少且无法足量人工标注。本模块用**确定性构造**（label-by-construction）
的合成页结构化数据充当评测输入：每个 case 精确知道埋了哪些缺陷，标签由构造
本身保证（零人工标注），配合 `docs/FINDING_GROUND_TRUTH.json` 即可算出可复现的
precision / recall / F1。

两层语料
--------
- `build_cases()`：11 个 legacy 手工 case（M2/M4 基线，行为保持不变）。
- `build_generated_cases(seed)`：24 规则 × (30 正例 + 30 负例) = 1440 case。
  正例精确隔离单一规则的触发（expect 三元组 page/type/rule_id）；
  负例目标 = 全页 0 finding（精度护栏）。变体只沿安全维度（小时/人名/数值/
  批号字母/版本号）用固定种子的 `random.Random` 消费，逐位可复现。

输入形态与 `core.rules._normalize_pages` 期望一致（`page_cache.structured_json`
的解析结果），且**不依赖 OCR/LLM** —— 规则层是纯函数，故评测零成本、可离线。

设计约定
--------
- 每个 case 的 `case_id` 必须与金标文件中的键一致（由 `scripts/eval_findings.py`
  交叉校验，缺一即报错）。
- 页面只含规则层关心的字段；不写真实企业名/批号（合成值）。
- `--write-gt`：把 legacy_labels() + generated_labels() 写入金标 v2，
  real_baselines / real_samples 块从旧文件**原样拷贝**（它们不是判据）。
"""
from __future__ import annotations

import random


def _page(n: int, steps: list[dict] | None = None,
          page_info: dict | None = None,
          extra: dict | None = None) -> dict:
    """构造一页结构化数据（结构与 page_cache.structured_json 一致）。"""
    data: dict = {
        "page_info": {"page_number": n, **(page_info or {})},
        "steps": steps or [],
        "findings": [],
    }
    if extra:
        data.update(extra)
    return {"page": n, "data": data}


def _step(no: int, op: str, operator: str = "操作员甲", reviewer: str = "复核员乙",
          start: str = "", end: str = "", **extra) -> dict:
    # ⚠️ 键必须是 step_no：全部规则读 step_no（R10/R1b/R-M1 的分组/排序键）。
    s = {"step_no": no, "operation": op, "operator": operator, "reviewer": reviewer}
    if start:
        s["start_time"] = start
    if end:
        s["end_time"] = end
    s.update(extra)
    return s


# 一个"干净"工序：编号连续、时间有序、操作/复核齐全、无越界参数。
_CLEAN_STEP = _step(1, "物料称量", start="2025-01-20 08:00", end="2025-01-20 08:30")


def build_cases() -> dict[str, list[dict]]:
    """返回 {case_id: page_structures}（每页结构与 page_cache 解析结果一致）。"""
    cases: dict[str, list[dict]] = {}

    # 1) 干净页 —— 精度护栏：不得报出任何高价值缺陷（types 见金标 forbid）。
    cases["clean_page"] = [_page(1, [
        _step(1, "物料称量", start="2025-01-20 08:00", end="2025-01-20 08:30"),
        _step(2, "溶解配制", start="2025-01-20 08:30", end="2025-01-20 09:10"),
    ])]

    # 2) 参数越界 —— pH 3.0 不在 6.0-8.0。
    cases["param_out_of_spec"] = [_page(1, [
        _step(1, "溶解配制", start="2025-01-20 08:30", end="2025-01-20 09:10",
              parameters=[{"name": "pH", "value": "3.0",
                           "spec_range": "6.0-8.0", "value_source": "handwritten"}]),
    ])]

    # 3) 页内时间倒序 —— 开始晚于结束。
    cases["time_reversal_in_page"] = [_page(1, [
        _step(1, "溶解配制", start="2025-01-20 19:09", end="2025-01-20 10:15"),
    ])]

    # 4) 跨页批号不一致 —— 两页主批号不同。
    #    注意：批号 **不能** 只差 "-后缀"（如 SYN-B001/SYN-B002）—— R7 会把
    #    "-" 后的工序页号视作同一批号核心（SYN）而正确归并。此处必须让核心不同，
    #    才是真正的"跨页批号不一致"。
    cases["batch_inconsistency"] = [
        _page(1, [_step(1, "物料称量", start="2025-01-20 08:00", end="2025-01-20 08:30")],
              page_info={"batch_no": "SYNQ001"}),
        _page(2, [_step(2, "溶解配制", start="2025-01-20 08:30", end="2025-01-20 09:10")],
              page_info={"batch_no": "SYNW002"}),
    ]

    # 5) 可疑未来日期 —— 2099 年。
    cases["suspicious_future_date"] = [_page(1, [
        _step(1, "物料称量", start="2099-01-01 08:00", end="2099-01-01 09:00"),
    ])]

    # 6) 内容不完整 —— 有操作描述但缺执行时间（completeness/warning）。
    cases["missing_exec_time"] = [_page(1, [
        _step(1, "物料称量"),  # 无 start/end
    ])]

    # 7) 自检自核（操作人 == 复核人）—— R12（M4）落地后由 known_gap 转为验收。
    cases["self_review_operator_eq_reviewer"] = [_page(1, [
        _step(1, "溶解配制", operator="操作员甲", reviewer="操作员甲",
              start="2025-01-20 08:30", end="2025-01-20 09:10"),
    ])]

    # ── M4（R11–R17）验收用例 ────────────────────────────────────────────
    # 8) 收率/物料平衡无法核定 —— 已声明合格范围但未记录实测值（R11）。
    cases["mass_balance_unverifiable"] = [_page(1, [
        _step(1, "浓缩", start="2025-01-20 08:00", end="2025-01-20 09:00",
              parameters=[{"name": "浓缩滤液收率", "spec_range": "≥50%",
                           "value": "", "value_source": "handwritten"}]),
    ])]

    # 9) 文件版本冲突 —— 同一 file_code 出现两个版本（R15）。
    #    用同编号不同版本构造"旧版/作废版在用"；不同表单编号（R20/R22…）
    #    是合法的，绝不能作为缺陷（见 R15 反例单测）。
    cases["doc_version_conflict"] = [
        _page(1, [_step(1, "物料称量", start="2025-01-20 08:00", end="2025-01-20 08:30")],
              page_info={"file_code": "SYN-MPD-80266-R23", "version": "R23"}),
        _page(2, [_step(2, "溶解配制", start="2025-01-20 08:30", end="2025-01-20 09:10")],
              page_info={"file_code": "SYN-MPD-80266-R23", "version": "09"}),
    ]

    # 10) 设备/清洁确认项已声明（是/否）但未填写（R13）。
    cases["equipment_check_unfilled"] = [_page(1, [
        _step(1, "设备清洗", start="2025-01-20 08:00", end="2025-01-20 08:30",
              parameters=[{"name": "状态标志使用是否正确", "spec_range": "是/否",
                           "value": ""}]),
    ])]

    # 11) 有异常但未记录偏差编号（R16）。
    cases["deviation_missing_link"] = [_page(1, [
        _step(1, "异常处置", start="2025-01-20 08:00", end="2025-01-20 09:00",
              parameters=[{"name": "生产有无异常", "spec_range": "有/无",
                           "value": "有"}]),
    ])]

    return cases


# ── P1a 机器标注扩量：24 规则 × 60 case ─────────────────────────────────────

# 与 core/rules/engine.py 注册序一致的固定序（rng 按此序消费 ⇒ 种子可复现）。
RULE_ORDER = [
    "R1a", "R1b", "R2", "R4", "R5", "R9a", "R9b", "R10", "R6", "R7",
    "R8", "R9", "R8b", "R-M1", "R-M2", "R3", "R11", "R12", "R13", "R14",
    "R15", "R16", "R17", "R18",
]

_DATE = "2025-01-20"


def _t(h: int, m: int = 0) -> str:
    return f"{_DATE} {h:02d}:{m:02d}"


def _clean_step(no: int, op: str = "物料称量",
                start: str = "2025-01-20 08:00", end: str = "2025-01-20 08:30",
                **extra) -> dict:
    """干净基步：operator/reviewer 顶层非空 + qa 签名（无 sign_time）⇒ R6/R5/R12 静默。"""
    s = _step(no, op, start=start, end=end,
              signatures=[{"role": "qa", "name": "质保丙"}])
    s.update(extra)
    return s


def _gpage(n: int, steps: list[dict], page_info: dict | None = None,
           extra: dict | None = None) -> dict:
    """干净页：production_date 固化 R4 基准年；无 title/batch_no；findings=[]。"""
    pi = {"production_date": _DATE}
    pi.update(page_info or {})
    return _page(n, steps, page_info=pi, extra=extra)


# 每个 builder：pos(rng, i) -> (pages, expect)；neg(rng, i) -> pages。
# expect 项：(page, type) 自动附本规则 rule_id；(page, type, rule_id) 显式指定
# （仅 R16 正例②需要 R3+R16 双条）。


def _r1a_pos(rng, i):
    h = rng.randint(8, 17)
    step = _clean_step(1, start=_t(h + 2), end=_t(h))
    return [_gpage(1, [step])], [(1, "time_reversal")]


def _r1a_neg(rng, i):
    h = rng.randint(8, 17)
    v = i % 3
    if v == 0:
        step = _clean_step(1, start=_t(h), end=_t(h + 1))
    elif v == 1:
        # 纯时刻跨零点（<=20h）豁免；production_date 提供解析锚点
        step = _clean_step(1, start="23:30", end="01:00")
    else:
        step = _clean_step(1, start=_t(h), end=_t(h))
    return [_gpage(1, [step])]


def _r1b_pos(rng, i):
    h = rng.randint(9, 14)
    p1 = _gpage(1, [_clean_step(1, "混合", start=_t(h), end=_t(h + 2))])
    if i % 2 == 0:
        # 仅重叠（warning）
        p2 = _gpage(2, [_clean_step(2, "灌装", start=_t(h + 1), end=_t(h + 3))])
    else:
        # 真倒序（critical）
        p2 = _gpage(2, [_clean_step(2, "灌装", start=_t(h - 1), end=_t(h))])
    return [p1, p2], [(2, "time_reversal")]


def _r1b_neg(rng, i):
    h = rng.randint(8, 14)
    p1 = _gpage(1, [_clean_step(1, "混合", start=_t(h), end=_t(h + 1))])
    p2 = _gpage(2, [_clean_step(2, "灌装", start=_t(h + 2), end=_t(h + 3))])
    return [p1, p2]


_R2_CLASSES = ["draft", "production", "review", "approval", "issue", "other"]


def _r2_pos(rng, i):
    cls = _R2_CLASSES[i % 6]
    y1 = rng.randint(2020, 2023)
    eyg = {cls: [y1, 2025]}
    return [_gpage(1, [_clean_step(1)], extra={"event_year_groups": eyg})], \
        [(1, "year_contradiction")]


def _r2_neg(rng, i):
    cls = _R2_CLASSES[i % 6]
    return [_gpage(1, [_clean_step(1)],
                   extra={"event_year_groups": {cls: [2025]}})]


def _r4_pos(rng, i):
    y = 2099 if i % 2 == 0 else 1999
    h = rng.randint(8, 17)
    step = _clean_step(1, start=f"{y}-01-20 {h:02d}:00",
                       end=f"{y}-01-20 {h + 1:02d}:00")
    # R4 按完整日期时间字符串去重：start/end 串不同 ⇒ 同页 2 条
    return [_gpage(1, [step])], [(1, "suspicious_date"), (1, "suspicious_date")]


def _r4_neg(rng, i):
    h = rng.randint(8, 17)
    return [_gpage(1, [_clean_step(1, start=_t(h), end=_t(h + 1))])]


def _r5_pos(rng, i):
    h = rng.randint(9, 17)
    st = _t(h - 1) if i % 2 == 0 else "2025-01-19 16:00"
    step = _clean_step(1, start=_t(h), end=_t(h + 1),
                       signatures=[{"role": "qa", "name": "质保丙", "sign_time": st}])
    return [_gpage(1, [step])], [(1, "signature_time_anomaly")]


def _r5_neg(rng, i):
    h = rng.randint(8, 16)
    step = _clean_step(1, start=_t(h), end=_t(h + 1),
                       signatures=[{"role": "qa", "name": "质保丙",
                                    "sign_time": _t(h + 2)}])
    return [_gpage(1, [step])]


def _r9a_pos(rng, i):
    h = rng.randint(6, 14)
    step = _clean_step(1, start=_t(h), end=_t(h, 30),
                       signatures=[
                           {"role": "operator", "name": "张三", "sign_time": _t(h + 2)},
                           {"role": "reviewer", "name": "李四", "sign_time": _t(h + 1)},
                           {"role": "qa", "name": "质保丙", "sign_time": _t(h + 3)},
                       ])
    return [_gpage(1, [step])], [(1, "signature_time_anomaly")]


def _r9a_neg(rng, i):
    h = rng.randint(6, 14)
    step = _clean_step(1, start=_t(h), end=_t(h, 30),
                       signatures=[
                           {"role": "operator", "name": "张三", "sign_time": _t(h + 1)},
                           {"role": "reviewer", "name": "李四", "sign_time": _t(h + 2)},
                           {"role": "qa", "name": "质保丙", "sign_time": _t(h + 3)},
                       ])
    return [_gpage(1, [step])]


def _r9b_pos(rng, i):
    h = rng.randint(8, 14)
    step = _clean_step(1, start=_t(h), end=_t(h + 1),
                       signatures=[
                           {"role": "checker", "name": "检查员丁", "sign_time": _t(h + 2)},
                           {"role": "reviewer", "name": "李四",
                            "sign_time": f"2025-01-21 {h + 2:02d}:00"},
                           {"role": "qa", "name": "质保丙",
                            "sign_time": f"2025-01-21 {h + 3:02d}:00"},
                       ])
    return [_gpage(1, [step])], [(1, "signature_time_anomaly")]


def _r9b_neg(rng, i):
    h = rng.randint(8, 14)
    step = _clean_step(1, start=_t(h), end=_t(h + 1),
                       signatures=[
                           {"role": "checker", "name": "检查员丁", "sign_time": _t(h + 2)},
                           {"role": "reviewer", "name": "李四", "sign_time": _t(h + 3)},
                           {"role": "qa", "name": "质保丙", "sign_time": _t(h + 4)},
                       ])
    return [_gpage(1, [step])]


def _r10_pos(rng, i):
    nos = [[1, 2, 4], [1, 3, 4], [1, 2, 5]][i % 3]
    steps = [_clean_step(no, start=_t(8 + k), end=_t(8 + k, 30))
             for k, no in enumerate(nos)]
    return [_gpage(1, steps)], [(1, "step_gap")]


def _r10_neg(rng, i):
    n = 3 + i % 3
    steps = [_clean_step(k, start=_t(7 + k), end=_t(7 + k, 30))
             for k in range(1, n + 1)]
    return [_gpage(1, steps)]


def _r6_pos(rng, i):
    v = i % 4
    if v == 0:
        step = _clean_step(1, operator="")
    elif v == 1:
        step = _clean_step(1, reviewer="")
    elif v == 2:
        step = _clean_step(1, signatures=[])
    else:
        step = _step(1, "物料称量")  # 无时间、无签名 ⇒ 分支A warning
    return [_gpage(1, [step])], [(1, "completeness")]


def _r6_neg(rng, i):
    if i % 2 == 0:
        return [_gpage(1, [_clean_step(1)])]
    # operation 与 signatures 全空且无时间 ⇒ 整步跳过
    step = {"step_no": 1, "operation": "", "operator": "", "reviewer": ""}
    return [_gpage(1, [step])]


def _r7_pos(rng, i):
    a, b = rng.sample("ABCDEFGH", 2)
    pages = [
        _gpage(1, [_clean_step(1, start=_t(8), end=_t(8, 30))],
               page_info={"batch_no": f"SYN{a}001"}),
        _gpage(2, [_clean_step(2, start=_t(9), end=_t(9, 30))],
               page_info={"batch_no": f"SYN{a}001"}),
        _gpage(3, [_clean_step(3, start=_t(10), end=_t(10, 30))],
               page_info={"batch_no": f"SYN{b}002"}),
    ]
    return pages, [(1, "batch_inconsistency")]


def _r7_neg(rng, i):
    a = rng.choice("ABCDEFGH")
    base = f"SYN{a}001"
    v = i % 3
    if v == 0:
        nos = [base, base, base]
    elif v == 1:
        nos = [base, base + "-02", base + "-03"]
    else:
        nos = [base, base.lower(), base.replace("001", "00l")]
    return [_gpage(k, [_clean_step(k, start=_t(7 + k), end=_t(7 + k, 30))],
                   page_info={"batch_no": nos[k - 1]}) for k in (1, 2, 3)]


def _r8_pos(rng, i):
    return [_gpage(1, [_clean_step(1)], extra={"overall_confidence": "low"})], \
        [(1, "completeness")]


def _r8_neg(rng, i):
    v = i % 3
    extra = ({"overall_confidence": "high"} if v == 0
             else {"overall_confidence": "medium"} if v == 1 else None)
    return [_gpage(1, [_clean_step(1)], extra=extra)]


_R9_NOTES = ["备注：现场调整", "手写补充：物料外观正常", "现场说明：搅拌速度微调"]


def _r9_pos(rng, i):
    note = _R9_NOTES[i % 3]
    return [_gpage(1, [_clean_step(1, handwritten=[note])])], [(1, "handwritten")]


def _r9_neg(rng, i):
    hw = [] if i % 2 == 0 else ["   "]
    return [_gpage(1, [_clean_step(1, handwritten=hw)])]


def _r8b_pos(rng, i):
    v = i % 3
    if v == 0:
        check = {"item": "设备清洁", "selected": "否", "marker": "☑"}
    elif v == 1:
        check = {"item": "设备清洁", "selected": "否", "marker": "□"}
    else:
        check = {"item": "设备清洁", "selected": "无法识别", "marker": "☑"}
    return [_gpage(1, [_clean_step(1, checks=[check])])], [(1, "completeness")]


def _r8b_neg(rng, i):
    check = {"item": "设备清洁", "selected": "是", "marker": "☑"}
    return [_gpage(1, [_clean_step(1, checks=[check])])]


def _rm1_pos(rng, i):
    h = rng.randint(9, 15)
    p1 = _gpage(1, [_clean_step(1, "过程检测", start=_t(h - 1), end=_t(h - 1, 30),
                                measurements=[{"time": _t(h)}])])
    p2 = _gpage(2, [_clean_step(1, "过程检测", start=_t(h - 1, 30), end=_t(h),
                                measurements=[{"time": _t(h - 1, 45)}])])
    return [p1, p2], [(2, "time_reversal")]


def _rm1_neg(rng, i):
    h = rng.randint(9, 15)
    p1 = _gpage(1, [_clean_step(1, "过程检测", start=_t(h - 1), end=_t(h - 1, 30),
                                measurements=[{"time": _t(h - 1, 45)}])])
    p2 = _gpage(2, [_clean_step(1, "过程检测", start=_t(h - 1, 30), end=_t(h),
                                measurements=[{"time": _t(h)}])])
    return [p1, p2]


def _rm2_rows(times: list[str], with_temp: bool) -> list[dict]:
    out = []
    for t in times:
        values = {"pH": {"actual": "7.0", "spec": "6.8~7.0",
                         "value_source": "printed"}}
        if with_temp:
            values["温度"] = {"actual": "22", "spec": "18~26",
                              "value_source": "printed"}
        out.append({"time": t, "values": values})
    return out


def _rm2_pos(rng, i):
    p1 = _gpage(1, [_clean_step(1, "过程检测", start=_t(8), end=_t(8, 35),
                                measurements=_rm2_rows(
                                    [_t(8, 10), _t(8, 20), _t(8, 30)], True))])
    p2 = _gpage(2, [_clean_step(1, "过程检测", start=_t(8, 35), end=_t(9, 5),
                                measurements=_rm2_rows(
                                    [_t(8, 40), _t(8, 50), _t(9)], False))])
    return [p1, p2], [(2, "completeness")]


def _rm2_neg(rng, i):
    p1 = _gpage(1, [_clean_step(1, "过程检测", start=_t(8), end=_t(8, 35),
                                measurements=_rm2_rows(
                                    [_t(8, 10), _t(8, 20), _t(8, 30)], True))])
    p2 = _gpage(2, [_clean_step(1, "过程检测", start=_t(8, 35), end=_t(9, 5),
                                measurements=_rm2_rows(
                                    [_t(8, 40), _t(8, 50), _t(9)], True))])
    return [p1, p2]


def _r3_pos(rng, i):
    if i % 2 == 0:
        param = {"name": "pH", "value": f"9.{rng.randint(2, 9)}",
                 "spec_range": "6.8~7.0", "value_source": "printed"}
    else:
        param = {"name": "温度", "value": str(rng.randint(28, 33)),
                 "spec_range": "18~26", "value_source": "printed"}
    return [_gpage(1, [_clean_step(1, parameters=[param])])], \
        [(1, "param_out_of_spec")]


def _r3_neg(rng, i):
    value = ["7.0", "6.8", "6.9"][i % 3]
    param = {"name": "pH", "value": value,
             "spec_range": "6.8~7.0", "value_source": "printed"}
    return [_gpage(1, [_clean_step(1, parameters=[param])])]


def _r11_pos(rng, i):
    if i % 2 == 0:
        params = [{"name": "浓缩滤液收率", "spec_range": "≥50%",
                   "value": "", "value_source": "handwritten"}]
    else:
        item = rng.choice(["物料A", "物料B", "物料C"])
        used = 110 + rng.randint(0, 20)
        params = [
            {"name": f"{item}领用数", "value": "100", "value_source": "printed"},
            {"name": f"{item}使用数", "value": str(used), "value_source": "printed"},
            {"name": f"{item}损耗数", "value": "5", "value_source": "printed"},
        ]
    return [_gpage(1, [_clean_step(1, parameters=params)])], [(1, "mass_balance")]


def _r11_neg(rng, i):
    if i % 2 == 0:
        params = [{"name": "浓缩滤液收率", "spec_range": "≥50%",
                   "value": "60%", "value_source": "printed"}]
    else:
        item = rng.choice(["物料A", "物料B", "物料C"])
        params = [
            {"name": f"{item}领用数", "value": "100", "value_source": "printed"},
            {"name": f"{item}使用数", "value": "90", "value_source": "printed"},
            {"name": f"{item}损耗数", "value": "5", "value_source": "printed"},
        ]
    return [_gpage(1, [_clean_step(1, parameters=params)])]


_R12_NAMES = ["张三", "李四", "王五", "赵六"]


def _r12_pos(rng, i):
    name = _R12_NAMES[i % 4]
    return [_gpage(1, [_clean_step(1, operator=name, reviewer=name)])], \
        [(1, "self_review")]


def _r12_neg(rng, i):
    a, b = rng.sample(_R12_NAMES, 2)
    return [_gpage(1, [_clean_step(1, operator=a, reviewer=b)])]


_R13_NAMES = ["设备清洁状态", "状态标志使用是否正确", "管路清洗确认"]


def _r13_pos(rng, i):
    name = _R13_NAMES[i % 3]
    value = rng.choice(["否", "不合格", "未完成"])
    param = {"name": name, "value": value,
             "spec_range": "是/否", "value_source": "printed"}
    return [_gpage(1, [_clean_step(1, parameters=[param])])], [(1, "equipment_state")]


def _r13_neg(rng, i):
    name = _R13_NAMES[i % 3]
    value = ["是", "符合", "正常"][i % 3]
    param = {"name": name, "value": value,
             "spec_range": "是/否", "value_source": "printed"}
    return [_gpage(1, [_clean_step(1, parameters=[param])])]


def _r14_pos(rng, i):
    if i % 2 == 0:
        name = rng.choice(["压差", "温湿度", "洁净度"])
        param = {"name": name, "value": "否",
                 "spec_range": "是/否", "value_source": "printed"}
        return [_gpage(1, [_clean_step(1, parameters=[param])])], [(1, "env_monitor")]
    return [_gpage(1, [_clean_step(1, "洁净区环境监测")])], [(1, "env_monitor")]


def _r14_neg(rng, i):
    name = rng.choice(["压差", "温湿度", "洁净度"])
    param = {"name": name, "value": "是",
             "spec_range": "是/否", "value_source": "printed"}
    return [_gpage(1, [_clean_step(1, parameters=[param])])]


_R15_PAIRS = [("R23", "09"), ("R10", "R9"), ("02", "R3")]


def _r15_pos(rng, i):
    v1, v2 = _R15_PAIRS[i % 3]
    fc = "SYN-SOP-101"
    p1 = _gpage(1, [_clean_step(1, start=_t(8), end=_t(8, 30))],
                page_info={"file_code": fc, "version": v1})
    p2 = _gpage(2, [_clean_step(2, start=_t(9), end=_t(9, 30))],
                page_info={"file_code": fc, "version": v2})
    return [p1, p2], [(1, "doc_version")]


def _r15_neg(rng, i):
    fc = "SYN-SOP-101"
    v = i % 3
    if v == 0:
        v1, v2, fc2 = "R23", "R23", fc
    elif v == 1:
        v1, v2, fc2 = "R23", "23", fc  # 归一后等价
    else:
        v1, v2, fc2 = "R23", "09", "SYN-SOP-202"  # 不同文件编号合法
    p1 = _gpage(1, [_clean_step(1, start=_t(8), end=_t(8, 30))],
                page_info={"file_code": fc, "version": v1})
    p2 = _gpage(2, [_clean_step(2, start=_t(9), end=_t(9, 30))],
                page_info={"file_code": fc2, "version": v2})
    return [p1, p2]


def _r16_pos(rng, i):
    if i % 2 == 0:
        params = [{"name": "生产有无异常", "spec_range": "有/无",
                   "value": "有", "value_source": "printed"}]
        expect = [(1, "deviation_link")]
    else:
        params = [
            {"name": "pH", "value": "9.5", "spec_range": "6.8~7.0",
             "value_source": "printed"},
            {"name": "偏差号", "value": "", "value_source": "printed"},
        ]
        expect = [(1, "param_out_of_spec", "R3"), (1, "deviation_link")]
    return [_gpage(1, [_clean_step(1, parameters=params)])], expect


def _r16_neg(rng, i):
    if i % 2 == 0:
        params = [{"name": "生产有无异常", "spec_range": "有/无",
                   "value": "无", "value_source": "printed"}]
    else:
        params = [
            {"name": "生产有无异常", "spec_range": "有/无",
             "value": "有", "value_source": "printed"},
            {"name": "偏差号", "value": "DEV-2025-001", "value_source": "printed"},
        ]
    return [_gpage(1, [_clean_step(1, parameters=params)])]


_R17_MARKS = ["（误）", "(改)", "（错）", "××"]


def _r17_pos(rng, i):
    mark = _R17_MARKS[i % 4]
    # 无 operation/无时间/无 signatures/无 operator ⇒ R6 分支A整步跳过，仅 R17
    step = {"step_no": 1, "operation": "", "operator": "", "reviewer": "",
            "parameters": [{"name": "备注", "value": mark}]}
    return [_gpage(1, [step])], [(1, "alteration")]


def _r17_neg(rng, i):
    mark = _R17_MARKS[i % 4]
    step = _clean_step(1, parameters=[{"name": "备注", "value": mark}])
    return [_gpage(1, [step])]


_R18_OPS = ["拆卸管路", "纯化水冲洗", "消毒剂浸泡"]


def _r18_pos(rng, i):
    missing = i % 3
    inst_steps = [_clean_step(k + 1, op, start=_t(8 + k), end=_t(8 + k, 20))
                  for k, op in enumerate(_R18_OPS)]
    rec_ops = [op for k, op in enumerate(_R18_OPS) if k != missing]
    rec_steps = [_clean_step(k + 1, op, start=_t(11 + k), end=_t(11 + k, 20))
                 for k, op in enumerate(rec_ops)]
    p1 = _gpage(1, inst_steps, page_info={"title": "清洗指令"})
    p2 = _gpage(2, rec_steps, page_info={"title": "清洗记录"})
    return [p1, p2], [(1, "cleaning_record_gap")]


def _r18_neg(rng, i):
    inst_steps = [_clean_step(k + 1, op, start=_t(8 + k), end=_t(8 + k, 20))
                  for k, op in enumerate(_R18_OPS)]
    rec_steps = [_clean_step(k + 1, op, start=_t(11 + k), end=_t(11 + k, 20))
                 for k, op in enumerate(_R18_OPS)]
    p1 = _gpage(1, inst_steps, page_info={"title": "清洗指令"})
    p2 = _gpage(2, rec_steps, page_info={"title": "清洗记录"})
    return [p1, p2]


_BUILDERS = {
    "R1a": (_r1a_pos, _r1a_neg),
    "R1b": (_r1b_pos, _r1b_neg),
    "R2": (_r2_pos, _r2_neg),
    "R4": (_r4_pos, _r4_neg),
    "R5": (_r5_pos, _r5_neg),
    "R9a": (_r9a_pos, _r9a_neg),
    "R9b": (_r9b_pos, _r9b_neg),
    "R10": (_r10_pos, _r10_neg),
    "R6": (_r6_pos, _r6_neg),
    "R7": (_r7_pos, _r7_neg),
    "R8": (_r8_pos, _r8_neg),
    "R9": (_r9_pos, _r9_neg),
    "R8b": (_r8b_pos, _r8b_neg),
    "R-M1": (_rm1_pos, _rm1_neg),
    "R-M2": (_rm2_pos, _rm2_neg),
    "R3": (_r3_pos, _r3_neg),
    "R11": (_r11_pos, _r11_neg),
    "R12": (_r12_pos, _r12_neg),
    "R13": (_r13_pos, _r13_neg),
    "R14": (_r14_pos, _r14_neg),
    "R15": (_r15_pos, _r15_neg),
    "R16": (_r16_pos, _r16_neg),
    "R17": (_r17_pos, _r17_neg),
    "R18": (_r18_pos, _r18_neg),
}

DEFAULT_SEED = 20261202
_CASES_PER_KIND = 30


def _generated(seed: int = DEFAULT_SEED) -> list[tuple[str, list[dict], dict]]:
    """单 Random(seed) 按 RULE_ORDER 固定序消费 ⇒ 逐位可复现。"""
    rng = random.Random(seed)
    out: list[tuple[str, list[dict], dict]] = []
    for rule in RULE_ORDER:
        pos_fn, neg_fn = _BUILDERS[rule]
        prefix = rule.lower().replace("-", "")
        for i in range(_CASES_PER_KIND):
            pages, expect = pos_fn(rng, i)
            cid = f"{prefix}_pos_{i:02d}"
            label = {
                "case_id": cid,
                "intent": f"{rule} 正例 #{i}：隔离触发，期望精确三元组",
                "expect": [
                    {"page": e[0], "type": e[1],
                     "rule_id": e[2] if len(e) > 2 else rule}
                    for e in expect
                ],
                "allowed_extra_types": [],
                "known_gap": False,
            }
            out.append((cid, pages, label))
        for i in range(_CASES_PER_KIND):
            pages = neg_fn(rng, i)
            cid = f"{prefix}_neg_{i:02d}"
            label = {
                "case_id": cid,
                "intent": f"{rule} 负例 #{i}：合规/豁免变体，全页 0 finding",
                "expect": [],
                "allowed_extra_types": [],
                "known_gap": False,
            }
            out.append((cid, pages, label))
    return out


def build_generated_cases(seed: int = DEFAULT_SEED) -> dict[str, list[dict]]:
    return {cid: pages for cid, pages, _ in _generated(seed)}


def generated_labels(seed: int = DEFAULT_SEED) -> list[dict]:
    return [label for _, _, label in _generated(seed)]


def legacy_labels() -> list[dict]:
    """11 个 legacy case 的标签（expect 无 rule_id，按 (page,type) 集合语义）。

    intent 文案与金标 v1 原文一致；行为契约由 tests/unit/test_eval_findings.py 锁住。
    """
    def _c(cid: str, intent: str, expect: list[dict]) -> dict:
        return {"case_id": cid, "intent": intent, "expect": expect,
                "allowed_extra_types": ["completeness"], "known_gap": False}

    return [
        _c("clean_page",
           "精度护栏：干净页不得报出任何高价值缺陷（越界/倒序/批号/日期类）", []),
        _c("param_out_of_spec", "参数越界必须报出",
           [{"page": 1, "type": "param_out_of_spec"}]),
        _c("time_reversal_in_page", "页内开始晚于结束必须报出",
           [{"page": 1, "type": "time_reversal"}]),
        _c("batch_inconsistency", "跨页批号不一致必须报出（critical）",
           [{"page": 1, "type": "batch_inconsistency"}]),
        _c("suspicious_future_date", "远超当前年份的日期必须报出",
           [{"page": 1, "type": "suspicious_date"}]),
        _c("missing_exec_time",
           "有操作描述但缺执行时间 —— 应报 completeness（warning）",
           [{"page": 1, "type": "completeness"}]),
        _c("self_review_operator_eq_reviewer",
           "操作人=复核人（自检自核）—— M4/R12 已落地，由 known_gap 转为验收",
           [{"page": 1, "type": "self_review"}]),
        _c("mass_balance_unverifiable",
           "收率/物料平衡已声明合格范围但未记录实测值（R11）",
           [{"page": 1, "type": "mass_balance"}]),
        _c("doc_version_conflict",
           "同一文件编号出现两个版本（R15，旧版/作废版在用）",
           [{"page": 1, "type": "doc_version"}]),
        _c("equipment_check_unfilled",
           "设备/清洁确认项已声明（是/否）但未填写（R13）",
           [{"page": 1, "type": "equipment_state"}]),
        _c("deviation_missing_link",
           "记录有异常但未填写偏差编号，未关联偏差流程（R16）",
           [{"page": 1, "type": "deviation_link"}]),
    ]


def _write_gt(seed: int) -> None:
    """金标脚本化：cases 由代码生成；real_baselines/real_samples 原样拷贝。"""
    import json
    from datetime import date
    from pathlib import Path

    gt_path = Path(__file__).resolve().parents[1] / "docs" / "FINDING_GROUND_TRUTH.json"
    if not gt_path.exists():
        raise SystemExit(f"旧金标不存在（real_baselines/real_samples 须从其拷贝）：{gt_path}")
    old = json.loads(gt_path.read_text(encoding="utf-8"))
    new = {
        "schema_version": 2,
        "generated_at": date.today().isoformat(),
        "description": (
            "Finding 质量金标 v2（P1a 机器标注）。只存**标签**，不存业务原文。"
            "cases = 11 个 legacy 手工 case（expect 无 rule_id，按 (page,type) 集合语义）"
            " + 24 规则 × 60 个 label-by-construction 生成 case（expect 带 rule_id，"
            "按 (page,type,rule_id) 三元组多重集匹配）。输入由 scripts/synthetic_corpus.py"
            f" 确定性构造（seed={seed}，case_id 一一对应，由 eval_findings.py 交叉校验）。"
            "再生成：python scripts/synthetic_corpus.py --write-gt。"
        ),
        "scoring": {
            "tp": "期望项在产出中出现：带 rule_id 按 (page,type,rule_id) 三元组多重集匹配；"
                  "无 rule_id 按 (page,type) 集合语义（吸收该 pair 全部产出）",
            "fn": "期望项未被产出覆盖",
            "fp": "产出项未被任何期望覆盖，且 type 不在 allowed_extra_types 内",
            "noise": "type 属于 noise_types 的产出条数（单列为噪声 KPI，不计入 FP）",
            "per_rule": "带 rule_id 的 tp/fp/fn 项按 rule_id 分桶（micro 口径仍含全部项）",
        },
        "noise_types": ["completeness"],
        "cases": legacy_labels() + generated_labels(seed),
        "real_baselines": old["real_baselines"],
        "real_samples": old["real_samples"],
    }
    gt_path.write_text(json.dumps(new, ensure_ascii=False, indent=2) + "\n",
                       encoding="utf-8")
    print(f"已写入 {gt_path}：{len(new['cases'])} cases（seed={seed}）")


if __name__ == "__main__":  # 人工抽查 / 金标再生成
    import argparse

    ap = argparse.ArgumentParser(description="合成语料生成器")
    ap.add_argument("--write-gt", action="store_true",
                    help="把 legacy+generated 标签写入 docs/FINDING_GROUND_TRUTH.json")
    ap.add_argument("--seed", type=int, default=DEFAULT_SEED)
    args = ap.parse_args()
    if args.write_gt:
        _write_gt(args.seed)
    else:
        for cid, pages in build_cases().items():
            print(f"{cid}: {len(pages)} page(s), "
                  f"{sum(len(p['data']['steps']) for p in pages)} step(s)")
        gen = build_generated_cases(args.seed)
        print(f"generated: {len(gen)} cases (seed={args.seed})")