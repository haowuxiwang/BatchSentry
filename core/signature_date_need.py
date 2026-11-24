"""签名是否需要日期 —— 由**该栏表头文案**决定，不是由"签名就该带日期"的常识决定。

用户 2026-10-26 第 12 条裁定：表头写"签名"⇒ 不要求日期；表头写"签名和日期"
⇒ 两者都要有。这条裁定有实测依据 —— 真实表头只有两种写法，泾渭分明：

    「序号 | 岗位操作指导 | 操作参数 | 记录数据 | 签名」          104 张表
    「步骤 | 执行人签名和日期 | 检查人签名和日期」                 4 + 4 张表

前者签名栏里就是「操作者郑旭 复核者吴伟胜」，没有日期格可填。系统却按
"签名必须带日期"的常识报「所有签名均无日期，无法进行时间逻辑检查」
（`0c5cfb00` p14/p26/p40/p46/p48、`83a0219d` p40/p45/p46、`e50e9a7e` p21 等）
—— **表单没设这一栏，记录方无从填起**。

为什么放在守卫链而不是规则层
----------------------------
规则层拿到的是结构化 `signatures[]`，表头文案在结构化时就丢了。只有守卫链同时
握着 `raw_by_page`（与 `core/blank_column.py` 同一条理由）。

保守原则
--------
"表头只有签名列"是一个**需要正面证据**的结论：必须真的看到一张带签名列表头、
且该行**没有**任何日期字样。看不到表头、或表头里有日期字样 ⇒ 一律弃权（`None`），
**不抑制**。错抑制会把真缺陷（签名缺失、姓名识别不清）洗掉，比漏判严重。
"""
from __future__ import annotations

import re

from core.blank_column import _TABLE_RE, _grid, _looks_like_header

#: 签名类列名。`签批` 在语料里没出现过，列进来是因为它是同族词，
#: 多列只会让判据更保守（更容易判成"有签名列"），不会造成漏识别。
_SIG_WORDS: tuple[str, ...] = ("签名", "签字", "签批")

#: 交接类列名。真实 p5 的放罐通知单表头是「交料者 | 接料者 | 时间」，
#: 没有「签名」二字；LLM 却把交接栏当成签名栏、报「签名栏缺少日期」。
#: 只有当文案自己点名这些列时才启用（见 `unfounded_reason`），不扩大全局词表。
_HANDOVER_WORDS: tuple[str, ...] = ("交料者", "接料者")

#: 日期类表头写法。**不含"时间"** —— 实测「水洗开始时间」这类列是工序时刻，
#: 与签名是否要写日期无关；把它算进来会让判据几乎永不触发（等于没修）。
_DATE_HEADER_RE = re.compile(r"日期|年月日|年\s*月\s*日|日\s*期")

#: 「签名缺日期」类断言的**分句**判据。分句很关键：实测文案常把
#: 「步骤6缺少复核者签名」与「步骤5签名无日期」写在同一段，跨句匹配会把
#: 前者一起吞掉。
_SENTENCE_RE = re.compile(r"[^。；;\n]+")

#: 日期缺失的措辞 —— **必须紧邻**，中间不许隔词。
#:
#: 这条限制是实测撞出来的：放宽成"日期…6 字内…缺失"会误命中两类**真缺陷**：
#:   「已记录操作**时间**但**缺少**操作者签名」（`0c5cfb00` p24/p38/p39 的规则层
#:     条目，说的是签名没签，不是日期没写）
#:   「签名字段…中**姓名缺失**，仅识别出**日期**」（`0c5cfb00` p12，说的是姓名没写）
#: 两类的共同点是"日期/时间"出现在**主语**位置而不是"缺失"的宾语。只有
#: 「缺少日期」「无日期」「日期缺失」这类**宾语形态**才是本判据要的。
_DATE_MISSING_RE = re.compile(
    r"(?:缺失|缺少|未填|未注|没有|无)(?:签名|签字|签批|签署)?(?:日期|时间)"
    r"|(?:日期|时间)[）)]?(?:信息|记录|部分)?(?:缺失|缺少|未填|未注|为空|不全|未记录)"
)

#: **日期之外**的缺陷措辞 —— 出现即说明这一句不止在说日期，不是"纯日期断言"。
#: 宁可多列（fail-safe：多列只会让抑制不发生）。
_OTHER_DEFECT_RE = re.compile(
    r"不完整|不准确|不清|识别不出|识别不清|粘连|姓氏|不符|不一致|矛盾|"
    r"N/?A|为空|空白|未签|漏签|缺失签名|无签名|涂改|划改|错位|异常"
)

#: **LLM 自我否证**的句式（B12-3）—— 该句自己已经排除了这条缺陷。
#:
#: 实测 `e50e9a7e` p6 原话：「…签名栏'吴伟胜'旁无日期，但表头仅为'签名'，
#: **未要求日期**，此条**不视为缺失**。」LLM 自己说"不是缺失"，却仍输出。
#: 旧 `_OTHER_DEFECT_RE` 里的裸「缺失」会把这句的"不视为缺失"当成别的缺陷
#: ⇒ 整条被判非纯日期断言而放行。故本表在**判纯度之前**先把这类分句剥掉。
#:
#: 只认**明确的自我否定**，不认"可能/待确认"——后者仍是要复核的缺陷。
_SELF_REFUTE_RE = re.compile(
    r"(?:表头|栏目|表单|该栏|签名栏|此栏)(?:仅为|只有|只写|只设|只列|只含)\s*"
    r"[「'\"“‘]?(?:签名|签字|签批)[」'\"”’]?"
    r"|(?:未|不)(?:明确)?要求(?:填写)?(?:的|签名)?(?:日期|时间)"
    r"|(?:不|无)(?:需|须)(?:要)?(?:填写)?(?:的|签名)?(?:日期|时间)"
    r"|不(?:视为|构成|属于|算作?|作为)(?:缺失|缺陷|问题|不符)"
    r"|不是(?:缺失|缺陷|问题)"
    r"|(?:没有|未设|无)(?:日期|签名)(?:栏|列|格)"
)


def signature_date_required(
    raw_html: str | None, extra_sig_words: tuple[str, ...] = (),
) -> bool | None:
    """该页是否有"签名必须带日期"的表头。

    Args:
        raw_html: 原始页 HTML。
        extra_sig_words: 由**文案自己点名**的交接类列名（如「交料者/接料者」）。
            只在 `unfounded_reason` 里按文案启用，避免把交接栏全局当成签名栏。

    Returns:
        ``True``  —— 找到「签名和日期」这类表头，或签名列同行另有日期列；
        ``False`` —— 只找到「签名」列，同行无任何日期字样；
        ``None``  —— 看不到签名列表头（弃权，不抑制）。
    """
    words = _SIG_WORDS + tuple(extra_sig_words)
    verdict: bool | None = None
    for table in _TABLE_RE.findall(str(raw_html or "")):
        for row in _grid(table):
            if not _looks_like_header(row):
                continue
            sig_cells = [c for c in row if any(w in c for w in words)]
            if not sig_cells:
                continue
            # ① 同一格写「签名和日期」/「签名/日期」
            if any(_DATE_HEADER_RE.search(c) for c in sig_cells):
                return True
            # ② 签名列同行另有独立日期列
            if any(_DATE_HEADER_RE.search(c) for c in row if c not in sig_cells):
                return True
            verdict = False
    return verdict


def claims_missing_signature_date(description: str | None) -> bool:
    """文案是否在断言"签名缺日期"（分句判定，日期断言与其他缺陷分开看）。"""
    for sentence in _SENTENCE_RE.findall(str(description or "")):
        if not any(w in sentence for w in _SIG_WORDS):
            continue
        if _DATE_MISSING_RE.search(sentence):
            return True
    return False


def is_pure_date_claim(description: str | None) -> bool:
    """文案的**全部**缺陷断言是否只是"签名缺日期"。

    逐分句看（B12-3 起）：
      - 含**自我否证**句式（`_SELF_REFUTE_RE`）的分句 ⇒ 从缺陷证据里**排除**
        （剥掉否定短语后再看有没有别的缺陷，避免"不视为缺失"里的"缺失"反过来
        被当成缺陷）；该分句即使含"无日期"也**不再计入**缺陷证据。
      - 提到签名、既非自我否证、又不匹配"日期缺失" ⇒ **不是**纯日期断言（不抑制）。
      - 含任何日期之外的缺陷措辞 ⇒ **不是**纯日期断言（复合文案里的"签名缺失"
        是另一回事，不能连坐）。

    只要**文本上**存在"签名缺日期"的断言（`_DATE_MISSING_RE`）且没有其它缺陷证据，
    就判为纯日期断言 —— 全部缺陷证据都已被 LLM 自己否证的情形（P6）同样属于
    "不该报"，必须抑制。
    """
    text = str(description or "")
    sentences = [s for s in _SENTENCE_RE.findall(text) if s.strip()]
    if not sentences:
        return False
    saw_date_claim = False
    for sentence in sentences:
        if not any(w in sentence for w in _SIG_WORDS):
            # 与签名无关的分句：只拦"在说别的缺陷"，不拦陈述/背景。
            if _OTHER_DEFECT_RE.search(sentence):
                return False
            continue
        if _SELF_REFUTE_RE.search(sentence):
            stripped = _SELF_REFUTE_RE.sub("", sentence)
            if _OTHER_DEFECT_RE.search(stripped):
                return False
            continue
        if not _DATE_MISSING_RE.search(sentence):
            return False
        if _OTHER_DEFECT_RE.search(sentence):
            return False
        saw_date_claim = True
    if not saw_date_claim:
        # 只有自我否证、没有原始日期断言 ⇒ 文案本就不是"缺日期"断言（交给
        # `claims_missing_signature_date` 判空，这里只是保守返回 False）。
        return any(_DATE_MISSING_RE.search(s) for s in sentences)
    return True


def unfounded_reason(
    description: str | None, raw_html: str | None, source: str | None = None,
) -> str | None:
    """返回抑制理由；不该抑制时返回 ``None``（判据全在这里，调用方只判空）。

    ``source`` 只允许 LLM 三种（``llm_page`` / ``llm_cross`` / ``llm_fallback``）——
    与 R104/R105 同一条边界：**规则层与用户规则的判定不得被系统自己吞掉**。
    规则层是确定性判据，它的"缺签名"是数出来的，不是读出来的。
    """
    if source is not None and not str(source).startswith("llm_"):
        return None
    # 交接类列名只在文案自己点名时才算签名列（真实 p5 的「交料者/接料者」）。
    text = str(description or "")
    extra = tuple(w for w in _HANDOVER_WORDS if w in text)
    if signature_date_required(raw_html, extra) is not False:
        return None  # True = 表头要求日期；None = 看不清 ⇒ 都不抑制
    if not claims_missing_signature_date(description):
        return None
    if not is_pure_date_claim(description):
        return None
    return (
        "该页签名栏表头只写「签名」、同行没有日期栏 ⇒ 表单本就不要求签名带日期，"
        "「所有签名均无日期」不构成记录缺陷（用户 2026-10-26 第 12 条裁定）"
    )
