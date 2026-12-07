"""LLM finding 收权复核 —— 内容类判据与文案收口（TODO 0-86 拆分）。

跨零点裸时刻、签名姓名 OCR 变体、推测性表述、手写读数派生结论，以及
``apply_review`` 收尾用的文案改写（指控措辞 / 手写附注 / OCR 口径）。
设计背景见主模块 ``core.rules.llm_finding_guard``。
"""
from __future__ import annotations

import re

from core.rules.llm_guard_values import LLM_SOURCES, _finding_text

#: **推测性/不确定表述** —— LLM"没看清"时的措辞。
#:
#: 这类文案不能作为异常结论：「识别不出」与「记录有问题」是两件事。v4 prompt
#: 的「完整性检查规范」已明令禁止输出「无法准确识别」「可能缺失」「疑似遗漏」
#: 等表述，但 LLM 仍会输出（实测 p6：「操作者签名日期 18222 无法识别」被报为
#: finding，且原文里那些数字是 OCR 粘连产物）⇒ **提示词约束不住，只能代码收权**。
_SPECULATIVE_RE = re.compile(
    r"无法识别|无法判断|无法确定|无法确认|识别不清|未能识别|识别失败|"
    r"疑似|可能|或许|不确定|不清晰|模糊|看不"
)

#: R132 / TODO 0-74：**手写数字派生硬结论**的降级闸门。
#:
#: 实测（试用批记录 p9）：物料平衡条目「领用数 20 只、使用数 30 只 ⇒ 不平衡」，
#: 原页三格直读是 领用 30 / 使用 30 / 损耗 0（手写「3」被 OCR 读成「2」）。
#: 规则层对**超差**已有同类护栏（0-72），但 LLM 的**跨字段算术结论**没有：
#: 它拿两个手写读数做比较，就把「读数可能错」升级成「记录不平衡」。
#:
#: 只对"结论依赖数值比较"的条目生效；且**只在结构化数据确实把参与比较的
#: 数字标成 handwritten 时**降级（fail-open：无手写证据 ⇒ 不动）。
_HW_NUMERIC_TYPES = frozenset({"mass_balance"})
#: 手写读数派生结论的**用户可见**附注（R133）：降级之外还要说清"不作偏差结论"。
_HW_CAVEAT = "（该结论依赖手写读数，读数未经独立复核 ⇒ 不作为偏差结论，请对照原页核对）"
_COMPARISON_RE = re.compile(
    r"大于|小于|多于|少于|不平衡|不一致|不相等|不等于|超出|不足|超过"
)
_NUM_TOKEN_RE = re.compile(r"(?<![\d.])\d+(?:\.\d+)?(?![\d.])")

#: 指控性措辞（R132 / TODO 0-75）：LLM 用「篡改/伪造/造假」给记录定性，
#: 而它的全部证据常常只是**一个自己也可能读错的 OCR 字面量**（实测 p8
#: 「复核人签名日期 2015.6.03……记录篡改嫌疑」，原页是 2025.06.30）。
#: GMP 场景里"疑似篡改"是能改变放行结论的指控，不得由单条弱证据发出。
_ACCUSATION_RE = re.compile(r"(?:记录)?(?:篡改|伪造|造假|捏造)(?:嫌疑)?")
_ACCUSATION_REASON = (
    "文案含「篡改/伪造/造假」指控，但证据仅为单条 OCR 读数（同一读数可能误读）"
    " ⇒ 改为需人工核对"
)
#: 实测原句的整体替换 —— 比逐词替换读起来通顺，且不保留"明显的日期错误"
#: 这种同样越过证据的定性。
_ACCUSATION_SENTENCE_RE = re.compile(
    r"存在明显的日期错误或(?:记录)?篡改嫌疑"
)

#: 纯时刻（`14:12` / `14时12分`）。用于识别"两个裸时刻比大小"的断言。
_CLOCK_ONLY_RE = re.compile(r"(?<!\d)(\d{1,2})\s*[:时]\s*(\d{2})(?!\d)")

#: 文本里出现**日期或日号**就说明"哪一天"是写了的事实 ⇒ 可判，不属本裁定。
#: ⚠️ 只认 `2025.01.20` / `1月20日` / `18日` 这类；`14时` 不是日期（`时` 不在类里）。
_DATE_MARK_RE = re.compile(r"\d{4}\s*[-./年]|\d{1,2}\s*[月日]")

#: "把两个时刻的先后说成缺陷"的措辞。
_REVERSAL_WORD_RE = re.compile(r"倒置|倒序|颠倒|晚于|早于|矛盾")

#: 可能承载"两个裸时刻先后"断言的类型。`user_rule` 一并覆盖 —— 与 CR-28
#: 同源：用户规则的判定同样是 LLM 产出的，只认 `time_reversal` 会留同一个洞。
_CROSS_MIDNIGHT_TYPES = frozenset({"time_reversal", "user_rule"})


#: "第N页" —— 用来识别**跨页**断言（跨页比较的是两道工序，不属同一工序内部）。
_PAGE_REF_RE = re.compile(r"第\s*(\d+)\s*页")


def _is_cross_midnight_clock_claim(text: str) -> bool:
    """文案是否只是「两个**不带日期**的时刻比大小」（CR-6）。

    为什么这类断言不能成立：批记录里 `14:12 → 08:18`、`23:04 → 00:04` 是
    **跨日生产**的正常写法（含参数矩阵跨午夜继续取样）。缺日期时，"同一天
    倒序"与"跨零点"在结构化数据上**无法区分** —— 两个裸时刻无论谁大，都能
    被"跨了一次零点"解释。既然无法证伪，就不该以缺陷的形式进入待处理列表。

    ⚠️ 只在**文案自身没有日期/日号**时生效。文案写了 `2025-01-20 14:12`
    这类日期 ⇒ 这一天是事实，同一天内"晚于"就是真倒序，照报。
    ⚠️ 只在**同一工序内部**生效。实测 10 页 p6「工序 开始(23:10) 早于第4页
    工序10 开始(13:00)」—— 这是**两道不同工序**的边界，按跨零点解释要绕
    13.8 小时且跨页，不成立。判据用"文案里出现两个不同页码"来识别跨页断言；
    同一工序内部的文案不带页码（`rule_time` 的页内文案只有一个"第N页"）。
    ⚠️ 只在文案里**恰好两个**时刻时生效：三个以上时刻的断言（如"三个点
    都不单调"）不是本形态，交给别的层。
    ⚠️ 实测保留项：p45「结束时间'12时09分'早于开始时间'18日09时07分'」
    带 `18日` ⇒ 不命中（那是"LLM 假设同一天"的另一种失效，不在 CR-6 范围）。
    """
    if not text:
        return False
    if not _REVERSAL_WORD_RE.search(text):
        return False
    if _DATE_MARK_RE.search(text):
        return False
    if len(set(_PAGE_REF_RE.findall(text))) >= 2:
        return False
    clocks = _CLOCK_ONLY_RE.findall(text)
    return len(clocks) == 2


#: 文案里"两个名字被拿来对比"的形态：`王小雨 vs 王涛雨` / `张三与李四`。
#: 只认**紧贴分隔词**的两个 2–4 字中文词，避免把「检查人）与复核人」这类
#: 括号隔开的角色名当成人名。
_NAME_PAIR_RE = re.compile(
    r"([一-龥]{2,4})\s*(?:vs\.?|VS|与|和)\s*([一-龥]{2,4})"
)
#: 括号形态：`检查人（王小雨）与…（王涛雨）` —— 跨页 LLM 习惯把两个名字
#: 分别放进括号、中间隔着角色词，紧贴形态匹配不到（实测 p3 的 llm_cross 版本）。
#: 中间允许 40 字，且遇到句读即止，避免跨句把无关括号配成一对。
_NAME_PAIR_PAREN_RE = re.compile(
    r"[（(]([一-龥]{2,4})[）)][^。；\n]{0,40}?[（(]([一-龥]{2,4})[）)]"
)


def _name_variant_pair(text: str) -> tuple[str, str] | None:
    """文案对比的两个名字是否**仅差一个字**（手写 OCR 变体）。

    实测（试用批记录 p3）：同一栏两次签名被识别为「王小雨」与「王涛雨」，
    被判为"签名姓名不一致"（R95/A4）—— 同一人手写签名在 OCR 里差一个字
    是常态，把这种差异当成"不同签名人"会制造假缺陷。
    """
    pairs = _NAME_PAIR_RE.findall(text) + _NAME_PAIR_PAREN_RE.findall(text)
    for a, b_ in pairs:
        if a == b_ or len(a) != len(b_):
            continue
        if sum(1 for x, y in zip(a, b_) if x != y) == 1:
            return a, b_
    return None


def _check_name_variant_claim(f: dict) -> str | None:
    """L3（弱证据 · 降级）：把"同一人名的 OCR 变体"当成"不同签名人"。

    只降级不抑制 —— 它仍然是"这页签名需要看一眼"的有效线索（也提示 OCR
    在该页不稳定），但不该以"签名人不同"的确定性语气出现。
    """
    text = _finding_text(f)
    if not re.search(r"不一致|不同|不符|差异", text):
        return None
    pair = _name_variant_pair(text)
    if pair is None:
        return None
    return (
        f"两个签名「{pair[0]}」与「{pair[1]}」仅差一个字，属手写体 OCR 变体，"
        f"不构成「不同签名人」的结论 ⇒ 降级为待人工核对"
    )

def _check_speculative(f: dict) -> str | None:
    """L1'（弱证据 · 降级）：文案属**推测性表述**，不构成异常结论。

    「识别不出」与「记录有问题」是两件事（p6「签名日期 18222 无法识别」实测）。
    降级而非抑制 —— 它仍是有价值的人工核对线索，只是不该以 critical/warning
    的确定性语气出现。
    """
    m = _SPECULATIVE_RE.search(_finding_text(f))
    if not m:
        return None
    return (
        f"文案为推测性表述（命中「{m.group(0)}」），不能作为异常结论"
        f"（v4 prompt 已禁止此类表述）⇒ 降级为待人工核对"
    )


def _handwritten_numeric_tokens(structured: dict | None) -> set[str]:
    """该页结构化抽取里**标为手写**的数值字面量集合（R132 / 0-74）。

    ``value_source`` 由抽取器/OCR 低置信占位符共同决定（``core.rules.base``），
    是"这个数字是手写填的"的机器事实；``handwritten`` 是 LLM 标注，只作补充。
    """
    if not isinstance(structured, dict):
        return set()
    out: set[str] = set()

    def _collect(value) -> None:
        for tok in _NUM_TOKEN_RE.findall(str(value or "")):
            out.add(tok)

    for step in structured.get("steps") or []:
        if not isinstance(step, dict):
            continue
        for p in step.get("parameters") or []:
            if isinstance(p, dict) and p.get("value_source") == "handwritten":
                _collect(p.get("value"))
        for m in step.get("measurements") or []:
            if not isinstance(m, dict):
                continue
            for cell in (m.get("values") or {}).values():
                if isinstance(cell, dict) and cell.get("value_source") == "handwritten":
                    _collect(cell.get("actual"))
        for note in step.get("handwritten") or []:
            _collect(note)
    return out


def _check_handwritten_numeric_conclusion(f: dict, structured: dict | None) -> str | None:
    """L3（弱证据 · 降级）：数值比较结论建立在**手写读数**上（R132 / 0-74）。

    实测 p9：LLM 拿「领用 20 / 使用 30」判"物料平衡错误"，而这两个数都是
    手写填写的；原页直读领用是 30。手写数字被 OCR 误读 ⇒ 比较的前提可能
    不成立。此处**只降级、不抑制**：记录是否真的不平衡仍需人工核对原页。
    """
    ftype = str(f.get("type") or "")
    if ftype not in _HW_NUMERIC_TYPES:
        return None
    if not _COMPARISON_RE.search(_finding_text(f)):
        return None
    cited = set(_NUM_TOKEN_RE.findall(_finding_text(f)))
    if not cited:
        return None
    hw = _handwritten_numeric_tokens(structured)
    hit = cited & hw
    if not hit:
        return None
    return (
        f"结论依赖手写数值（{'/'.join(sorted(hit)[:4])}），手写数字 OCR 易误读"
        f"且未获独立复核 ⇒ 降级为需核对，请对照原页确认读数"
    )


def handwritten_caveat_clause(f: dict) -> str:
    """手写读数派生结论的**用户可见**附注（R133）。

    0-74 只做了"降级"，文案本身仍写着"物料平衡存在逻辑错误" —— 严重度降了，
    结论没降。验收口径要求"文案明确读数未经复核 ⇒ 不作为偏差结论"，故补一句
    **面向复核员**的附注（与 `validity_overdue_clause` 同形态：补事实，不搬内部理由；
    内部理由仍在 `guard_reason`）。
    """
    if str(f.get("type") or "") not in _HW_NUMERIC_TYPES:
        return ""
    if not str(f.get("guard_reason") or "").startswith("结论依赖手写数值"):
        return ""
    if _HW_CAVEAT in str(f.get("description") or ""):
        return ""
    return _HW_CAVEAT


_SIG_NAME_MISSING_RE = re.compile(r"(缺少|缺失|未填|空白|为空).{0,8}签名(人)?姓名")
#: 签名栏"姓名缺失"是 OCR 与手写体最常见的失效方向；断言必须带可核对口径。
_SIG_NAME_HEDGE = "（OCR 对签名姓名可能漏识别，如原页该栏已签请以原页为准）"


def hedge_signature_name_claim(f: dict) -> str:
    """LLM 断言「签名栏缺少姓名」时补 OCR 漏识别口径（R133）。

    实证：10 页记录 p9 步骤12，原页签名格已签，OCR 只取到日期 ⇒ LLM 报
    「仅有日期，缺少签名人姓名」。规则层同类条目早已带「如原页已签，属 OCR
    漏识别」，LLM 侧没有 ⇒ 同一现象两套口径。这里只补口径、不改结论。
    """
    if str(f.get("source") or "") not in LLM_SOURCES:
        return ""
    desc = str(f.get("description") or "")
    if "OCR" in desc or not _SIG_NAME_MISSING_RE.search(desc):
        return ""
    return _SIG_NAME_HEDGE


def sanitize_accusatory_wording(f: dict) -> dict | None:
    """把 LLM 的指控性措辞改为中性表述（R132 / 0-75）。

    只动 ``source ∈ LLM_SOURCES``：规则层文案是确定性判据，且从不使用
    「篡改/伪造」这类定性。返回**新副本**，``guard_reason`` 记录改写原因
    （不拼进 description —— 与 CR-1 同一条纪律：内部理由不进用户可见正文）。
    """
    if not isinstance(f, dict):
        return None
    if str(f.get("source") or "") not in LLM_SOURCES:
        return None
    desc = str(f.get("description") or "")
    if not _ACCUSATION_RE.search(desc):
        return None
    new_desc = _ACCUSATION_SENTENCE_RE.sub(
        "日期读数可能异常（不排除 OCR 误读），需人工核对", desc,
    )
    new_desc = _ACCUSATION_RE.sub("需人工核对", new_desc)
    nf = dict(f)
    nf["description"] = new_desc.strip()
    # 已有降级理由时**追加**（不覆盖）：措辞改写与"为什么降级"是两件事，
    # 但都要在台账里可回看（GMP 可追溯）。
    _prev = str(nf.get("guard_reason") or "").strip()
    nf["guard_reason"] = f"{_prev}；{_ACCUSATION_REASON}" if _prev else _ACCUSATION_REASON
    return nf


# ═══════════════════════════════════════════════════════════════════════
# B12-4：N/A 与划线 —— 「不适用」不是「没填」
# ═══════════════════════════════════════════════════════════════════════

#: 「某栏内容为空 / 空白」类断言（要拿结构化值做反证）。
_EMPTY_FIELD_CLAIM_RE = re.compile(
    r"内容为空|为空|空白|未填写|未填|空值|没有填写"
)

#: 「表格里有多行空白数据行」类断言（要拿原表形态做反证）。
_BLANK_ROW_CLAIM_RE = re.compile(
    r"空白(?:的)?(?:数据)?行|整行空白|多行空白|空行|空白行"
)


def _iter_named_values(structured: dict | None):
    """产出 ``(字段名, 值)`` —— 页级结构化里所有**有名字**的可判字段。

    覆盖参数（``name/value``）、参数矩阵单元格（``列名/actual``）与签名
    （``role/name``）。刻意不复用规则层的迭代器：守卫链与规则层解耦，
    避免为了几个字段把两套判据耦合成循环依赖。
    """
    if not isinstance(structured, dict):
        return
    for step in structured.get("steps") or []:
        if not isinstance(step, dict):
            continue
        for p in step.get("parameters") or []:
            if isinstance(p, dict):
                yield str(p.get("name") or ""), p.get("value")
        for m in step.get("measurements") or []:
            if not isinstance(m, dict):
                continue
            for col, cell in (m.get("values") or {}).items():
                if isinstance(cell, dict):
                    yield str(col or ""), cell.get("actual", cell.get("value"))
    for sig in structured.get("signatures") or []:
        if isinstance(sig, dict):
            yield str(sig.get("role") or ""), sig.get("name")


def check_na_value_claim(f: dict, structured: dict | None) -> str | None:
    """「字段内容为空」的断言，被同页结构化值 ``N/A`` 直接反证。

    实测 `0c5cfb00` p3：「上批产品名称/批号：字段内容为空」—— 原页写的是
    ``n/a``（首道工序没有上批）。N/A 是**已填的答案**，不是空白。
    只在**文案点名了该字段**且该字段值确为 N/A 时抑制（fail-open：
    结构化没抽到该字段 ⇒ 不动，交给人工）。
    """
    from core.blank_value import is_na_value

    if not isinstance(f, dict) or str(f.get("source") or "") not in LLM_SOURCES:
        return None
    text = _finding_text(f)
    if not _EMPTY_FIELD_CLAIM_RE.search(text):
        return None
    for name, value in _iter_named_values(structured) or ():
        clean = name.strip()
        if len(clean) < 2 or clean not in text:
            continue
        if is_na_value(value):
            return (
                f"该栏「{clean}」在原页填写的是「{str(value).strip()}」"
                f"（N/A = 本栏不适用），不是空白 ⇒ 不构成记录缺失"
            )
    return None


def _row_blank(cells: list[str]) -> bool:
    """整行是否**没有内容**；只写了行号（`9`）的行也算空（印刷模板的行序号）。"""
    filled = [c for c in cells if re.sub(r"\s+", "", c or "")]
    if not filled:
        return True
    return len(filled) == 1 and bool(re.fullmatch(r"\d{1,3}", filled[0].strip()))


def check_trailing_blank_rows(f: dict, raw_html: str | None,
                              structured: dict | None = None) -> str | None:
    """「多行空白数据行」的断言，若空白行只是**表格末尾的未用模板行**⇒ 抑制。

    实测 `试用批记录` p8：罐体参数表画了 7 行数据 + 若干行空白（原页划线/
    N/A 表示不适用）。印刷表单的固定行数本来就会剩空行 —— 这不是"记录不完整"。
    判据是**位置**：所有空白行都在最后一条有内容的行之后（表内中段有空白
    行 ⇒ 可能是真漏填，不动）。
    """
    from core.blank_column import _CELL_RE, _ROW_RE, _TABLE_RE, _cell_text

    if not isinstance(f, dict) or str(f.get("source") or "") not in LLM_SOURCES:
        return None
    if not _BLANK_ROW_CLAIM_RE.search(_finding_text(f)):
        return None
    # 结构化已明确标出「被划线/不适用」的行 ⇒ 直接采信更具体的机器事实。
    if isinstance(structured, dict):
        struck_rows = 0
        for step in structured.get("steps") or []:
            if not isinstance(step, dict):
                continue
            for m in step.get("measurements") or []:
                if isinstance(m, dict) and m.get("struck"):
                    struck_rows += 1
        if struck_rows:
            return (
                f"该表有 {struck_rows} 行在原页被划线/N/A（抽取层标记 struck），"
                f"属不适用项 ⇒ 不构成记录缺失"
            )
    for table in _TABLE_RE.findall(str(raw_html or "")):
        rows = [_CELL_RE.findall(tr) for tr in _ROW_RE.findall(table)]
        if not rows:
            continue
        texts = [[_cell_text(c[2]) for c in r] for r in rows]
        blank = [_row_blank(t) for t in texts]
        last_filled = max((i for i, b in enumerate(blank) if not b), default=-1)
        if last_filled < 0:
            continue  # 整表空白：交给空白栏/核对集，不在此抑制
        blanks = [i for i, b in enumerate(blank) if b]
        # 只有**全部**空白行都在最后一条有内容的行之后，才算"末尾未用行"；
        # 中段出现过空白行 ⇒ 可能是真漏填（fail-safe：不抑制）。
        if len(blanks) >= 2 and all(i > last_filled for i in blanks):
            return (
                f"该表末尾有 {len(blanks)} 行整行空白（最后一条有内容的是第 "
                f"{last_filled + 1} 行）—— 印刷表单固定行数的未用行"
                f"（原页以划线/N/A 表示不适用）⇒ 不构成记录不完整"
            )
    return None


# ── E3：N/A 划线约定的四个证据型判据（全部 fail-open）─────────────────
#
# 实测 job 3a1b6095 五条 rejected 误报（p7/p17/p22/p27/p36）：原页既无 N/A
# 字符串、结构化也无 struck 标记 —— 上面两条判据够不着。这些页的"不适用/
# 未用"约定证据在**表格形态**里：勾选状态、签名栏 rowspan 跨行覆盖、收尾行
# 日期与页头一致、标签行签名日期齐全。每条判据只认机器事实；证据缺失一律
# 保留（p27「□有/□无」双未勾即反例：无证据 ⇒ 不抑制）。

#: 异常现象栏的字段名（勾「无异常」时这些栏留白属正常填写）。
_ANOMALY_FIELD_RE = re.compile(r"异常现象|发现问题|报告人|处理措施|处理人")
#: 「☐ 有 / ☑ 无」：**已勾选「无」**（容空白；双未勾/勾「有」不算）。
_CHECKED_NO_RE = re.compile(
    r"[☐□]\s*有\s*[/／]\s*[☑☒✓✔]\s*无|[☑☒✓✔]\s*无\s*[/／]\s*[☐□]\s*有"
)


def check_anomaly_checkbox_claim(f: dict, raw_html: str | None) -> str | None:
    """「异常现象栏空白」断言，被同表「有无异常」勾选状态反证 ⇒ 抑制。

    实测 p7：同表上一行「生产有无异常 ☐ 有 / ☑ 无」勾的是「无」——
    无异常时报告人/处理措施/处理人自然不填，留白是**正确填写**。
    只认"已勾无"的机器形态；双未勾（实测 p27「□有/□无」）⇒ 无证据，
    保留待人工（fail-open）。
    """
    from core.blank_column import _TABLE_RE

    if not isinstance(f, dict) or str(f.get("source") or "") not in LLM_SOURCES:
        return None
    text = _finding_text(f)
    if not _EMPTY_FIELD_CLAIM_RE.search(text):
        return None
    fields = set(_ANOMALY_FIELD_RE.findall(text))
    if not fields:
        return None
    for table in _TABLE_RE.findall(str(raw_html or "")):
        if not _CHECKED_NO_RE.search(table):
            continue
        if any(k in table for k in fields):
            return (
                "同表「生产有无异常」已勾选「无」⇒ 无异常时异常现象栏"
                "（发现问题/报告人/处理措施/处理人）留白属正常填写，不构成记录缺失"
            )
    return None


#: 签名列的表头名（精确匹配，避免把正文里的「操作者 xxx」当表头）。
_SIG_COL_NAMES = frozenset({"操作者", "复核者", "操作人", "复核人", "签名"})
#: 完整日期（2025.01.21 / 2025年01月21日 / 2025-1-21）。
_DATE_FULL_RE = re.compile(r"\d{4}\s*[./\-年]\s*\d{1,2}\s*[./\-月]\s*\d{1,2}\s*日?")
#: 日期三元组（归一比对用）。
_DATE_TRIPLE_RE = re.compile(r"(\d{4})\s*[./\-年]\s*(\d{1,2})\s*[./\-月]\s*(\d{1,2})")
#: 页头生产日期。
_PROD_DATE_RE = re.compile(
    r"生产日期[：:]\s*(\d{4})\s*[年./\-]\s*(\d{1,2})\s*[月./\-]\s*(\d{1,2})\s*日?"
)


def _span_grid(table_html: str) -> list[list[tuple[str, int, bool]]]:
    """与 ``blank_column._grid`` 同形展开，但每格带**来源行号**与 colspan 标记。

    来源行号用于区分"本行新填的内容"与"上方 rowspan 的延续"——空白行的
    签名格是 rowspan 延续（不是本行内容），序号列同理；不区分就无法正确
    判断"整行空白"（实测 p22 空白行展开后带着签名与序号文本）。
    colspan 标记用于识别"合并格汇总行"（见 ``_sig_blocks``）。
    """
    from core.blank_column import _CELL_RE, _ROW_RE, _SPAN_RE, _cell_text

    rows: list[list[tuple[str, int, bool]]] = []
    pending: dict[tuple[int, int], tuple[str, int, bool]] = {}
    for r, tr in enumerate(_ROW_RE.findall(table_html)):
        cells = _CELL_RE.findall(tr)
        if not cells:
            continue
        grid: list[tuple[str, int, bool]] = []
        col = 0
        ci = 0
        while ci < len(cells) or (r, col) in pending:
            if (r, col) in pending:
                grid.append(pending.pop((r, col)))
                col += 1
                continue
            _, attrs, content = cells[ci]
            ci += 1
            text = _cell_text(content)
            span = dict((k.lower(), int(v)) for k, v in _SPAN_RE.findall(attrs))
            rs = max(1, span.get("rowspan", 1))
            cs = max(1, span.get("colspan", 1))
            for dc in range(cs):
                grid.append((text, r, cs > 1))
                for dr in range(1, rs):
                    pending[(r + dr, col + dc)] = (text, r, cs > 1)
            col += cs
        rows.append(grid)
    return rows


def _sig_blocks(grid: list[list[tuple[str, int, bool]]]):
    """产出 ``(签名列号, [(行号, 网格行)])`` —— 同一签名 rowspan 覆盖的数据块。

    块边界由签名格的**来源行号**决定：签署行及其全部延续行属同一块；
    遇到新的签名格（下一道工序的签名）即止。这样块后面的"工序收率计算行"
    不会被误当成本表数据行（实测 p22：收率行在空白行之后，若按整表
    last_filled 判"末尾"会失效）。

    另一个边界（p22 实测）：签名 rowspan 可能连**合并格汇总行**（如
    「新鲜无水甲醇批号/用量」colspan 行）一起覆盖。汇总行不是逐列数据行，
    遇到"有合并格且本行新填内容属实质数据"的行即止；但空白/收尾行不受
    此限（p17 收尾行的日期格本身是 colspan，仍须留在块内）。
    """
    for hi, row in enumerate(grid):
        sig_cols = [i for i, (t, _o, _m) in enumerate(row) if t.strip() in _SIG_COL_NAMES]
        if not sig_cols or sum(1 for t, _o, _m in row if t.strip()) < 2:
            continue
        last_col = max(sig_cols)
        for r0 in range(hi + 1, len(grid)):
            row0 = grid[r0]
            if len(row0) <= last_col:
                continue
            cells0 = [row0[c] for c in sig_cols]
            if not all(t.strip() for t, _o, _m in cells0):
                continue
            if {o for _t, o, _m in cells0} != {r0}:
                continue  # 签名格必须在本行新签（rowspan 起点），不是延续
            block = []
            for r in range(r0, len(grid)):
                rr = grid[r]
                if len(rr) <= last_col:
                    break
                if not all(rr[c][1] == r0 and rr[c][0].strip() for c in sig_cols):
                    break
                own = _own_cells(r, rr, sig_cols)
                merged_own = any(
                    m for i, (_t, o, m) in enumerate(rr)
                    if o == r and i not in sig_cols
                )
                if merged_own and _row_kind(own) == "filled":
                    break  # 合并格汇总行：数据块到此为止
                block.append((r, rr))
            if len(block) >= 2:
                yield sig_cols, block
            break


def _own_cells(row_idx: int, grid_row: list[tuple[str, int, bool]], sig_cols) -> list[str]:
    """本行**新填写**的内容（排除签名列与上方 rowspan 的延续格）。"""
    return [
        t for i, (t, o, _m) in enumerate(grid_row)
        if o == row_idx and i not in sig_cols and t.strip()
    ]


def _row_kind(own: list[str]) -> str:
    """blank=整行空白（或只剩行号）；closing=仅日期+短 OCR 噪声；filled=数据行。

    closing 的判据：去掉完整日期后，剩余 token 都 ≤3 字（实测噪声形态
    「1V 5 143」「n 4」）。有长 token（真实读数/文字）⇒ 仍是数据行。
    """
    if not own or (len(own) == 1 and re.fullmatch(r"\d{1,3}", own[0].strip())):
        return "blank"
    joined = " ".join(own)
    if _DATE_FULL_RE.search(joined):
        rest = _DATE_FULL_RE.sub(" ", joined).split()
        if all(len(tok) <= 3 for tok in rest):
            return "closing"
    return "filled"


def check_sig_covered_blank_rows(f: dict, raw_html: str | None) -> str | None:
    """「空白数据行」断言，被**签名栏跨行覆盖 + 末尾位置**反证 ⇒ 抑制。

    实测 p22：数据表末尾 3 个空白行 + 1 个只含日期/噪声的收尾行，操作者/
    复核者签名格 rowspan=8 一次覆盖全部 —— 签名覆盖整段数据行，空白行是
    未用模板行。既有 ``check_trailing_blank_rows`` 把收尾行当"最后有内容
    的行"而失效；这里用来源行号网格排除延续格，只看本行新填内容。
    块中段出现空白行、或无签名 rowspan 覆盖 ⇒ 保留（fail-open）。
    """
    from core.blank_column import _TABLE_RE

    if not isinstance(f, dict) or str(f.get("source") or "") not in LLM_SOURCES:
        return None
    if not _BLANK_ROW_CLAIM_RE.search(_finding_text(f)):
        return None
    for table in _TABLE_RE.findall(str(raw_html or "")):
        for sig_cols, block in _sig_blocks(_span_grid(table)):
            kinds = [_row_kind(_own_cells(r, row, sig_cols)) for r, row in block]
            n_blank = kinds.count("blank")
            if n_blank < 2 or "filled" not in kinds:
                continue
            last_filled = max(i for i, k in enumerate(kinds) if k == "filled")
            if all(k == "filled" for k in kinds[:last_filled + 1]):
                return (
                    f"该表末尾 {n_blank} 行空白均在最后一条数据行之后，且全部被"
                    f"签名栏跨行覆盖（一次签署覆盖整段数据行）—— 印刷表单固定行数"
                    f"的未用行 ⇒ 不构成记录不完整"
                )
    return None


def check_tail_date_claim(f: dict, raw_html: str | None) -> str | None:
    """「末尾日期可疑/误置」断言，被页头生产日期 + 收尾行形态反证 ⇒ 抑制。

    实测 p17：表末行除噪声外只有 2025.01.21 = 页头生产日期，且该行被签名
    rowspan 覆盖 —— 它是收尾签署日期，不是误置的数据行。三重机器证据
    （收尾行形态 + 与页头一致 + 签名覆盖）缺一不可；日期 ≠ 页头生产日期
    ⇒ 保留（fail-open）。
    """
    from core.blank_column import _TABLE_RE

    if not isinstance(f, dict) or str(f.get("source") or "") not in LLM_SOURCES:
        return None
    if str(f.get("type") or "") != "suspicious_date":
        return None
    text = _finding_text(f)
    if not re.search(r"末尾|最后|数据行之后|数据行后", text):
        return None
    cited = {tuple(int(x) for x in m.groups()) for m in _DATE_TRIPLE_RE.finditer(text)}
    if not cited:
        return None
    raw = str(raw_html or "")
    hm = _PROD_DATE_RE.search(raw)
    if not hm:
        return None
    prod = tuple(int(x) for x in hm.groups())
    if prod not in cited:
        return None
    for table in _TABLE_RE.findall(raw):
        for sig_cols, block in _sig_blocks(_span_grid(table)):
            r, row = block[-1]
            own = _own_cells(r, row, sig_cols)
            if not own or _row_kind(own) != "closing":
                continue
            tail_dates = {
                tuple(int(x) for x in m.groups())
                for m in _DATE_TRIPLE_RE.finditer(" ".join(own))
            }
            if prod in tail_dates:
                return (
                    f"末尾行日期 {prod[0]:04d}.{prod[1]:02d}.{prod[2]:02d} 与页头生产日期一致，"
                    f"该行除 OCR 噪声外无其它数据且被签名栏跨行覆盖 —— 属收尾签署日期，"
                    f"不是误置数据 ⇒ 不构成异常"
                )
    return None


#: 描述里引号内的字段标签（'…' / 「…」）。
_QUOTED_LABEL_RE = re.compile(r"['‘「『]([^'’」』\n]{2,20})['’」』]")
_CN_NAME_RE = re.compile(r"[一-龥]{2,4}")


def check_label_row_filled_claim(f: dict, raw_html: str | None) -> str | None:
    """「需确认 XX 栏是否完整」断言，被标签行签名日期齐全反证 ⇒ 抑制。

    实测 p36：描述自认"存在签名和日期…日期格式正常"，却仍要求确认完整性；
    原表「车间负责人审核/日期：」行三格为 标签|姓名|日期，签名与日期均已
    填写。只认"标签行同时有姓名格与日期格"的机器事实；标签行缺任一 ⇒
    保留（fail-open）。
    """
    from core.blank_column import _CELL_RE, _ROW_RE, _TABLE_RE, _cell_text

    if not isinstance(f, dict) or str(f.get("source") or "") not in LLM_SOURCES:
        return None
    if str(f.get("type") or "") != "completeness":
        return None
    labels = [
        lb.strip().rstrip("：:").strip()
        for lb in _QUOTED_LABEL_RE.findall(_finding_text(f))
    ]
    labels = [lb for lb in labels if len(lb) >= 4]
    if not labels:
        return None
    for table in _TABLE_RE.findall(str(raw_html or "")):
        for tr in _ROW_RE.findall(table):
            texts = [_cell_text(c[2]).strip() for c in _CELL_RE.findall(tr)]
            for lb in labels:
                if not any(t.rstrip("：:").strip() == lb for t in texts):
                    continue
                others = [t for t in texts if t.rstrip("：:").strip() != lb]
                date_cell = next((t for t in others if _DATE_FULL_RE.search(t)), None)
                name_cell = next((t for t in others if _CN_NAME_RE.fullmatch(t)), None)
                if date_cell and name_cell:
                    return (
                        f"原表「{lb}」同行已填写签名「{name_cell}」与日期"
                        f"「{date_cell}」，签名与日期均已填写 ⇒ 「是否完整」的疑虑"
                        f"无缺失事实支撑"
                    )
    return None


# ═══════════════════════════════════════════════════════════════════════
# B12-7：子批后缀 / 跨文书类型 —— 「同主批号的 -NN」不是混批
# ═══════════════════════════════════════════════════════════════════════

#: 描述里出现的批号样 token（含 OCR 噪声字符 `·`/`^`/`*`，`-` 留给子批后缀）。
_BATCH_TOKEN_RE = re.compile(r"[0-9A-Za-z][0-9A-Za-z\-·^*/°]{5,}")
#: 「比较了两个页面」的写法（用于判跨 record_type）。
_PAGE_REF_RE = re.compile(r"第\s*(\d{1,3})\s*页")
#: 模型**自认**同一批号的措辞（B12-7）。
_SELF_SAME_BATCH_RE = re.compile(
    r"合理子批|同一子批|同一主批号|主批号相同|实质相同|实质一致|仅.{0,6}格式"
)
#: 与上面相反的反证 —— 出现即**不**抑制（防止"同一批号？不，是不同批号"）。
_DENY_SAME_BATCH_RE = re.compile(
    r"不同批号|并非同一|不是同一|确实是不同|混批属实|两个批号"
)


def check_batch_subbatch_claim(
    f: dict, structured_by_page: dict | None = None,
) -> str | None:
    """LLM 的「批号不一致」断言，若只差子批后缀/书写格式 ⇒ 抑制（B12-7）。

    实测两条 llm_cross 误报：
      · `0c5cfb00` p9：「'9357011N250101-04' 是主批号的合理子批…需确认」
      · `0c5cfb00` p11：「'9357011N·250101-04' 与第9页 '9357011N250101-04'
        实质相同但格式略有差异（多了一个点）…」
    这类文案**自己已经承认**是同一主批号的合理子批 / 只差一个点，属书写与
    OCR 噪声，不是混批。判据用批号归一的**结构关系**（`split("-")[0]` 同一
    主批号本体），不按描述关键词猜。

    另：跨 **record_type**（生产记录 vs 清洗记录）的批号本就允许不同，不做
    一致性比对 —— 描述点名了两个页面且两页 record_type 不同 ⇒ 豁免。
    """
    from core.rules.parsing_batch import (
        _normalize_batch_no,
        batch_keys_compatible,
    )

    if not isinstance(f, dict) or str(f.get("source") or "") not in LLM_SOURCES:
        return None
    if str(f.get("type") or "") != "batch_inconsistency":
        return None
    text = _finding_text(f)

    if isinstance(structured_by_page, dict):
        refs = {int(n) for n in _PAGE_REF_RE.findall(text)}
        rts = set()
        for pno in refs:
            page = structured_by_page.get(pno)
            if isinstance(page, dict):
                rts.add(str(page.get("record_type") or ""))
        if len(refs) >= 2 and len(rts) >= 2:
            return (
                "比较的两个页面属于不同文书类型（record_type 不同），"
                "批号体系本就允许不同 ⇒ 不构成「跨页批号不一致」"
            )

    tokens = [t for t in _BATCH_TOKEN_RE.findall(text)
              if any(ch.isdigit() for ch in t)]
    if not tokens:
        return None
    norms = [n for n in (_normalize_batch_no(t) for t in tokens) if n]
    if not norms:
        return None
    # 同一批号的**书写格式**差异（如多一个 `·`）是 11#5 那类条目 —— 用户裁定
    # 为**正确**（需要确认），故只差格式时**不抑制**；要抑制的是"子批后缀"。
    if len(set(tokens)) >= 2 and len(set(norms)) == 1:
        return None
    bodies = {n.split("-")[0] for n in norms}

    # 跨文书类型豁免（14#5：生产记录 vs 检验报告单，描述里不一定写"第N页"）：
    # 用同页结构化 batch_no 反查各批号出现在哪些 record_type 的页上。
    if isinstance(structured_by_page, dict):
        hit_types = set()
        for page in structured_by_page.values():
            if not isinstance(page, dict):
                continue
            bn = _normalize_batch_no(
                (page.get("page_info") or {}).get("batch_no"))
            if bn and bn.split("-")[0] in bodies:
                hit_types.add(str(page.get("record_type") or ""))
        if len(hit_types) >= 2:
            return (
                "该批号同时出现在不同文书类型（生产/检验/清洗）的页上，"
                "各文书批号体系允许不同 ⇒ 不构成「跨页批号不一致」"
            )

    has_suffix = any(re.search(r"-\d{1,2}$", n) for n in norms)
    self_admitted = bool(_SELF_SAME_BATCH_RE.search(text)) \
        and not _DENY_SAME_BATCH_RE.search(text)
    if len(bodies) == 1 and ((len(set(norms)) >= 2) or (has_suffix and self_admitted)):
        return (
            "描述中的批号归一到同一主批号本体，仅子批/工序后缀（-NN）不同"
            " ⇒ 不是混批"
        )
    ordered = sorted(bodies)
    pairs = [(a, b) for i, a in enumerate(ordered) for b in ordered[i + 1:]]
    if pairs and all(batch_keys_compatible(a, b, allow_edit_distance=False)
                     for a, b in pairs):
        return (
            "描述中的批号彼此结构兼容（同一主批号的不同读法）"
            "⇒ 不构成「跨页批号不一致」"
        )
    return None
