"""清洗段专用规则（P2）—— 清洗指令 vs 清洗记录落实比对（R18）。

行业事实
--------
清洗段是**两张表**：``清洗指令``（应做哪些步骤）与 ``清洗记录``（实际做了
哪些步骤）。GMP 要求记录覆盖指令，缺项即为记录不完整。此前本项目完全没有
"指令→记录"的映射，只能靠 LLM 偶尔提一句。

判据（确定性、保守）
--------------------
1. 从 ``cleaning_instruction`` 页的 ``steps[].operation`` 收集**工序名**；
2. 在 ``cleaning_record`` 页的标题与工序名里找对应证据；
3. 指令里的工序在记录段**完全找不到** → warning（``cleaning_record_gap``）。

刻意不做的事
------------
- **不比页数**：目录声明的页数与实际排版会漂移（实测 R29 声明 3 页实为 2、
  R31 声明 1 页实为 2），按页数判会稳定误报。
- **不判"多做"**：记录里出现指令外工序可能是临时增项，需人工核对，
  规则层不猜。
- **不判批次**：清洗批与生产批本来就不同（见 ``core.record_type``）。
- 证据不足即弃权：指令工序 < 2 条、或没有任何清洗记录页 → 不发射。
"""
from __future__ import annotations

import re

from core.record_type import is_cleaning  # noqa: F401  (类型语义单一来源)

#: 非"清洗工序"的操作名（表单元信息/选项区），不参与落实比对。
#: 实测 p37 指令页首个 step 的 operation 是「批信息选项」。
_NON_STAGE_HINTS = ("选项", "批信息", "签名", "备注", "说明", "审核", "附录", "总结")

_PUNCT_RE = re.compile(r"[\s\u3000\-_/·、,，。;；:：()（）]+")


def _norm(text) -> str:
    """工序名归一：去空白与常见标点、转小写（`SP-1 树脂吸附` → `sp1树脂吸附`）。"""
    if not isinstance(text, str):
        return ""
    return _PUNCT_RE.sub("", text).lower()


def _is_stage(op: str) -> bool:
    """是否值得参与比对（排除表单元信息行与过短噪声）。"""
    return len(op) >= 2 and not any(h in op for h in _NON_STAGE_HINTS)


def _instruction_stages(page: dict) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for step in page.get("steps") or []:
        if not isinstance(step, dict):
            continue
        op = _norm(step.get("operation"))
        if op and _is_stage(op) and op not in seen:
            seen.add(op)
            out.append(op)
    return out


def _record_evidence(pages: list[dict]) -> str:
    """清洗记录页的"可覆盖证据"：标题 + 工序名（拼接成可做子串匹配的串）。"""
    parts: list[str] = []
    for page in pages:
        parts.append(_norm((page.get("page_info") or {}).get("title")))
        for step in page.get("steps") or []:
            if isinstance(step, dict):
                parts.append(_norm(step.get("operation")))
    return "".join(parts)


def _check_cleaning_record_gap(pages: list[dict]) -> list[dict]:
    """R18：清洗指令里的工序在清洗记录段完全找不到 → ``cleaning_record_gap``。"""
    instructions = [
        p for p in pages
        if (p.get("record_type") or "production") == "cleaning_instruction"
    ]
    records = [
        p for p in pages
        if (p.get("record_type") or "production") == "cleaning_record"
    ]
    # 证据不足即弃权：没有记录段无法判定"落实"，只报确定缺失。
    if not instructions or not records:
        return []

    hay = _record_evidence(records)
    if not hay:
        return []

    findings: list[dict] = []
    for page in instructions:
        stages = _instruction_stages(page)
        if len(stages) < 2:
            continue  # 指令页没解析出工序清单（OCR/结构失败）⇒ 不猜
        missing = [s for s in stages if s not in hay]
        if not missing:
            continue
        pno = page.get("page")
        findings.append({
            "page": pno,
            "type": "cleaning_record_gap",
            "severity": "warning",
            "description": (
                f"第{pno}页 清洗指令声明的工序在后续清洗记录中未找到对应记录："
                f"{'、'.join(missing[:6])}"
                f"{'…' if len(missing) > 6 else ''}；请核对是否漏记/漏页"
            ),
            "ocr_text": "、".join(missing),
            "operator": "",
            "source": "rule",
        })
    return findings
