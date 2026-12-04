"""模板探测 —— 纯本地、零 LLM。

用 PyMuPDF 逐个打开目录下 *.pdf，按内容形态分类：
- corrupt   打开异常 / 0 页（弃用）
- scanned   无文本层（全文合计 <50 非空白字符，跳过）
- duplicate 文件字节 md5 重复（保留首个）
- ok        可抽取，附逐页 page_texts

file_code / version / title 均 best-effort：抽不到留空串，绝不猜。
"""
from __future__ import annotations

import hashlib
import logging
import re
from pathlib import Path

import fitz

logger = logging.getLogger(__name__)

#: 文件编号形态（印刷页眉）。OCR 常在字符间插空格，故在去空白文本上搜索。
_FILE_CODE_RE = re.compile(r"H3-(?:MPD|SOP)-\d+(?:-\d+)?-R\d+")
_VERSION_RE = re.compile(r"(\d{2})\s*版")
_WS_RE = re.compile(r"\s+")


def page_quality(text: str) -> bool:
    """乱码页检测：CJK + ASCII 可打印字符占非空白字符比例 <0.5 判乱码。

    乱码页在抽取阶段跳过（fail-closed：读不懂的页不喂 LLM、不产规格）。
    """
    if not text:
        return False
    chars = [c for c in text if not c.isspace()]
    if not chars:
        return False
    good = sum(
        1 for c in chars
        if "\u4e00" <= c <= "\u9fff" or 0x20 <= ord(c) <= 0x7E
    )
    return good / len(chars) >= 0.5


def probe_dir(dir_path: str | Path) -> list[dict]:
    """探测目录下全部 *.pdf，返回逐文件清单（按文件名排序，结果可复现）。"""
    out: list[dict] = []
    seen: dict[str, str] = {}
    for path in sorted(Path(dir_path).glob("*.pdf")):
        md5 = hashlib.md5(path.read_bytes()).hexdigest()
        entry: dict = {
            "filename": path.name,
            "md5": md5,
            "page_count": 0,
            "file_code": "",
            "version": "",
            "title": "",
            "page_texts": [],
            "status": "ok",
            "skip_reason": "",
        }
        try:
            doc = fitz.open(str(path))
        except Exception as e:
            entry.update(status="corrupt", skip_reason=f"打开失败: {type(e).__name__}")
            out.append(entry)
            continue
        with doc:
            entry["page_count"] = doc.page_count
            if doc.page_count == 0:
                entry.update(status="corrupt", skip_reason="0 页")
                out.append(entry)
                continue
            texts = [p.get_text() for p in doc]
        entry["page_texts"] = texts
        joined = "".join(texts)
        if len(_WS_RE.sub("", joined)) < 50:
            entry.update(status="scanned", skip_reason="无文本层（全文 <50 字符）")
            out.append(entry)
            continue
        if md5 in seen:
            entry.update(status="duplicate", skip_reason=f"字节重复，保留 {seen[md5]}")
            out.append(entry)
            continue
        seen[md5] = path.name
        first = texts[0]
        # 逐行去空白搜索（保留行边界，避免跨行拼接把版本号并进 R\d+）
        m = None
        for ln in first.splitlines():
            m = _FILE_CODE_RE.search(_WS_RE.sub("", ln))
            if m:
                break
        entry["file_code"] = m.group(0) if m else ""
        mv = _VERSION_RE.search(joined) or _VERSION_RE.search(path.name)
        entry["version"] = mv.group(1) if mv else ""
        entry["title"] = next(
            (ln.strip() for ln in first.splitlines() if ln.strip()), ""
        )
        out.append(entry)
    return out