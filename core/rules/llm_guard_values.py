"""LLM finding 收权复核 —— L1 值形态 / L2 溯源（TODO 0-86 拆分）。

四层复核的设计背景、判据取舍与验收口径见主模块
``core.rules.llm_finding_guard`` 的模块 docstring —— 本包只在**物理上**分层，
判据语义与处置档位不变。

本模块只含纯函数：值形态合法性、结构化三元组定位、OCR 原文溯源。
"""
from __future__ import annotations

import re

from core.rules.parsing import _parse_number
from core.rules.spec_guard import _SPEC_TYPES, index_specs

#: 本模块复核的 finding source（规则层 rule/user_rule 不在此列 —— 它们是
#: 确定性产出，本身就是判据来源，不需要被复核）。
LLM_SOURCES = frozenset({"llm_page", "llm_cross", "llm_fallback"})

_SEV_RANK = {"critical": 3, "warning": 2, "info": 1}

# ── L1：值形态 ─────────────────────────────────────────────────────────

# 引号内的值：LLM 常写成 实际值为 'A' / “否”
_QUOTED_VALUE_RE = re.compile(r"['\"“”‘’]([^'\"“”‘’]{1,40})['\"“”‘’]")
# 无引号形态：「参数值为否，不符合规格范围」/「实际值为否」
_BARE_VALUE_RE = re.compile(r"(?:实际值|参数值|值)\s*[为是:：]?\s*([^\s,，。；;、）)]{1,24})")
# 日期/时间形态 —— 出现在"实测值"位置即为类型错配（列串位）
_DATEISH_RE = re.compile(r"\d{4}\s*[.\-/年]\s*\d{1,2}")
# 布尔/选项形态（勾选类），非数值
_BOOLEANISH = frozenset({"是", "否", "n/a", "na", "无法识别", "√", "×", "☑", "☐"})

#: 值位置的**评价词** —— 它们是判据措辞，不是实测值。提取器若把
#: 「T2101a~d 压力值超出规格范围」的"超出规格范围"当成实测值，会误判为
#: 非数值形态而抑制一条**真超差**（p9 实测）。命中即视为"取不到值"（fail-open）。
_NOT_A_VALUE = (
    "超出规格", "不符合规格", "超出范围", "不符合范围", "低于规格", "高于规格",
    "不符合标准", "不符合要求", "超差", "超标", "超限", "无法识别", "格式异常",
    "不符合操作指导", "未在规格",
)

#: **布尔/勾选类主张**的统一形态识别（B1-12）。
#:
#: 处置档位**不得由措辞决定**：旧实现只经 `_declared_spec_value`（认「…值为 X」/
#: 引号）取值，于是「参数值为否」(p39/p46) 走 L1 抑制、「勾选了否」(p45) 取不到值
#: ⇒ fail-open ⇒ 只降级 —— 同一件事两种档位，差别只是**用了哪个动词**。
#: 下面两侧分别覆盖「动词 + 了/为 + 是/否」与「值位置 + 是/否」两族写法。
#: ⚠️ `(?![一-龥])` 排除疑问词「是否」本身，避免任何含"是否…"的文案被误判。
_BOOLEAN_CLAIM_RE = re.compile(
    r"(?:勾选|选择|选中|标记|填写|判定|判断)\s*(?:了|为|是|作|的)?\s*"
    r"['\"“”‘’]?\s*([是否])(?![一-龥])"
    r"|(?:实际值|参数值|记录值|实测值|测定值|值)\s*[为是:：]?\s*"
    r"['\"“”‘’]?\s*([是否])(?![一-龥])"
)

def _finding_text(f: dict) -> str:
    """finding 的可读文本（描述 + 原文摘录），判据解析统一入口。"""
    return f"{f.get('description') or ''} {f.get('ocr_text') or ''}"


def _plain_text(raw_html: str) -> str:
    """去 HTML 标签 —— grounding 用完整原始文本，不受发给 LLM 的截断影响。"""
    return re.sub(r"<[^>]+>", " ", raw_html or "")


def _grounding_tools(raw_html: str):
    """惰性取 grounding 工具（复用 page_analyzer 同源实现，避免第二份漂移）。"""
    from core.grounding import (  # 局部导入：避免 rules 包在 import 期耦合
        _normalize_grounding_text,
        _normalize_preserving_tokens,
    )

    plain = _plain_text(raw_html)
    return _normalize_grounding_text(plain), _normalize_preserving_tokens(plain)


def _value_is_grounded(raw_html: str, value: str) -> bool:
    """value 的数字分量能否在 OCR 原文中定位（复用 page_analyzer 判据）。"""
    from core.grounding import _value_grounded

    text, tokens = _grounding_tools(raw_html)
    return _value_grounded(text, value, tokens)


def _declared_spec_value(f: dict) -> str | None:
    """从 LLM 文案里取出它声明的"实测值"字面量。

    取不到、或取到的其实是**判据措辞**（"超出规格范围"等评价词）时返回
    ``None`` —— 后者不是"值形态非法"，而是"本模块无从判断"，必须 fail-open
    （否则会把一条真超差当作"非数值"抑制掉，p9 实测）。
    """
    text = f"{f.get('description') or ''} {f.get('ocr_text') or ''}"
    value = None
    m = _QUOTED_VALUE_RE.search(text)
    if m:
        value = m.group(1).strip()
    else:
        m = _BARE_VALUE_RE.search(text)
        if m:
            value = m.group(1).strip()
    if not value:
        return None
    if any(w in value for w in _NOT_A_VALUE):
        return None
    return value


def _declared_boolean_literal(f: dict) -> str | None:
    """文案是否在断言一个**布尔/勾选结果**；是则返回字面量（``"是"``/``"否"``）。

    这是布尔类的**统一类型闸门**（B1-12）：判据是"文案断言了勾选结果"这一**性质**，
    与它用哪个动词无关。

    ⚠️ 为什么不能只靠 :func:`_declared_spec_value`：它认「…值为 X」与引号形态，
    于是「参数值为否」(p39/p46) 能取到值 ⇒ L1 抑制，而「**勾选了否**」(p45)
    取不到值 ⇒ fail-open ⇒ 只降级。**同一件事两种档位，差别只是措辞用了哪个动词。**
    Round 53 已渲染原页核实：p39/p45/p46 三页的「是」框才是有 √ 的那个，
    三处的"否"主张**全是 LLM 读反**（假阳性）⇒ 本就该得到同一种处置。

    ⚠️ 负向预查 ``(?![一-龥])`` 用于排除疑问词「**是否**」本身
    （「是否将柱内甲醇压干」）—— 否则任何含"是否…"的文案都会被误判成布尔主张。
    """
    text = _finding_text(f)
    m = _BOOLEAN_CLAIM_RE.search(text)
    if not m:
        return None
    return m.group(1) or m.group(2)


def _boolean_type_mismatch_reason(literal: str) -> str:
    """布尔类类型错配的**唯一**文案（`_layer_of` 依赖「勾选/布尔形态」这个子串）。"""
    return (
        f"声明的实测值「{literal}」为勾选/布尔形态，不构成数值超差"
        f"（疑似类型错配：应归 completeness/equipment_state 而非 param_out_of_spec）"
    )


def _check_spec_value_shape(f: dict, structured: dict | None) -> str | None:
    """L1（强证据 · 抑制）：`param_out_of_spec` 声明的实测值**形态非法**。

    形态非法 = 判定在逻辑上不成立：
    - 勾选/布尔值（"否"）不是数值 ⇒ 不构成"超出规格范围"（p39/p45/p46 类型错配）
    - 日期值（``2025.01.21``）出现在数值列 ⇒ 列串位（p17）
    - 无任何数字的字面量 ⇒ 不是数值

    「声明的值在结构化抽取中查无此值」属**弱证据**，见
    :func:`_spec_value_unlocatable`（降级而非抑制）。

    返回抑制理由；``None`` 表示不适用或判不了（fail-open）。
    """
    if str(f.get("type") or "") not in _SPEC_TYPES:
        return None
    # ④ 类型错配：布尔/选项值不构成"超出规格范围"。
    # **统一类型闸门（B1-12）必须先于"取值"判定** —— 否则档位由措辞决定（见
    # `_declared_boolean_literal` 的说明）。
    boolean_literal = _declared_boolean_literal(f)
    if boolean_literal is not None:
        return _boolean_type_mismatch_reason(boolean_literal)
    value = _declared_spec_value(f)
    if not value:
        return None  # 取不到值 ⇒ 判不了 ⇒ fail-open
    low = value.strip().lower()
    if low in _BOOLEANISH:
        return _boolean_type_mismatch_reason(value)
    # ② 列串位：日期形态出现在"实测值"位置
    if _DATEISH_RE.search(value):
        return (
            f"声明的实测值「{value}」为日期形态，不是数值"
            f"（疑似列串位：日期被串进数值列）"
        )
    # 纯非数值（无任何数字）
    if _parse_number(value) is None:
        return f"声明的实测值「{value}」非数值形态，超差判定不成立（疑似列串位）"
    return None


def _spec_value_unlocatable(f: dict, structured: dict | None) -> str | None:
    """L1（弱证据 · 降级）：声明的实测值在该页结构化抽取中查无此值。

    LLM 判"超差"所依据的值不存在于记录（p17 的 ``'2025.01.21'``、p26 的
    ``45.6°C``）—— 但这**也可能是抽取层丢了值**，故只降级（保留给人工看），
    不抑制：GMP 场景漏检代价高于误报。
    """
    if str(f.get("type") or "") not in _SPEC_TYPES:
        return None
    if not structured:
        return None
    value = _declared_spec_value(f)
    if not value or _parse_number(value) is None:
        return None  # 形态非法的已由 L1 强证据分支处理
    actuals = {
        str(a).strip().replace(" ", "")
        for _n, _s, a in index_specs(structured) if str(a).strip()
    }
    if not actuals:
        return None
    v = value.replace(" ", "")
    if v in actuals or any(v in a for a in actuals):
        return None
    return (
        f"声明的实测值「{value}」在该页结构化抽取中查无此值"
        f"（判定所依据的值不在记录里，疑似串位/幻觉，请人工核对原页）"
    )


# ── L2：溯源（grounding）────────────────────────────────────────────────

#: 需要溯源的数字最小长度 —— 与 page_analyzer._GROUNDING_MIN_DIGITS 同源口径。
#: 短数字（页码/年份）在原文中大量巧合命中，不具区分度。
_LONG_NUM_RE = re.compile(r"\d{4,}(?:\.\d+)?")


def _check_grounding(
    f: dict,
    raw_html: str,
    exclude_dates: set[tuple[int, int, int]] | None = None,
) -> str | None:
    """L2：文案里的长数字必须能在 OCR 原文中定位。

    返回降级理由；``None`` 表示通过。

    ⚠️ **B2-12：系统注入的值不算"凭空"**。``exclude_dates`` 传文档级自述的
    「当前日期/当前年份」池（:func:`_document_current_dates`）—— 那类值来自
    **系统提示词注入的当天日期**（如 `2026-09-18`），**本来就不该出现在 OCR
    原文里**。旧实现对它们照样扣「疑似提取幻觉」的帽子 ⇒ **降级理由说谎**
    （Round 46 实测 19 条 L2 降级里 14 条属此类）。

    为什么按**年份**排除而不是整条日期：字面量粒度不一（文案常只写
    `当前年份 2026`，池里存的是 `(2026,0,0)`；也可能写 `2026.09.18`，池里是
    `(2026,9,18)`）。只比对年份是**保守方向**的取舍：宁可少扣一次"幻觉"，
    也不要把系统注入值说成编造 —— 这类条目仍会经 L4 封顶留在人工可见档。

    ⚠️ 顺序上有 B1-4 ① 先挡（`_check_current_date_reference` 会**抑制**这类
    条目），故本参数是**防御性**的第二道：一旦 ① 因凑不出两侧字面量而
    fail-open，理由也不会变成假话。回归护栏见
    ``tests/unit/test_llm_finding_guard.py::TestL2GroundingExcludesSystemDates``。
    """
    if not raw_html:
        return None  # 无原文可比 ⇒ fail-open
    pool_years = {"%04d" % v[0] for v in (exclude_dates or set())}
    text = f"{f.get('description') or ''} {f.get('ocr_text') or ''}"
    ungrounded = [
        tok
        for tok in _LONG_NUM_RE.findall(text)
        if not _value_is_grounded(raw_html, tok) and tok[:4] not in pool_years
    ]
    if not ungrounded:
        return None
    shown = ", ".join(ungrounded[:3])
    return f"文案中的数字（{shown}）在 OCR 原文中无法定位，疑似提取幻觉"
