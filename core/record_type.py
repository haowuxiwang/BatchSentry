"""批记录文书类型分流（P0）。

背景
----
真实批记录是**多文书合订本**：生产记录之外还装订了清洗指令、清洗记录、
清场记录与成品放行审核记录（实测 51 页 PDF 的 p36 起为清洗段，p51 为放行
审核记录）。此前所有页面走同一套规则，导致三类结构性误报：

  1. **批号规则（R7）**：清洗段批号是 ``935701``，生产段是
     ``9357011N250101``，两组合法地不同，跨段比较必然报"批号不一致"。
  2. **工序编号规则（R10）**：清洗表单的工序号从 1 重新开始，与生产工序
     合并后出现大面积"缺号"。
  3. **时序规则（R1b）**：清洗段跨天（01.18–01.25），与生产段的时刻序列
     不可比；拼成一条链会产生假倒序。

判定依据只用**页眉/标题文本**（印刷体，可信度高于正文），不做语义推断：
标题命中即归类，命中不了的一律回落 ``production``（保持既有行为）。
纯函数、无 IO，可在 rules 层自由引用。

⚠️ 分类是**保守**的：宁可把一页当生产页（多跑规则），也不要把生产页
误判成清洗页（漏跑规则）。因此所有关键词都是**显式表单名**，不用宽泛的
"清洗"二字。
"""
from __future__ import annotations

import re

#: 记录类型取值（落库/规则分流共用；新增值必须同步本元组）
RECORD_TYPES: tuple[str, ...] = (
    "production",
    "cleaning_instruction",
    "cleaning_record",
    "line_clearance",
    "release_review",
    "toc",
)

#: 清洗段（指令 + 记录 + 清场）—— 与生产段批号/工序号/时序不可直接比较
CLEANING_TYPES: frozenset[str] = frozenset({
    "cleaning_instruction",
    "cleaning_record",
    "line_clearance",
})

# 关键词已去空白、转小写（`_norm_text` 的输出形态），禁止写入空格。
_TOC_HINTS = ("目录", "contents", "tableofcontents")
_INSTRUCTION_HINTS = ("清洗指令", "清洁指令", "cleaningorder", "cleaningorders")
_LINE_CLEARANCE_HINTS = ("清场记录", "清场单", "lineclearance")
_RELEASE_HINTS = (
    "放行审核记录", "成品放行", "放行记录",
    "reviewrecordforproductrelease", "productrelease",
)
_CLEANING_RECORD_HINTS = ("清洗记录", "清洁记录", "cleaningrecord", "cleaningrecords")

_WS_RE = re.compile(r"[\s\u3000]+")


def _norm_text(text) -> str:
    """标题归一：去全部空白 + 转小写（中英文混排时两侧都能命中）。"""
    if not isinstance(text, str) or not text:
        return ""
    return _WS_RE.sub("", text).lower()


def _title_of(page_info: dict) -> str:
    if not isinstance(page_info, dict):
        return ""
    return _norm_text(page_info.get("title"))


def classify_record_type(page_info: dict, raw_html: str = "") -> str:
    """按页眉/标题把页面归入 ``RECORD_TYPES``；无法判定 → ``production``。

    判定顺序**敏感**：先 TOC（目录页常复述后续表单名），再清洗指令
    （"清洗指令"不含"清洗记录"），然后清场、放行，最后清洗记录。
    """
    title = _title_of(page_info)
    probe = title + _norm_text(raw_html[:400] if isinstance(raw_html, str) else "")

    if any(h in probe for h in _TOC_HINTS):
        return "toc"
    if any(h in probe for h in _INSTRUCTION_HINTS):
        return "cleaning_instruction"
    if any(h in probe for h in _LINE_CLEARANCE_HINTS):
        return "line_clearance"
    if any(h in probe for h in _RELEASE_HINTS):
        return "release_review"
    if any(h in probe for h in _CLEANING_RECORD_HINTS):
        return "cleaning_record"
    return "production"


def is_cleaning(record_type: str) -> bool:
    """是否属于清洗段（指令/记录/清场）。"""
    return record_type in CLEANING_TYPES
