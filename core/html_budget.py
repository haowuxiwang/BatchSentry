"""OCR HTML 清洗与截断预算（表格优先，纯字符串）。

从 `core.page_analyzer` 拆出（TODO 0-86）：只关心"发给 LLM 的输入预算"，
与分析编排无关。
"""
from __future__ import annotations

import re

# HTML 截断上限 — 超长表格页（大矩阵/多表页）防 token 溢出；截断带显式标记
_MAX_HTML_CHARS = 12000
# 截断标记预留预算 — 标记文本（含跳过表格数/裁剪说明）≤ 128 字符
_MARKER_BUDGET = 128


def _clean_html(html: str) -> tuple[str, bool]:
    """Reduce HTML token noise: strip style attributes, class names, etc.

    返回 (cleaned, truncated)：truncated=True 表示内容超过
    _MAX_HTML_CHARS 上限已发生截断（review 页横幅可见 — 截断是
    "OCR 不完整"的另一常见根因，此前仅 LLM prompt 内标记，人工
    复核页无感知）。

    截断策略（OCR 完整性，P1-5 重构）：上限 MAX_HTML_CHARS（12000 字符
    ≈ 6-10K tokens，主流模型上下文安全）。

    表格优先（batch records 的核心信息在表格）：
    1. 提取整页所有 <table> 块，预算优先保证表格完整保留（按原顺序）；
       预算不足时跳过靠后的表格（不切开，语义完整）
    2. 表间正文文本在剩余预算内裁剪，超出部分截断 — 文本可砍，表格不砍
    3. 显式截断标记：LLM 看到 [HTML 已截断] 会知道信息不完整，不会把
       残缺内容当完整内容分析（静默截断是"OCR 缺内容"另一常见根因）

    无表格页退回 P2-5 的安全截断（对齐 </table>/<tr>/<td> 边界，避免
    切开标签给 LLM 非法 HTML）。
    """
    orig_len = len(html)
    # Remove style='...' and style="..."
    cleaned = re.sub(r"""\s*style=['"][^'"]*['"]""", "", html)
    # Remove width='...' and width="..."
    cleaned = re.sub(r"""\s*width=['"][^'"]*['"]""", "", cleaned)
    # Simplify long URLs in img src (keep only filename)
    cleaned = re.sub(r"""(src=["'])[^"']*/([^/"']+)(["'>])""", r"\1\2\3", cleaned)
    # Collapse excessive whitespace
    cleaned = re.sub(r"\s+", " ", cleaned)
    if len(cleaned) <= _MAX_HTML_CHARS:
        return cleaned, False
    return _truncate_tables_first(cleaned, orig_len), True


def _truncate_tables_first(cleaned: str, orig_len: int) -> str:
    """表格优先截断：表格预算优先保证，表间文本用剩余预算裁剪。

    两遍评估：
    - 表格总长 ≤ 预算 → 全部表格完整保留（按原顺序），正文在剩余预算
      内裁剪（文本可砍，表格不砍）
    - 表格总长 > 预算：
      - 单表超限 → 回退表内安全对齐截断（P2-5），保留前半数据
      - 多表超限 → 按序保留放得下的表格，超预算的表整表跳过（不切开，
        语义完整）+ 标记告知
    """
    table_re = re.compile(r"<table[\s>].*?</table>", re.S)
    matches = list(table_re.finditer(cleaned))
    if not matches:
        # 无表格页 — 保留 P2-5 安全对齐截断逻辑
        return _truncate_plain(cleaned, orig_len)

    # 组装有序片段流：text / table 交替
    segments: list[tuple[str, str]] = []
    pos = 0
    for m in matches:
        if m.start() > pos:
            segments.append(("text", cleaned[pos:m.start()]))
        segments.append(("table", m.group(0)))
        pos = m.end()
    if pos < len(cleaned):
        segments.append(("text", cleaned[pos:]))

    budget = _MAX_HTML_CHARS - _MARKER_BUDGET
    table_total = sum(len(s) for k, s in segments if k == "table")
    keep_all_tables = table_total <= budget
    text_budget = budget - table_total if keep_all_tables else 0

    out: list[str] = []
    used = 0
    truncated_text = False
    skipped_tables = 0
    for kind, seg in segments:
        if kind == "table":
            if keep_all_tables or used + len(seg) <= budget:
                out.append(seg)
                used += len(seg)
            else:
                # 预算不足的表格整表跳过 — 不切开，语义完整 + 标记告知
                skipped_tables += 1
        else:
            if text_budget <= 0:
                truncated_text = True
                continue
            if len(seg) <= text_budget:
                out.append(seg)
                text_budget -= len(seg)
            else:
                # 文本可裁剪：截到剩余预算并去尾部空白
                out.append(seg[:text_budget].rstrip())
                text_budget = 0
                truncated_text = True

    # 单表超限：表格一个都没保住 → 回退表内对齐截断（保留前半数据）
    if skipped_tables == len([s for k, s in segments if k == "table"]) and not out:
        return _truncate_plain(cleaned, orig_len)

    marker = f"\n[HTML 已截断：原文 {orig_len} 字符，超过上限 {_MAX_HTML_CHARS}"
    if skipped_tables:
        marker += f"，跳过 {skipped_tables} 个表格"
    if truncated_text:
        marker += "，部分正文被裁剪"
    marker += "，本页信息可能不完整]"
    return "".join(out) + marker


def _truncate_plain(cleaned: str, orig_len: int) -> str:
    """无表格内容的安全截断（P2-5 对齐）：避免把 <tr>/<td> 从中间切断。"""
    cut = cleaned[:_MAX_HTML_CHARS]
    boundary = cut.rfind("</table>")
    if boundary > _MAX_HTML_CHARS * 0.6:
        cut = cut[: boundary + len("</table>")]
    else:
        # 对抗审查 P2-5：截断点落在未闭合的单个大表中间时找不到 </table>，
        # 原实现直接字符截断，可能切开 <td>/<tr> 标签 → LLM 收到非法 HTML，
        # 后半行数据被忽略或误读。对齐到最近的完整行标签边界。
        tr_boundary = cut.rfind("<tr")
        td_boundary = cut.rfind("<td")
        line_boundary = max(tr_boundary, td_boundary)
        if line_boundary > _MAX_HTML_CHARS * 0.6:
            cut = cut[:line_boundary]
    # B3 修复（对抗性审查）：截断后若表格未闭合（<table 出现次数 >
    # </table>，单行超长表/行边界在预算前段都可能触发），补 </table>
    # 让 LLM 收到结构合法的 HTML — 不依赖 <tr 位置阈值。
    # 注意不能用 str.count("<table")：</table> 内含子串 "<table"，会把
    # 完整闭合的表误判为未闭合。用带后缀的锚定正则只匹配开标签。
    open_tables = len(re.findall(r"<table[\s>]", cut))
    close_tables = cut.count("</table>")
    if open_tables > close_tables:
        cut += "</table>"
    cut += f"\n[HTML 已截断：原文 {orig_len} 字符，超过上限 {_MAX_HTML_CHARS}，"
    cut += "本页信息可能不完整]"
    return cut
