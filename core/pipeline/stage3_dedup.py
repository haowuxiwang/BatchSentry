"""Stage 3 跨源去重判据（纯函数，无 IO / 无 DB）。

从 `core.pipeline.stage3` 拆出（TODO 0-86）：这些判据只依赖 finding dict 与
已收集的覆盖集合，不触碰数据库、不发 LLM、不改状态机。`stage3` 主流程与
`stage3_persisted` 的库上清理共用同一份口径（尤其 `_DATE_DEDUP_TYPES` 与
`_date_claim_literals`），故放这里作为单一来源。
"""
from __future__ import annotations

import re

#: 同一族内的类型视为同一类缺陷（**只用于跨源去重**，不改变落库 type）：
#: 实测（试用批记录 p3）同一处"签名姓名不一致"被页级 LLM 标成
#: `signature_time_anomaly`、跨页 LLM 标成 `signature_mismatch` ⇒ 纯按 type
#: 去重会漏掉这一对重复。
_TYPE_FAMILY: dict[str, str] = {
    "signature_mismatch": "signature",
    "signature_time_anomaly": "signature",
}

#: 允许被跨源去重抑制的来源。`user_rule` **豁免**：用户显式规则与规则层撞
#: (page, type) 是正常共存，不是重复。
_DEDUP_SOURCES = ("llm_cross", "llm_fallback")


#: R132 / TODO 0-75：**同一日期字面量**上的日期类主张（跨源/同源去重）。
#:
#: 实测（试用批记录 p8）：页级 LLM 报 `signature_time_anomaly`（"复核人签名
#: 日期 2015.6.03 早于生产日期 2026.06.30"），跨页 LLM 又把同一个 2015.6.03
#: 说成 `suspicious_date`（"年份早于 2000……篡改嫌疑"）。两条的**证据字面量
#: 完全相同**（那个 2015 是 OCR 把 2025 读错），只是标签不同 ⇒ 复核页看到
#: 两张卡片指向同一处、其中一张还升级成指控。
#:
#: 判据刻意只认**字面量集合相交**，不认"日期类"泛化。而且**只限两类**：
#: ``suspicious_date`` 与 ``signature_time_anomaly`` —— 它们是"同一处签名日期
#: 读数异常"的两种说法（实测 p8 正是如此）。**排除** ``year_contradiction`` /
#: ``time_reversal``：它们断言的是**关系**（两个审批年份不一致 / 结束早于开始），
#: 即使文案里出现了同一个字面量也是另一件事。反例实测（51 页 p2）：
#: #5 suspicious_date 与 #7 year_contradiction 共享 2025.01.30 的 OCR 文本，
#: 但 #7 讲的是 review 事件年份不一致 —— 按字面量合并会**漏报**。
_DATE_DEDUP_TYPES = frozenset({"suspicious_date", "signature_time_anomaly"})
_DATE_LITERAL_RE = re.compile(
    r"(\d{4})\s*[.\-/年]\s*(\d{1,2})(?:\s*[.\-/月]\s*(\d{1,2})\s*日?)?"
)
#: 规则层聚合行 `ocr_text` 里的页清单（`aggregated kind=… pages=[2, 16]`）。
_AGG_PAGES_RE = re.compile(r"pages=\[([0-9,\s]*)\]")


def _date_claim_literals(f: dict) -> set[str]:
    """finding 文案里出现的日期字面量（去空白归一，如 ``2015.6.03``）。"""
    text = f"{f.get('description') or ''} {f.get('ocr_text') or ''}"
    return {re.sub(r"\s+", "", m.group(0)) for m in _DATE_LITERAL_RE.finditer(text)}


def _same_literal_covered_by(
    f: dict,
    ftype: str,
    src: str,
    covered: dict[tuple[int, str], str],
) -> str | None:
    """同页 + **同一日期字面量**已被其他 LLM 条目报告 ⇒ 返回覆盖者。

    ``covered`` 由 ``(page, literal) -> "llm_page"/"llm_cross"`` 组成。
    只对 :data:`_DEDUP_SOURCES` 与 :data:`_DATE_DEDUP_TYPES` 生效；
    规则层的日期条目走 :func:`_overlap_covered_by` 的精确类型判据，不在此处。
    """
    # 规则层/用户规则的日期条目**豁免**：规则层用精确类型判据
    # （`_overlap_covered_by`）。若在这里按字面量吞规则发现，等于让一条
    # LLM 误读（2015 实为 2025）去删掉确定性判据 —— 方向反了。
    if src not in _DEDUP_SOURCES or ftype not in _DATE_DEDUP_TYPES:
        return None
    for lit in _date_claim_literals(f):
        owner = covered.get((f["page"], lit))
        if owner:
            return f"{owner}_same_literal"
    return None


def _overlap_covered_by(
    page: int,
    ftype: str,
    src: str,
    rule_covered: set[tuple],
    llm_page_covered: set[tuple],
) -> str | None:
    """跨源去重：返回覆盖者（``"rule"`` / ``"llm_page"``），不重复则 ``None``。

    ⚠️ **两侧口径刻意不对称**（R95/A9，护栏
    `tests/unit/test_r95_manual_labels.py::TestCrossSourceDedup`）：

    - `rule_covered` 用**精确类型**。规则层是权威版本，一旦允许"同族"覆盖，
      一条「签名日期倒置」的规则发现就会**静默吞掉** LLM 独立观察到的
      「签名人姓名不符」—— 那是两个不同缺陷，属于**漏报**，比噪声严重。
    - `llm_page_covered` 套族。两者是同一个生成器对同一页证据的两次表述，
      只是类型标签不同（实测 p3），合并才对。
    """
    if src not in _DEDUP_SOURCES:
        return None
    if (page, ftype) in rule_covered:
        return "rule"
    if (page, _TYPE_FAMILY.get(ftype, ftype)) in llm_page_covered:
        return "llm_page"
    return None


def _unreadable_signature_pages(findings: list[dict]) -> set[int]:
    """规则层判定「整页签名辨认不可靠」的页码集合（R104 / P1-4）。

    ⚠️ **刻意不调用 `normalize_finding_type`**：`test_type_sync.py` 的
    「归一某集合 ⇒ 该集合必须先富集」护栏会把**任何**对 `findings` 的归一
    当成"改写了集合"，而本函数只读不写。更本质的理由是：这个类型是
    **规则层自己写死的规范值**（`rule_gmp._check_self_review` 里就是字面量），
    不存在需要归一的自由枚举 ⇒ 一次大小写无关的比较足够，不需要归一。
    """
    return {
        f["page"] for f in findings
        if isinstance(f, dict)
        and f.get("source") == "rule"
        and str(f.get("type") or "").strip().lower() == "signature_unreadable"
    }


def _is_unfounded_self_review(
    page: int, ftype: str, src: str, unreadable_pages: set[int],
) -> bool:
    """LLM 的"同一人复核"断言是否**建立在规则层已判为不可靠的读数上**。

    只拦 `self_review`：别的类型不依赖"两个名字读得准"这个前提。
    来源限制与跨源去重同一份（`_DEDUP_SOURCES`）—— 规则层与 `user_rule`
    的产出是判据来源，不复核。
    """
    return (
        src in _DEDUP_SOURCES
        and ftype == "self_review"
        and page in unreadable_pages
    )
