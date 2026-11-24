"""空白模板判定 —— 没有任何执行证据的页面不按"记录缺失"逐条上报。

定位结论（2026-11-24，6 份真实 PDF 端到端实测）
----------------------------------------------
100 页跑完得到 307 条 finding，其中 128 条是"未识别到操作人/复核人/时间/
签名日期"。逐页对照 **PDF 原始渲染图** 与 **PDF 文字层** 后确认：这 6 份文档
是**未填写的空白表单** —— 记录数据列只有印刷的 `时 分`/`L`/`℃` 占位符，
签名列只有印刷的「操作者/复核者」，没有一行手写时间、姓名或勾选。

因此"operator=0 / reviewer=1 / start_time=0"不是抽取缺陷，而是**输入就是空的**。
把它们逐条报成"缺失"，复核员要在同一个事实上确认上百次；把它们整体当成
"记录合规"则是更危险的假阴性。唯一诚实的结论是：**这一页没有可判定的
填写内容（空白模板，或手写内容整体未被 OCR 识别）**，请对照原页。

判据（保守、fail-open）
----------------------
1. **表单页**：结构化里至少一个 step 带非空 ``operation``；
2. **执行证据**（任一条出现即视为"有填写"，本页不判空白）：
   - step 的开始/结束时间含数字；
   - ``signatures[]`` 里有非空姓名；
   - ``checks[]`` 的 ``selected`` 是「是 / 否」（真实勾选，不含"无法识别"）；
   - ``measurements[]`` 的 ``actual`` 含数字；
   - OCR 原文里出现 ``HH:MM`` 或「X时X分」形式的时间。
3. **文档级**：无执行证据的表单页 ≥ ``min_pages`` 且占比 ≥ ``min_ratio``
   ⇒ 整份折叠为 1 条文档级提示（``scope=document``、``readability``），
   被折叠的逐页「缺失」结论从主清单移除。

只处理 ``completeness`` 类型里**断言"没填/没识别"**的条目；批号不一致、
参数超差等实质性结论原样保留（``is_absence_claim`` 明确排除"不完整"）。
折叠不删信息：摘要的 ``aggregate_meta`` 保留页清单与成员原文。
"""
from __future__ import annotations

import re

from core.finding_noise import _aggregate_meta, _PAGE_SAMPLE

#: 原文里"看起来像填写过的时间"。`时 分` 之间没有数字 ⇒ 不匹配。
_RAW_TIME_RE = re.compile(r"\d{1,2}\s*[:：]\s*\d{1,2}|\d{1,2}\s*时\s*\d{1,2}\s*分")

#: 「缺失/未填」措辞（用于折叠 absence 类结论）。
#: **故意不含「不完整」**：`批号不完整`、`单位不完整` 是内容本身的缺陷，
#: 不会因为整页没填写就消失，折叠它等于漏报。
_ABSENCE_WORDS: tuple[str, ...] = (
    "未填写", "未填", "未识别", "未识别到", "未勾选", "未确认", "未签",
    "未记录", "未提供", "未注明", "留空", "空白", "为空", "缺失", "缺少",
    "无签名", "没有填写", "没填",
)

#: 文档级判定的下限：3 页起才谈"整份都是空白模板"。
MIN_PAGES = 3
MIN_RATIO = 0.6


def _has_digit(value: object) -> bool:
    return bool(re.search(r"\d", str(value or "")))


def _steps(structured: dict | None) -> list[dict]:
    raw = (structured or {}).get("steps")
    return [s for s in (raw or []) if isinstance(s, dict)]


def page_has_steps(structured: dict | None) -> bool:
    """该页是否有带操作描述的表单行（封面/目录页不算）。"""
    return any(str(s.get("operation") or "").strip() for s in _steps(structured))


def page_has_execution_evidence(
    structured: dict | None, raw_html: str | None,
) -> bool:
    """该页是否出现过**任一**执行证据（时间/姓名/勾选/读数）。"""
    for step in _steps(structured):
        if _has_digit(step.get("start_time")) or _has_digit(step.get("end_time")):
            return True
        for sig in step.get("signatures") or []:
            if isinstance(sig, dict) and str(sig.get("name") or "").strip():
                return True
        for chk in step.get("checks") or []:
            selected = str((chk or {}).get("selected") or "").strip() if isinstance(chk, dict) else ""
            if selected in ("是", "否"):
                return True
        for meas in step.get("measurements") or []:
            if not isinstance(meas, dict):
                continue
            for col in (meas.get("values") or {}).values():
                if isinstance(col, dict) and _has_digit(col.get("actual")):
                    return True
    return bool(_RAW_TIME_RE.search(str(raw_html or "")))


def is_unfilled_page(structured: dict | None, raw_html: str | None) -> bool:
    """表单页 + 没有任何执行证据 ⇒ 本页不可判定填写状态。"""
    return page_has_steps(structured) and not page_has_execution_evidence(
        structured, raw_html
    )


def unfilled_pages(
    structured_by_page: dict | None, raw_by_page: dict | None,
) -> list[int]:
    """所有"表单页但无执行证据"的页码（升序）。"""
    structured_by_page = structured_by_page or {}
    raw_by_page = raw_by_page or {}
    return sorted(
        int(page) for page, structured in structured_by_page.items()
        if is_unfilled_page(structured, raw_by_page.get(page))
    )


def content_pages(structured_by_page: dict | None) -> list[int]:
    """所有"表单页"的页码（无论是否填写）。"""
    return sorted(
        int(page) for page, structured in (structured_by_page or {}).items()
        if page_has_steps(structured)
    )


def is_absence_claim(finding: dict) -> bool:
    """是否为"没填 / 没识别到"的 completeness 断言。"""
    if not isinstance(finding, dict):
        return False
    if str(finding.get("type") or "") != "completeness":
        return False
    desc = str(finding.get("description") or "")
    return any(word in desc for word in _ABSENCE_WORDS)


def blank_form_notice(items: list[dict], pages: list[int]) -> dict:
    """整份文档的空白模板提示（文档级、进核对集、不计为记录缺陷）。"""
    sample = "、".join(str(p) for p in pages[:_PAGE_SAMPLE])
    more = f" 等 {len(pages)} 页" if len(pages) > _PAGE_SAMPLE else ""
    return {
        "page": pages[0] if pages else 1,
        "type": "completeness",
        "severity": "info",
        "description": (
            f"全份记录共 {len(items)} 条「未填写/未识别到」提示集中在 "
            f"{len(pages)} 页（第 {sample} 页{more}）。这些页面**没有任何"
            f"可判定的填写内容**（记录数据、签名、时间、勾选均为空），"
            f"可能是空白模板，或手写内容整体未被 OCR 识别 —— "
            f"**无法据此判定记录缺失**。请对照 PDF 原页确认；"
            f"逐页明细见附加信息。"
        ),
        "ocr_text": (
            f"aggregated scope=document family=blank_form "
            f"count={len(items)} pages={pages}"
        ),
        "operator": "",
        "source": "rule",
        # 不可判 ⇒ 进「需人工核对」集合，绝不回流主清单。
        "evidence_strength": "unreadable",
        "aggregated": True,
        "page_list": pages,
        "aggregate_meta": _aggregate_meta(
            "blank_form", items, pages, len(items),
            scope="document", readability=True,
        ),
    }


def reduce_blank_form_noise(
    findings: list[dict],
    *,
    structured_by_page: dict | None,
    raw_by_page: dict | None,
    min_pages: int = MIN_PAGES,
    min_ratio: float = MIN_RATIO,
) -> tuple[list[dict], dict]:
    """整份文档无执行证据 ⇒ 折叠其逐页"缺失"结论为一条文档级提示。

    Returns ``(kept, report)``；report 含 ``unfilled_pages`` / ``content_pages``
    / ``folded`` / ``notice``（未达门槛时为空）。
    """
    pages = unfilled_pages(structured_by_page, raw_by_page)
    content = content_pages(structured_by_page)
    report = {
        "unfilled_pages": pages,
        "content_pages": content,
        "folded": 0,
        "notice": None,
    }
    if len(pages) < min_pages:
        return list(findings), report
    if content and len(pages) / len(content) < min_ratio:
        return list(findings), report

    page_set = set(pages)
    kept: list[dict] = []
    folded: list[dict] = []
    for f in findings:
        if isinstance(f, dict) and f.get("page") in page_set \
                and is_absence_claim(f):
            folded.append(f)
            continue
        kept.append(f)
    if not folded:
        return list(findings), report

    notice = blank_form_notice(folded, pages)
    kept.append(notice)
    report["folded"] = len(folded)
    report["notice"] = notice
    return kept, report
