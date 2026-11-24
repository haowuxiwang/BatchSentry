"""可读性提示分族（unreadable ≠ missing）—— 把"系统看不清"折叠成几条。

背景（51 页真实轮次）
--------------------
证据不足（`evidence_strength='unreadable'`）的条目已经由
`core.finding_quality.split_manual_check` 分流到「需人工核对」区，不再冒充
记录缺陷。但它们仍是**逐条**入队：实测核对集 27 条里，勾选不可读约 15、
「只识别到日期、没有姓名」约 10、`signature_unreadable` 3 条 —— 复核员要
在同一类"我没看清"上点 27 次。

治理：同族的可读性提示按**整份文档**折叠为 1 条摘要，成员明细（页号 +
原文）保留在 `aggregate_meta` 里（折叠 ≠ 删除）。摘要本身仍带
`evidence_strength='unreadable'` ⇒ 继续留在核对集，绝不回流主清单。

只收三类家族
------------
- `checkbox_unreadable`：勾选/手绘标记无法判读（`rule_doc` 勾选检查）；
- `date_without_signature`：「签名栏只识别到日期、没有姓名」——
  TODO 0-63 已登记的 OCR 系统性缺口（`signature_pairing`）；
- `signature_unreadable`：签名笔迹辨认不可靠（`rule_gmp` R98/CR-4）。

其余 unreadable 条目（参数读数、时间锚点……）**不聚合** —— 它们的证据点
逐条不同，折叠会掩盖需要单独核对的读数。

判据优先读**结构化字段**（`ocr_text` 里的机器标记 / `type`），描述文本只作
兜底；同一句话改标点不应改变分族结果（与 `finding_quality` 同一原则）。
"""
from __future__ import annotations

from core.finding_noise import _aggregate_meta, _PAGE_SAMPLE
from core.finding_quality import normalize_finding_type

FAMILY_CHECKBOX = "checkbox_unreadable"
FAMILY_DATE_WITHOUT_SIGNATURE = "date_without_signature"
FAMILY_SIGNATURE = "signature_unreadable"

#: 家族的显示名（只用于摘要文案）。
FAMILY_LABEL = {
    FAMILY_CHECKBOX: "勾选/手绘标记无法判读",
    FAMILY_DATE_WITHOUT_SIGNATURE: "签名栏只识别到日期、未识别到姓名",
    FAMILY_SIGNATURE: "签名笔迹无法辨认",
}

#: 低于此条数不聚合 —— 2 条同类提示还不构成噪声。
MIN_GROUP = 3


def _strength(finding: dict) -> str:
    return str(finding.get("evidence_strength") or "").strip().lower()


def readability_family(finding: dict) -> str | None:
    """该条属于哪个可读性家族；None = 不参与聚合（原样保留）。"""
    if not isinstance(finding, dict) or finding.get("aggregated"):
        return None
    # `signature_unreadable` 的类型语义本身就是"辨认不可靠"，与写入期
    # strength 字段无关（历史数据该列可能为空）—— 先按类型判，再要求 unreadable。
    ftype = normalize_finding_type(finding.get("type"))
    if ftype == FAMILY_SIGNATURE:
        return FAMILY_SIGNATURE
    if _strength(finding) != "unreadable":
        return None
    marker = str(finding.get("ocr_text") or "")
    desc = str(finding.get("description") or "")
    if "date_only=" in marker or "只识别到日期" in desc:
        return FAMILY_DATE_WITHOUT_SIGNATURE
    if "selected=无法识别" in marker or ("勾选" in desc and (
            "无法识别" in desc or "不一致" in desc)):
        return FAMILY_CHECKBOX
    # 参数读数、时间锚点等：逐条证据不同，不聚合。
    return None


def _summary_type(items: list[dict]) -> str:
    """摘要沿用组内**最多见**的规范类型（确定性：并列取字典序最小）。"""
    counts: dict[str, int] = {}
    for f in items:
        t = normalize_finding_type(f.get("type"))
        counts[t] = counts.get(t, 0) + 1
    return min(counts, key=lambda t: (-counts[t], t))


def _summary(family: str, items: list[dict]) -> dict:
    pages = sorted({p for f in items if (p := f.get("page")) is not None})
    label = FAMILY_LABEL.get(family, family)
    sample = "、".join(str(p) for p in pages[:_PAGE_SAMPLE])
    more = f" 等 {len(pages)} 页" if len(pages) > _PAGE_SAMPLE else ""
    return {
        "page": pages[0] if pages else 1,
        "type": _summary_type(items),
        "severity": "info",
        "description": (
            f"全份记录共 {len(items)} 处可读性提示：{label}"
            f"（涉及 {len(pages)} 页：第 {sample} 页{more}）。"
            f"系统未能确认这些栏位的真实填写状态（手写/手绘 OCR 易漏识别），"
            f"**不代表记录缺失或不合规**；请对照 PDF 原页确认。"
            f"已聚合为一条，逐条证据见附加信息。"
        ),
        "ocr_text": (
            f"aggregated scope=readability family={family} "
            f"count={len(items)} pages={pages}"
        ),
        "operator": "",
        "source": "rule",
        # 继续留在核对集（unreadable），绝不因为聚合而回流主清单。
        "evidence_strength": "unreadable",
        "aggregated": True,
        "page_list": pages,
        "aggregate_meta": _aggregate_meta(
            family, items, pages, len(items),
            scope="document", readability=True,
        ),
    }


def reduce_readability_noise(
    findings: list[dict],
    *,
    min_group: int = MIN_GROUP,
) -> tuple[list[dict], dict]:
    """把同族可读性提示折叠为文档级摘要（不删信息、不改分流）。

    Returns:
        (kept, report)。report 的 ``aggregated`` 给出每族的条数与页清单。
    """
    kept: list[dict] = []
    groups: dict[str, list[dict]] = {}
    for f in findings:
        family = readability_family(f)
        if family is None:
            kept.append(f)
        else:
            groups.setdefault(family, []).append(f)

    aggregated: dict[str, dict] = {}
    for family in sorted(groups):
        items = groups[family]
        if len(items) < max(2, min_group):
            kept.extend(items)
            continue
        summary = _summary(family, items)
        kept.append(summary)
        aggregated[family] = {
            "count": len(items),
            "pages": summary["page_list"],
        }

    return kept, {
        "aggregated": aggregated,
        "aggregated_total": sum(v["count"] for v in aggregated.values()),
        "kept": len(kept),
    }
