"""LLM finding 收权复核 —— L3 日期 / 先后判据（TODO 0-86 拆分）。

日期字面量解析、当前日期参照、生产日期前提、声明方向重算、同日自证其伪。
设计背景与 fail-open 口径见主模块 ``core.rules.llm_finding_guard``。
"""
from __future__ import annotations

import re

from core.rules.llm_guard_values import _finding_text
from core.rules.parsing import _interval_after, _parse_time_interval

#: time_reversal 的**倒序语义**词表 —— 只有文案确实在断言"结束早于开始"时，
#: 才用规则层的倒序判据重算。否则（如"时间重复"）是另一类主张，不得借倒序
#: 判据否定它（p22 实测误杀）。
_REVERSAL_TEXT_RE = re.compile(
    r"晚于|迟于|早于|先于|倒序|逆序|颠倒|after|later\s+than|before|earlier\s+than",
    re.IGNORECASE,
)

#: 声明先后关系的词表 → 期望的真值关系（"a <词> b" 断言 a 与 b 的关系）
_ORDER_WORDS = {
    "晚于": "after", "迟于": "after", "after": "after", "later than": "after",
    "早于": "before", "先于": "before", "before": "before", "earlier than": "before",
}
# 日期字面量（支持 2025.01.30 / 2025-01-30 / 2025年01月20日 / 2025.01）
_DATE_LITERAL_RE = re.compile(
    r"(\d{4})\s*[.\-/年]\s*(\d{1,2})(?:\s*[.\-/月]\s*(\d{1,2})\s*日?)?"
)
# 时刻字面量 HH:MM（用于 time_reversal 的文案复核）
_CLOCK_RE = re.compile(r"(\d{1,2})\s*[:时]\s*(\d{1,2})")

#: 比较的**参照物**是否为"当前日期/当前年份" —— 这类比较**本身不构成异常**
#: （过去日期早于现在本是记录常态，B1-4 的根因）。Round 48 起由
#: :func:`_check_current_date_reference` **独占**该语义（Round 46 曾把它放在
#: :func:`_check_declared_order` 里，且只在"方向反"时才抑制 ⇒ 方向**对**的
#: 条目全部漏网，实测 p3/p5/p49/p51 等 17 条）。
#: ⚠️ 刻意**不引入墙钟**：只用文案里出现的词与字面量判定 —— 既避开 B1-7
#: （墙钟基准 ⇒ finding 跨年份不可复现），也避免新增一份必须与规则层同步的
#: 阈值表。**参照物本身就以字面量写在文案里**（LLM 把它当成"今天是……"的依据），
#: 所以compare 两侧都取文案字面量即可，无需知道真实的今天。
_CURRENT_REF_RE = re.compile(
    r"当前日期|当前年份|当前的?日期|当前的?年份|今天|now|current\s+(?:date|year)",
    re.IGNORECASE,
)

#: finding 里**引用「生产日期」**时紧随其后的日期字面量（B1-4 ②：基准值单源）。
#: 允许「生产日期」与日期之间夹少量非数字字符（`生产日期：`/`生产日期为`）。
_CITED_PRODUCTION_DATE_RE = re.compile(
    r"生产日期[^0-9]{0,6}(\d{4})\s*[.\-/年]\s*(\d{1,2})"
    r"(?:\s*[.\-/月]\s*(\d{1,2})\s*日?)?"
)

# ── L3：判据重算 ───────────────────────────────────────────────────────

def _recompute_time_reversal(structured: dict | None) -> bool | None:
    """规则层同源判据：结构化数据里是否真的存在"开始晚于结束"。

    返回**三态**（Round 46 对抗性审查修正 —— 旧版只返 ``bool``，把
    「判不了」与「确无倒序」混为一谈）：

    - ``True``  — 有可解析样本，且其中确有倒序 ⇒ LLM 结论成立（不抑制）；
    - ``False`` — 有可解析样本，且样本**全部**无倒序 ⇒ **强证据**（可抑制）；
    - ``None``  — **一个可解析样本都没有**（structured 缺失，或该页工序的
      start/end 字段全部解析不出）⇒ **判不了**，fail-open。

    ⚠️ 旧版把 ``None`` 的情形归入 ``False``，于是"该页工序时间一个都读不出"
    被当成"判据确凿地无倒序"而**抑制**。实测 p43（4 条）/p46（1 条）文案
    **明写「开始时间晚于结束时间」**、p38 的串位幻觉条目也走同一条路径 ——
    前者是**真倒序被冤枉抑制**，后者虽结论碰巧正确但**机制是蒙对的**。
    """
    if not structured:
        return None
    fb_date = (structured.get("page_info") or {}).get("production_date")
    samples = 0
    for step in structured.get("steps") or []:
        if not isinstance(step, dict):
            continue
        iv_start = _parse_time_interval(step.get("start_time"), fb_date)
        iv_end = _parse_time_interval(step.get("end_time"), fb_date)
        if not (iv_start and iv_end):
            continue          # 该工序读不出 ⇒ 不构成样本（既不计入、也不作反证）
        samples += 1
        if _interval_after(iv_start, iv_end):
            return True
    return False if samples else None


def _parse_date_literal(y: str, mo: str, d: str | None = None) -> tuple[int, int, int] | None:
    """``(年, 月, 日)``；日缺省记 0（只精确到月的比较）。解析失败返回 None。"""
    try:
        return int(y), int(mo), int(d or 0)
    except (TypeError, ValueError):
        return None


def _date_literals_with_pos(text: str) -> list[tuple[int, tuple[int, int, int], str]]:
    """按出现顺序列出 ``(位置, (年,月,日), 原字面量)``。"""
    out: list[tuple[int, tuple[int, int, int], str]] = []
    for m in _DATE_LITERAL_RE.finditer(text):
        v = _parse_date_literal(*m.groups())
        if v is not None:
            out.append((m.start(), v, "".join(x for x in m.groups() if x)))
    return out


def _date_in_pool(cited: tuple[int, int, int], pool: set[tuple[int, int, int]]) -> bool:
    """``cited`` 能否在某池子里找到同粒度或更细的匹配（B1-4 ② 的归一比较）。

    粒度规则（保守，宁可不匹配也不误伤）：
    - 年必须相等；
    - ``cited`` 有月份时，池内条目也必须有同一月份（**不做"仅记住年份"的通配**）；
    - ``cited`` 有日时，池内条目要么同为该日，要么只精确到月（``日=0``）。
    """
    cy, cm, cd = cited
    for ey, em, ed in pool:
        if cy != ey:
            continue
        if cm and em != cm:
            continue
        if cd and ed not in (0, cd):
            continue
        return True
    return False


#: 紧跟在「当前日期/当前年份」**之后**的那个字面量 —— 允许**只到年**
#: （「当前年份 2026」实测形态）。`_DATE_LITERAL_RE` 要求"年+月"，
#: 会把纯年份整个丢掉 ⇒ ① 对 p3/p12/p25/p37 等页失效。
_REF_SIDE_DATE_RE = re.compile(
    r"^\s*[:：为]?\s*(\d{4})"
    r"(?:\s*[.\-/年]\s*(\d{1,2})(?:\s*[.\-/月]\s*(\d{1,2})\s*日?)?)?"
)


def _ref_side_date(text: str, ref: re.Match) -> tuple[int, int, int] | None:
    """解析「当前日期/当前年份」**紧邻**的那个字面量（月/日缺省记 0）。

    ⚠️ **只取紧邻的那一个**：若扫 ref 之后的*全部*字面量，会把
    「…当前日期2026.09.18，**且早于生产日期2015.01.20**」里的 2015.01.20
    也当成"当前日期"，进而把 p3「生产日期 2015.01.20 早于当前年份 2026」
    以"2015-01-20 是当前日期"这种**错误理由**抑制掉（实测踩过）。
    """
    m = _REF_SIDE_DATE_RE.match(text[ref.end():])
    if not m:
        return None
    try:
        return int(m.group(1)), int(m.group(2) or 0), int(m.group(3) or 0)
    except (TypeError, ValueError):
        return None


def _not_after(rec: tuple[int, int, int], cur: tuple[int, int, int]) -> bool:
    """``rec`` **不晚于** ``cur``（粒度不明时保守地返回 True = 视作不晚于）。

    粒度不明（参照物只到年、或记录侧只到年）时无法断言"未来"，按 fail-open
    的原则**不认定为未来**（否则会把「2026 年内的记录 vs 当前年份 2026」
    这种噪声当异常留下）。
    """
    ry, rm, rd = rec
    cy, cm, cd = cur
    if ry != cy:
        return ry < cy
    if cm == 0 or rm == 0 or cd == 0 or rd == 0:
        return True
    if rm != cm:
        return rm < cm
    return rd <= cd


def _check_current_date_reference(f: dict) -> str | None:
    """① B1-4：异常依据是「记录内日期 vs **当前日期/当前年份**」⇒ 判定不成立。

    Round 48 新增（并从 :func:`_check_declared_order` 中**移走**该语义 ——
    该判据只允许一处实现）。

    为什么"方向无关"：Round 46 的旧实现只在**声明方向与事实相反**时才抑制，
    于是方向**恰好对**的条目（「生产日期 2025.01.25 早于当前年份 2026.09.18」
    —— 方向对，但"过去日期早于现在"本来就是记录常态、根本不该报）全部漏网；
    实测 23 条当前日期类条目里只有 1 条被旧实现收掉。补上后收掉 15 条。

    **唯一的例外是未来日期**：若记录内日期**晚于**文案自述的当前日期
    （如「2027.01.17 晚于 当前日期 2026.09.18」），那是**真异常**（未来日期
    被写进记录），必须保留 —— 这是本判据的反向控制，不可省。

    判不了就返回 ``None``（fail-open）：文案里凑不出"当前日期字面量 + 记录内
    日期字面量"两侧时（如「起草人签名年份与当前年份不符」根本没给年份、
    「记录发放年份 > 当前年份+1」语序正相反），无从用字面量证伪，一律不干预。
    """
    text = str(f.get("description") or "")
    ref = _CURRENT_REF_RE.search(text)
    if not ref:
        return None
    cur = _ref_side_date(text, ref)
    if cur is None:
        return None
    before = [x for x in _date_literals_with_pos(text) if x[0] < ref.start()]
    if not before:
        return None
    rec = before[-1][1]
    if not _not_after(rec, cur):
        return None  # 记录内日期晚于自述当前日期 ⇒ 真未来日期，保留（反向控制）
    return (
        f"文案以「当前日期/当前年份」为参照物（记录内日期 {_fmt_date(rec)} "
        f"不晚于自述的 {_fmt_date(cur)}）—— 过去日期早于现在本是记录常态，"
        f"该比较不构成异常（依据是墙钟而非记录内部一致性）"
    )


def _document_current_dates(findings: list) -> set[tuple[int, int, int]]:
    """② B1-4：**文档级单源**地解析出"LLM 自述的当前日期"（一次解析、全页复用）。

    这是 B1-4 ② 要的那个"基准值"：LLM 用它当比较基准（`当前日期/当前年份 XXXXX`）。
    真实 51 页实测显示，**同一个基准被逐页各解一次** ⇒ 7 页把它错当成**生产日期**
    （p8/p10/p19/p39/p41/p45/p46 的 `page_info.production_date == '2026-09-18'`），
    于是同一份文档里 p28 说「生产日期 2026-09-18」、p38 说「生产日期 2025年01月20日」
    ⇒ **同一次运行内自相矛盾**。改成文档级单源后，这种引用可以被一致地否定。

    ⚠️ **只做否定、不做选择**：本函数**不尝试**判定"真正的生产日期"是哪一个
    —— 实测候选里 `2025-01-25`（7 页）比 `2025-01-20`（6 页）还多，而这份 51 页
    记录本身很可能是**多子批复合体**（批号后缀 `-04/-05/-06/-07`），本就没有
    唯一真值。**猜真值**正是 B1-4 要根除的失败模式；可复现且可证伪的产物只有
    "哪些值被证明是当前日期"这一集合。
    """
    pool: set[tuple[int, int, int]] = set()
    for f in findings:
        if not isinstance(f, dict):
            continue
        text = str(f.get("description") or "")
        ref = _CURRENT_REF_RE.search(text)
        if not ref:
            continue
        v = _ref_side_date(text, ref)
        if v is not None:
            pool.add(v)
    return pool


def _check_production_date_premise(
    f: dict,
    structured: dict | None,
    current_dates: set[tuple[int, int, int]],
) -> str | None:
    """② B1-4：finding 的**前提**引用了不成立的生产日期 ⇒ 判定不成立。

    两级证据：

    - **强证据（抑制）**：引用的生产日期恰是文档级自述的**当前日期** ⇒ 把当前
      日期当成了生产日期（p28 / p19 实测：「与生产日期 2026-09-18 矛盾」，
      而当前日期正是 `2026-09-18`）。前提直接被证伪。
    - **弱证据（降级）**：引用的生产日期与该页 `page_info.production_date`
      不一致 ⇒ 页内自抽取就自相矛盾（p28 实测：本页基准 `2025.01.25`，
      却被引用成 `2026-09-18`）。保留给人工（可能是抽取层抖动），只降级。

    返回**抑制理由**；降级理由经 :func:`_check_production_date_mismatch` 另行给出。
    """
    cited = _CITED_PRODUCTION_DATE_RE.search(str(f.get("description") or ""))
    if not cited:
        return None
    v = _parse_date_literal(*cited.groups())
    if v is None or not current_dates:
        return None
    if not _date_in_pool(v, current_dates):
        return None
    return (
        f"文案把「{_fmt_date(v)}」当作生产日期，但该值是本文档中 LLM 自述的"
        f"**当前日期**（跨页单源核对）—— 当前日期不可能是生产日期，前提不成立"
    )


def _check_production_date_mismatch(f: dict, structured: dict | None) -> str | None:
    """② B1-4 弱证据：引用的生产日期与该页抽取出的 `production_date` 不一致。"""
    if not structured:
        return None
    cited = _CITED_PRODUCTION_DATE_RE.search(str(f.get("description") or ""))
    if not cited:
        return None
    v = _parse_date_literal(*cited.groups())
    own = _date_literals_with_pos(str((structured.get("page_info") or {}).get("production_date") or ""))
    if v is None or not own:
        return None
    if _date_in_pool(v, {x[1] for x in own}):
        return None
    return (
        f"文案引用的生产日期「{_fmt_date(v)}」与该页抽取出的生产日期"
        f"「{_fmt_date(own[0][1])}」不一致（页内自相矛盾，疑似抽取抖动），请人工核对"
    )


def _fmt_date(v: tuple[int, int, int]) -> str:
    """把 ``(年,月,日)`` 渲染成 ``YYYY[-MM[-DD]]``（缺省成分不补零占位）。"""
    y, m, d = v
    if not m:
        return f"{y:04d}"
    if not d:
        return f"{y:04d}-{m:02d}"
    return f"{y:04d}-{m:02d}-{d:02d}"


def _check_declared_order(f: dict) -> tuple[str | None, str | None]:
    """L3：文案声明的**先后方向**与日期事实不符。

    返回 ``(抑制理由, 降级理由)``，两档的判据**不同**：

    - 两侧**同一天**却断言倒置 ⇒ **抑制**（R95/A1）：同日不存在先后，
      判定在逻辑上不成立（用户 2026-10-21 手工标注的口径："时间一致没有问题"）。
      旧实现遇到 ``a == b`` 直接放过，正是 A1 那条自相矛盾 critical 的来源。
    - 两侧日期不同、但声明方向与事实相反 ⇒ **降级**（Round 46）：错的只是
      表述，它指出的日期对本身仍需人工核对。

    **Round 46**：旧版把"方向词与事实相反"直接当作"整条 finding 不成立"而抑制，
    实测丢掉了 p38 的「2027.01.17」这条**未来日期**真线索（该页再无条目提及 2027，
    规则层也无兜底）。错的只是 LLM 的**表述**，它指出的日期对本身仍需人工核对
    ⇒ 改为降级并**在理由里纠正方向**。

    **Round 48 划界**：原先本函数还负责"参照物是当前日期 ⇒ 抑制"（按参照物分两档）。
    该语义已**整体移出**到 :func:`_check_current_date_reference` —— 因为旧实现只在
    方向**反**时才抑制，方向对的漏网；而"参照物是墙钟"与"方向反"本是两个独立判据，
    合在一处必然出错。此处现在**只管**"两侧都是记录内日期"的情形。
    """
    text = str(f.get("description") or "")
    m = re.search(
        r"晚于|迟于|早于|先于|after|later\s+than|before|earlier\s+than",
        text, re.IGNORECASE,
    )
    if not m:
        return None, None
    word = re.sub(r"\s+", " ", m.group(0).strip().lower())
    expected = _ORDER_WORDS.get(word)
    if expected is None:
        return None, None
    left = _DATE_LITERAL_RE.findall(text[: m.start()])
    right = _DATE_LITERAL_RE.findall(text[m.end():])
    if not left or not right:
        return None, None
    a = _parse_date_literal(*left[-1])   # 关系词**左侧最近**的日期
    b = _parse_date_literal(*right[0])   # 关系词**右侧最近**的日期
    if a is None or b is None:
        return None, None
    lit_a = "".join(x for x in left[-1] if x)
    lit_b = "".join(x for x in right[0] if x)
    if a == b:
        # R95/A1：两侧**同一天**却断言先后倒置 ⇒ 文案自证其伪，判定不成立。
        # 旧实现遇到 a == b 直接放过（"方向无法判断"），于是
        # 「签名日期（2025.06.03）早于 QA 批准日期（2025.06.03）」这种
        # 自相矛盾的 critical 一路落到复核页。同日不构成倒置 —— 这是用户
        # 2026-10-21 手工标注里明确的口径（"时间一致没有问题"）。
        return (
            f"文案断言「{lit_a} {m.group(0).strip()} {lit_b}」，但两侧是**同一天**"
            f"（{_fmt_date(a)}）：同日不构成先后倒置，该判定不成立"
        ), None
    actual = "after" if a > b else "before"
    if actual == expected:
        return None, None  # 方向自洽 —— 不干预
    if _CURRENT_REF_RE.search(text):
        # 参照物是墙钟 ⇒ 由 _check_current_date_reference 独占处理（此处不重复判定）
        return None, None
    stated = m.group(0).strip()
    corrected = "晚于" if actual == "after" else "早于"
    return None, (
        f"文案声明「{lit_a} {stated} {lit_b}」，但按日期事实 {lit_a} 应为"
        f"「{corrected}」{lit_b} —— 表述方向有误；其所指的两个日期本身请人工核对"
    )

#: 「日期相同」的自述词。`(?<!不)一致` 排除"不一致"（那是反义）。
_SAME_DAY_RE = re.compile(r"相同|均为|同为|同一天|同日|(?<!不)一致")


def _check_same_day_contradiction(f: dict) -> str | None:
    """L3（强证据 · 抑制）：文案**自述日期相同**却又断言先后倒置。

    与 :func:`_check_declared_order` 的分工：后者比较关系词**两侧**的日期；
    本函数处理"关系词两侧只写了一侧日期、而相同性由另一句话给出"的形态 ——
    实测（试用批记录 p2）："检查人（王小雨）与复核人（蒋俊）签名日期均为
    2025.06.03，但复核人签名日期不应早于检查人签名日期"，关系词右边没有
    日期字面量，`_check_declared_order` 取不到 b 就放过了（R95/A3）。

    **只在能反证时抑制**（fail-open）：文案里出现多个**不同**日期、或出现
    时刻字面量（同日不同时刻的先后是另一回事，本函数判不了）⇒ 不干预。
    """
    text = _finding_text(f)
    if not re.search(r"晚于|迟于|早于|先于", text):
        return None
    if not _SAME_DAY_RE.search(text):
        return None
    if _CLOCK_RE.search(text):
        return None  # 有具体时刻 ⇒ 可能是真实的同日先后问题
    dates = {_parse_date_literal(*g) for g in _DATE_LITERAL_RE.findall(text)}
    dates.discard(None)
    if len(dates) != 1:
        return None  # 没有日期 / 多个不同日期 ⇒ 判不了
    d = next(iter(dates))
    assert d is not None
    return (
        f"文案自述日期「{_fmt_date(d)}」相同（或全文只出现这一个日期）"
        f"却断言先后倒置 —— 同一天不构成倒置，该判定不成立"
    )
