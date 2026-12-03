"""MinerU 纯 Markdown 组合/解析判据（拆分自 mineru_client.py，2026-12-02）。

单一职责：**无 IO、无 logger、无 requests** 的纯函数（只 import re）——
  · 块 → Markdown：_block_to_markdown / _table_html / _content_text（v1/v2 双格式）
  · 整页组合：_compose_page_markdown（段落合并/表格占位/丢弃块计数）
  · 噪音判据：_is_pure_number_footer / _count_noise_footers / _PLAUSIBLE_TABLE_RE
  · 低置信占位清洗：_sanitize_unrecognized_handwriting（### → 显式标记）
  · 降级拆分：_split_pages_by_separator（full.md 分页符/空页占位）
  · 损失诊断：_page_ocr_diagnostics（header_footer_only 等事实）

为什么 IO/编排不在此处：submit_pdf/poll_job/download_result/run_ocr* 被测试经
mineru_client.<attr> monkeypatch（requests/time/submit_pdf/poll_job…），且
test_config_db_pipeline_coverage 断言 run_ocr.__module__ == "core.mineru_client"；
test_region_anchor_wiring 对入口源码断言区域锚布线（_layout_page_sizes/
_page_regions 必须留在入口）。入口对全部迁出名逐一 re-export，兼容面不变。
"""
from __future__ import annotations

import re


# 句末标点 — 用于判断 text 块是否构成完整段落
_SENTENCE_END = set("。！？.!?;；")


def _compose_page_markdown(page_num: int, blocks: list[dict]) -> tuple[str, int]:
    """将同一页的所有块组合为整页 Markdown 文本。

    段落合并规则：
    - 连续的 text 块视为同一段落，用空格连接
    - 遇到句末标点（。！？.!?）时，结束当前段落并换行
    - 表格/图片/标题块前后自动加空行，与正文分隔
    - 每页开头添加 "## 第 N 页" 标题

    Returns:
        (markdown_text, discarded_count)：discarded_count 为本页因低置信度
        被 MinerU 丢弃的块数，供上游生成"OCR 不完整"警告。
    """
    if not blocks:
        return f"## 第 {page_num} 页\n\n（此页无文本内容）", 0

    parts: list[str] = [f"## 第 {page_num} 页"]
    current_paragraph: list[str] = []
    discarded_count = 0

    def flush_paragraph():
        """把当前累积的 text 块合并为一个段落并输出。"""
        if current_paragraph:
            # 用空格连接同一段落内的 text 块（MinerU 可能把一个段落拆成多块）
            para = " ".join(current_paragraph).strip()
            if para:
                parts.append(para)
            current_paragraph.clear()

    for block in blocks:
        btype = block.get("type", "text")
        if btype in ("discarded", "discard") or block.get("discard") is True:
            # 低置信度丢弃块：不进入正文，但计数供 OCR 不完整警告
            discarded_count += 1
            continue
        content = _block_to_markdown(block)
        if btype == "table":
            # 表格块：先结束当前段落，表格前后加空行
            flush_paragraph()
            parts.append("")
            if content:
                parts.append("#### 表格")
                parts.append(content)
            else:
                # P1-2: 表格结构+文本全部提取失败 — 显式占位并计数，
                # 触发 pipeline 的"OCR 不完整"警告注入（此前整表静默丢失）
                discarded_count += 1
                parts.append("[表格内容提取失败 — OCR 结构缺失]")
            parts.append("")
            continue
        if not content:
            continue

        if btype == "text":
            # 文本块：累积到当前段落
            current_paragraph.append(content)
            # 句末标点 → 结束当前段落
            if content and content[-1] in _SENTENCE_END:
                flush_paragraph()
        elif btype in ("image", "equation"):
            # 图片/公式：先结束当前段落，占位提示独占一行
            flush_paragraph()
            parts.append(content)
        else:
            # heading 等其他类型：先结束当前段落，独占一行
            flush_paragraph()
            parts.append(content)

    # 输出最后一个段落
    flush_paragraph()

    return _sanitize_unrecognized_handwriting("\n".join(parts)).strip(), discarded_count


def _page_ocr_diagnostics(
    blocks: list[dict], discarded_count: int, footer_dropped: int = 0
) -> dict:
    """Return loss-detection facts from MinerU's structured result.

    A page that contains only headers/footers is *not* a successful document
    extraction even when it has a non-empty markdown string.  Keeping these
    facts next to the page lets the pipeline distinguish that case from a
    genuinely short notification page without guessing from character count.
    footer_dropped: 被当作纯数字噪音过滤的页脚/页码块数 — 布局模型把
    真实数据行（手写日期/百分比实测值）误分类为 page_footer 时内容会
    静默丢失，计数使其可观测（超阈值触发完整性警告）。
    """
    meaningful = 0
    table_blocks = 0
    for block in blocks:
        if not isinstance(block, dict):
            continue
        btype = str(block.get("type", "text"))
        if btype == "table":
            table_blocks += 1
        if btype in ("text", "paragraph", "title", "table", "image", "equation", "equation_interline"):
            if _block_to_markdown(block):
                meaningful += 1
    return {
        "source": "mineru",
        "total_blocks": len(blocks),
        "meaningful_blocks": meaningful,
        "table_blocks": table_blocks,
        "discarded_blocks": discarded_count,
        "footer_dropped": footer_dropped,
        "header_footer_only": bool(blocks) and meaningful == 0,
    }


_HASHES_PLACEHOLDER_RE = re.compile(r"###")
# Markdown 标题行（# ~ ###### 后跟空格）— 不参与 ### 占位符替换。
# Round 13 新增 "#### 表格" 标题后被 sanitizer 误替换为
# "[手写内容未识别]# 表格"（startswith("### ") 只豁免 H3），此正则
# 豁免全部合法标题行；MinerU 占位符是行内裸 ###，不匹配标题形态。
_MD_HEADING_LINE_RE = re.compile(r"^#{1,6}\s")

# 纯数字页脚/页码噪音模式（与 _block_to_markdown 页脚分支共用）：
# "2/24"、"15.60%"、"第 2 页"、纯数字日期等。注意字符集会命中手写
# 日期/百分比实测值 — 布局模型误分类为页脚时数据被静默丢弃，因此
# _compose_page_markdown 同步计数（footer_dropped），超阈值触发完整性
# 警告，使该通道可观测而非不可逆黑洞。
_PURE_NUM_FOOTER_RE = re.compile(r"[\d./%\u00b0\-()]{1,20}")
_PAGE_NUM_PATTERNS = (re.compile(r"第\s*\d+\s*页"), re.compile(r"\d+\s*/\s*\d+"))


def _is_pure_number_footer(txt: str) -> bool:
    """页脚文本是否为纯数字/符号噪音（应过滤）。"""
    if not txt:
        return False
    compact = txt.replace(" ", "").replace("\u00a0", "")
    if _PURE_NUM_FOOTER_RE.fullmatch(compact):
        return True
    return any(p.fullmatch(txt.strip()) for p in _PAGE_NUM_PATTERNS)


def _count_noise_footers(blocks: list[dict]) -> int:
    """统计本页将被当作噪音过滤的页脚/页码块数（诊断可观测性）。"""
    n = 0
    for block in blocks:
        if not isinstance(block, dict):
            continue
        if str(block.get("type", "")) in ("footer", "page_footer", "page_number"):
            txt = _content_text(block) or (block.get("text") or "").strip()
            if txt and _is_pure_number_footer(txt):
                n += 1
    return n

# 服务端整表降级 stub 判定（对抗审查：超大畸形页面盒场景）：
# 合法表格 html/markdown 必然含 <table/<tr/<td 或行首管道符；
# 不含这些结构特征的"表格内容"（MinerU 降级输出的字面量 simple_table
# 等 stub）视为表格缺失 → 走占位 + discarded_count 计数路径（触发
# OCR 不完整警告 + 自愈），而不是被 _content_text 当正文输出（旧行为：
# 111 字符 stub 当正常内容，三重检测全部漏检，复核页零提示）。
_PLAUSIBLE_TABLE_RE = re.compile(r"<table|<tr|<td|^\s*\|", re.IGNORECASE | re.MULTILINE)


def _sanitize_unrecognized_handwriting(md: str) -> str:
    """Replace MinerU's '###' placeholder for low-confidence (usually handwritten)
    content with an explicit marker, so the LLM doesn't treat it as data.

    MinerU emits bare '###' as a placeholder where it could not recognize
    characters — most visibly in signature cells ('起草部门负责人审核:###').
    Line-start markdown headings ('#{1,6} ' — header blocks, '#### 表格')
    are legit and kept intact; inline '###' tokens are replaced with a clear
    Chinese marker.
    """
    out = []
    for line in md.split("\n"):
        if _MD_HEADING_LINE_RE.match(line):
            out.append(line)
        else:
            out.append(_HASHES_PLACEHOLDER_RE.sub("[手写内容未识别]", line))
    return "\n".join(out)


def _block_to_markdown(block: dict) -> str:
    """将 content_list 的单个块转为 Markdown 文本。

    同时支持 v1（扁平 + page_idx）与 v2（按页分组 + content 嵌套）格式：
    - table: 取 table_body / content.html（HTML 表格，page_analyzer 的
      prompt 按 HTML 设计，保留原始结构对 LLM 最友好）
    - text/paragraph: 取 text 或 content.paragraph_content[].content
    - header/page_header: 保留为 markdown 三级标题（含起草/审核日期信息）
    - title: 保留为 markdown 二级标题
    - footer/page_footer/page_number: 过滤 — 批记录页脚/页码是重复噪音
      （"15.60%"、"2/24"），LLM 无需看到
    - image/equation: 保留占位提示，让 LLM 知道此处有图
    """
    btype = block.get("type", "text")

    # 页脚/页码块：选择性保留（对抗审查 cr-17）— 批记录页脚常含
    # 文件编号（如"文件编号：SOP-001-R3"）、版本号、公司名等跨页规则
    # 数据基础。纯数字/页码/百分比（"2/24"、"15.60%"）是重复噪音丢弃；
    # 含文字（汉字/字母）的页脚保留为普通文本行，供跨页一致性分析。
    if btype in ("footer", "page_footer", "page_number"):
        txt = _content_text(block) or (block.get("text") or "").strip()
        if not txt:
            return ""
        if _is_pure_number_footer(txt):
            return ""  # 纯数字/符号噪音
        return txt  # 含文字的页脚保留

    # 低置信度丢弃块：MinerU 因置信度过低丢弃的内容（type="discarded" 或
    # discard 标记），不放入正文——否则 LLM 会把残缺片段当正常文本分析。
    # 由 _compose_page_markdown 计数，用于页面 OCR 不完整警告。
    if btype in ("discarded", "discard") or block.get("discard") is True:
        return ""

    if btype == "table":
        html = _table_html(block)
        # 对抗审查：MinerU 服务端对超大/畸形页面（3000x4000pt 这类
        # 72dpi 错误嵌入）会把整表降级为字面量 stub（"simple_table"），
        # 而非合法 HTML/Markdown 表格。此类 stub 必须识别为"表格缺失"
        # — 走下方占位 + discarded_count 计数路径（触发 OCR 不完整
        # 警告 + 自愈），而不是被 _content_text 当正文输出（旧行为：
        # 111 字符 stub 当正常内容，三重检测全部漏检，复核页零提示）。
        if html:
            if _PLAUSIBLE_TABLE_RE.search(html):
                return html
            return ""  # 有内容但无表格结构特征 → stub，视为表格缺失
        # P1-2: HTML 提取失败不再静默丢整表 — fall through 到下方通用
        # 文本提取（递归捞块内全部字符串），至少保留表格内容；连文本
        # 都没有时由 _compose_page_markdown 计数注入缺失占位 + OCR 警告。

    if btype == "paragraph":
        txt = _content_text(block) or (block.get("text") or "").strip()
        return txt

    if btype in ("header", "page_header"):
        txt = _content_text(block) or (block.get("text") or "").strip()
        if not txt:
            return ""
        # 纯数字/符号页眉（"0.16"、"101025"）是手写噪音或页码被误分类为
        # 页眉 — 丢弃；含文字/字母的页眉（公司名/记录名）保留为三级标题。
        compact = txt.replace(" ", "").replace("\u00a0", "")
        if re.fullmatch(r"[0-9./%\u00b0\-()]{1,20}", compact):
            return ""
        return f"### {txt}" if txt else ""

    if btype == "title":
        txt = _content_text(block) or (block.get("text") or "").strip()
        return f"## {txt}" if txt else ""

    if btype in ("image", "equation", "equation_interline"):
        # 图片/公式块：保留占位提示，便于 LLM 知道此处有图。
        # caption 来源：v2 嵌套 content > 顶层 caption 字段 > 顶层 text 字段
        caption = (
            _content_text(block)
            or (block.get("caption") or "").strip()
            or (block.get("text") or "").strip()
        )
        return f"[{btype}: {caption}]" if caption else f"[{btype}]"

    if btype in ("page_aside_text", "aside_text"):
        return _content_text(block) or (block.get("text") or "").strip()

    # 其他类型：尽力提取（不静默丢内容 — 服务端可能引入新块类型）
    extracted = _content_text(block) or (block.get("text") or "").strip()
    if not extracted:
        # 兜底：递归捞取块内全部字符串内容字段（格式漂移时保底）。
        # 跳过元数据键（type/bbox/score 等机器字段），否则最小块
        # {"type": "text"} 会被捞出 "text" 当作正文。
        _META_KEYS = ("type", "bbox", "poly", "score", "conf", "idx", "id", "page_", "line_")
        parts = []

        def _collect_str(obj):
            if isinstance(obj, str):
                s = obj.strip()
                if s and s not in _SENTENCE_END and len(s) > 1:
                    parts.append(s)
            elif isinstance(obj, dict):
                for k, v in obj.items():
                    if k.startswith(_META_KEYS):
                        continue
                    _collect_str(v)
            elif isinstance(obj, list):
                for item in obj:
                    _collect_str(item)

        _collect_str(block)
        extracted = " ".join(parts).strip()
    return extracted


def _table_html(block: dict) -> str:
    """提取表格 HTML：v2 在 content.html，v1 在 table_body 字段。

    多路兜底（格式漂移防护）：content.html → content.table_html →
    content.table_body → content.table_markdown → 顶层 table_body /
    markdown / html 字段。
    """
    content = block.get("content")
    if isinstance(content, dict):
        for key in ("html", "table_html", "table_body", "table_markdown"):
            val = content.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        for key, val in content.items():
            if isinstance(val, str) and val.strip() and ("<tr" in val or "<td" in val):
                return val.strip()
    body = block.get("table_body")
    if isinstance(body, str) and body.strip():
        return body.strip()
    md = block.get("markdown")
    if isinstance(md, str) and md.strip():
        return md.strip()
    html = block.get("html")
    if isinstance(html, str) and html.strip():
        return html.strip()
    return ""


def _content_text(block: dict) -> str:
    """递归提取 v2 嵌套结构 content.<type>_content[].content 中的文本。

    例：{"content": {"paragraph_content": [{"type": "text", "content": "..."}]}}
    叶子节点的 content 是 str，需直接返回；中间节点是 dict/list 递归
    （superscript / italic 等行内块在真实 v2 结果中会再嵌套一层）。
    """
    content = block.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        # content 本身是列表（superscript 等行内块：{"content": [{...}]}）
        parts = []
        for item in content:
            if isinstance(item, dict):
                t = _content_text(item)
                if t:
                    parts.append(t)
            elif isinstance(item, str):
                parts.append(item)
        return " ".join(parts).strip()
    if not isinstance(content, dict):
        return ""
    parts = []
    for key, val in content.items():
        if isinstance(val, list):
            for item in val:
                if isinstance(item, dict):
                    t = _content_text(item)
                    if t:
                        parts.append(t)
                elif isinstance(item, str):
                    parts.append(item)
        elif isinstance(val, str):
            parts.append(val)
    return " ".join(parts).strip()


def _split_pages_by_separator(
    full_md: str, expected_pages: int | None = None
) -> list[dict]:
    """降级方案：按分页符拆分 full.md。

    MinerU 的 full.md 在页面间通常有 '\\f' (form feed) 分页符。
    若无分页符，则将整个文档作为单页返回。

    P0-2 修复：无分页符且 expected_pages > 1 时抛错而非返回单页 —
    多页文档并成 1 页后，Stage 2 的 12000 字符截断会静默丢弃约 3/4
    内容且页边界全毁（页码与 PDF 原文对不上）。抛错让上层 failover
    到备用 OCR 后端（Paddle），保内容完整性。
    """
    if "\f" in full_md:
        parts = full_md.split("\f")
    elif "\n---\n" in full_md:
        parts = full_md.split("\n---\n")
    else:
        # 无分页符：无法按页拆分
        if expected_pages and expected_pages > 1:
            raise RuntimeError(
                f"[MinerU] full.md 无分页符且 PDF 为 {expected_pages} 页 — "
                f"无法按页拆分（返回单页会导致截断丢内容），请检查 "
                f"MinerU 输出或切换 OCR 后端"
            )
        return [{"markdown": {"text": _sanitize_unrecognized_handwriting(full_md)},
                 "page_count": 1, "_source": "mineru"}]

    pages = []
    for i, part in enumerate(parts):
        text = part.strip()
        if not text:
            # B2 修复（对抗性审查）：空部分不再跳过 — 空白扫描页/分隔页是
            # GMP 记录常见页，跳过会让后续所有页的 page_count 前移、与 PDF
            # 物理页错位 → 跨页分析页边界错误 + 复核导航对不上 PDF 原文。
            # 保留空页占位（与 _compose_page_markdown 空块页同款文案），
            # 上游空页自愈（切片重试）或 _ocr_empty 人工复核路径兜底。
            text = f"## 第 {i + 1} 页\n\n（此页无文本内容）"
        else:
            # 与 content_list 路径一致：清洗 MinerU 的 '###' 低置信度
            # 占位符（full.md 拆分的表格 HTML 中同样会出现）。此前本路径
            # 不 sanitize，真实 51 页记录 14 页残留 '###'（实测 749ead79
            # 走结构回退 → full.md 拆分 → 表格内 '###' 直达 LLM）。
            text = _sanitize_unrecognized_handwriting(text)
        pages.append({
            "markdown": {"text": text},
            "page_count": i + 1,
            "_source": "mineru",
        })
    return pages if pages else [{"markdown": {"text": full_md}, "page_count": 1, "_source": "mineru"}]
