"""日期先后断言的自证校验 —— "断言早于/晚于，但数字方向相反" 不是缺陷。

背景（真实 51 页轮次）
--------------------
第 2 页一条 `doc_version` finding 写着：

    记录发放人签字日期（2020.01.17）早于批量生产记录的生产日期（2015.01.20）

2020 不早于 2015 —— 断言被它自己引用的两个日期**证伪**。这类文案不是
"判据算错"，而是 LLM 把两个日期读进来之后自由组织了一句比较语，方向写反。
复核员按这句话去原页核对，会找不到任何对应的问题。

既有 L3（`core.rules.llm_finding_guard`）只重算 `suspicious_date` /
`signature_time_anomaly` / `time_reversal` 等**有结构化数据**的类型；
`doc_version`、`batch_inconsistency` 这类自由文案没有重算入口，于是漏网。

治理边界
--------
只处理**同一句内、两个可解析日期、一个明确的先后词**的情形。任何一项
不成立就返回 None（保守：宁可漏判，不改写看不清的文案）。矛盾的整句被
删除 —— 因为"结论句"本身无效，保留半句会让读者以为系统确认了某个方向。

调用方 `apply_review` 把理由追加进 `guard_reason`（不拼进正文）；
整条文案只剩矛盾句时，条目转入抑制台账（抑制 ≠ 静默删除）。
"""
from __future__ import annotations

import re

_DATE_RE = re.compile(
    r"(?<!\d)((?:19|20)\d{2})\s*[.\-/年]\s*(\d{1,2})\s*[.\-/月]\s*(\d{1,2})\s*日?"
)
#: 先后词。`不早于 / 不晚于` 单独成组，供方向校验时取反。
_REL_RE = re.compile(r"(不)?(早于|晚于|先于|迟于)")

_EARLY_WORDS = frozenset({"早于", "先于"})


def _parse_date(match: re.Match) -> tuple[int, int, int] | None:
    y, mo, d = int(match.group(1)), int(match.group(2)), int(match.group(3))
    if not (1 <= mo <= 12 and 1 <= d <= 31):
        return None
    return (y, mo, d)


def _fmt(d: tuple[int, int, int]) -> str:
    return f"{d[0]:04d}.{d[1]:02d}.{d[2]:02d}"


def _sentence_contradiction(sentence: str) -> str | None:
    """同一句内的首个矛盾断言；None = 无矛盾或不可判。"""
    dates: list[tuple[int, int, tuple[int, int, int]]] = []
    for m in _DATE_RE.finditer(sentence):
        parsed = _parse_date(m)
        if parsed is not None:
            dates.append((m.start(), m.end(), parsed))
    if len(dates) < 2:
        return None

    for rel in _REL_RE.finditer(sentence):
        negated = rel.group(1) is not None
        word = rel.group(2)
        before = [d for d in dates if d[1] <= rel.start()]
        after = [d for d in dates if d[0] >= rel.end()]
        if not before or not after:
            continue
        a = before[-1][2]
        b = after[0][2]
        declares_early = word in _EARLY_WORDS
        if a == b:
            # 相同日期断言"早于/晚于"必错（方向无从成立）；
            # "不早于/不晚于"在等号处成立，不是矛盾。
            if negated:
                continue
            return f"「{_fmt(a)} {rel.group(0)} {_fmt(b)}」两侧日期相同，方向不成立"
        actual_early = a < b
        ok = (actual_early == declares_early) if not negated else (actual_early != declares_early)
        if ok:
            continue
        should = "早于" if actual_early else "晚于"
        return (
            f"断言「{_fmt(a)} {rel.group(0)} {_fmt(b)}」与日期数值矛盾"
            f"（按数字应为「{_fmt(a)} {should} {_fmt(b)}」）"
        )
    return None


def strip_contradictory_date_claims(text: str) -> tuple[str, list[str]]:
    """删除包含矛盾日期断言的整句。

    Returns:
        ``(cleaned, reasons)``。``reasons`` 为空表示未发现问题（``cleaned``
        与输入一致）；文案因此被清空时 ``cleaned`` 为 ``""``，调用方应把该
        条目转入抑制台账而不是入库一张空卡片。
    """
    if not text:
        return text, []
    parts = re.split(r"([。；;])", text)
    kept: list[str] = []
    reasons: list[str] = []
    # 偶数位是句子，奇数位是分隔符（re.split 捕获组）。
    for i in range(0, len(parts), 2):
        sentence = parts[i]
        reason = _sentence_contradiction(sentence)
        if reason is None:
            kept.append(sentence)
            if i + 1 < len(parts):
                kept.append(parts[i + 1])
        else:
            reasons.append(reason)
    cleaned = "".join(kept).strip()
    return cleaned, reasons
