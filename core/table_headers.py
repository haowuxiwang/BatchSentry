"""字段存在性由表头/表单标签决定（B12-1）。

事故形态：表单本身没有某栏，规则却报「未识别到 X」。
实测（51 页丝裂霉素记录，规则层重放 144 条结构缺失类 finding）：
- 材料清单/批信息页的表头只有 ``物料名称/规格/数量``，没有「执行时间」列
  ⇒ 却报「有操作描述但缺少执行时间记录」；
- 岗位记录表表头是 ``序号/岗位操作指导/操作参数/记录数据/签名``，没有 QA 栏
  ⇒ 却给每一步报「未识别到 QA 签名」（共 29 条）。
人工标注集把这类归为 ``template_field_absent`` —— **模板就没有这一栏，
不是记录缺失**。把"没设栏"写成"没记录"，会让复核员去改一份本来就合规的记录。

判据三态（宁报勿吞）
--------------------
- ``True``  证据表明该栏存在（表头/标签里出现该槽位词）⇒ 照旧上报空白；
- ``False`` 页面上读得到表格单元格，但**没有任何**该槽位词 ⇒ 模板没有这一栏 ⇒ 不报；
- ``None``  页面上没有可读表格（纯文本页/扫描件）⇒ 无法判定 ⇒ **保持现状**。

保守边界（每一条都为"别吞掉真实缺陷"）
------------------------------------
1. 只在**短单元格**（≤10 字）里找词：长单元格是叙述（如"质量控制点"说明），
   不是栏名；
2. 扫**全表**的短单元格而不只是表头行：签名区常是 key-value 表
   （``操作人 | 某某``），表头识别看不到，但标签在首列；
3. 裸「签名/签字/签批」对操作人/复核人算**存在** —— 实测 p6 单签名列同时承载
   操作者与复核者（数据格里写着"操作者王伟力复核者李伟胜"）；
   QA 不适用该兜底（QA 是独立签批位，只有 QA/批准类词才算）。
"""
from __future__ import annotations

from core.blank_column import _TABLE_RE, _grid

#: 槽位 → 词表。命中任一子串即视为该栏存在。
#:
#: `time` 只认时间类词，不认「记录数据/操作参数」：实测 p6 把时间写进
#: 「记录数据」格里，那是**抽取没取到**（属 B12-2/5 的账），不能据此把
#: "缺执行时间"判成模板问题。
_SLOT_KEYWORDS: dict[str, tuple[str, ...]] = {
    "time": ("时间", "时刻", "开始", "结束"),
    "operator": ("操作人", "操作员", "执行人", "操作者", "签名", "签字", "签批"),
    "reviewer": ("复核", "检查人", "审核人", "核对", "签名", "签字", "签批"),
    "qa": ("QA", "质量", "批准", "放行", "审批"),
}

#: 单元格长度上限 —— 超过就按叙述处理（见模块 docstring 第 1 条）。
_SHORT_CELL_MAX = 10

SLOT_KINDS = tuple(_SLOT_KEYWORDS)


def _short_cells(raw_html: str | None) -> set[str]:
    """页面上所有表格里的短单元格文本（去重）。"""
    cells: set[str] = set()
    for table in _TABLE_RE.findall(str(raw_html or "")):
        for row in _grid(table):
            for cell in row:
                text = cell.strip()
                if text and len(text) <= _SHORT_CELL_MAX:
                    cells.add(text)
    return cells


def field_presence(raw_html: str | None) -> dict[str, bool | None]:
    """按槽位返回 ``True / False / None``（含义见模块 docstring）。

    页面上**没有可读表格**时全部返回 ``None`` —— 这是最关键的一条：
    以前的做法是"没读到表头就当作没有该栏"，结果纯文本页/扫描页的
    真实缺失被整批吞掉（实测 p5/p28/p35 无表结构）。
    """
    cells = _short_cells(raw_html)
    if not cells:
        return dict.fromkeys(SLOT_KINDS)
    return {
        kind: any(keyword in cell for cell in cells for keyword in keywords)
        for kind, keywords in _SLOT_KEYWORDS.items()
    }
