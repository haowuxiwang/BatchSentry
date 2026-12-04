"""纯函数回填 —— 把已确认模板规格回填进归一化页结构，交给既有 R3 判定。

护栏：
- 按 page_info.file_code + version 匹配；任一为空 → 不匹配；
- version 归一保守：仅去空白与前导 R 前缀（参考 R15 口径但不去前导零）；
- 只回填**空**规格位；已有规格与模板 bounds 不同 → 不改原值，产冲突 finding；
- 无匹配页逐字节原样（不做任何写入）。
"""
from __future__ import annotations

import re
import unicodedata

from core.rules.parsing import _parse_spec

_WS_RE = re.compile(r"\s+")


def _norm_version(v: object) -> str:
    s = _WS_RE.sub("", str(v or ""))
    if s.startswith(("R", "r")):
        s = s[1:]
    return s


def _norm_name(s: object) -> str:
    """参数名归一：NFKC（全角→半角）+ 去空白。"""
    return _WS_RE.sub("", unicodedata.normalize("NFKC", str(s or "")))


def _fill_or_conflict(
    holder: dict,
    field: str,
    spec: dict,
    name: object,
    page_no: object,
    findings: list[dict],
    stats: dict,
) -> None:
    cur = holder.get(field)
    raw = str(spec.get("spec_raw") or "")
    if cur is None or str(cur).strip() == "":
        holder[field] = raw
        if not holder.get("unit") and spec.get("unit"):
            holder["unit"] = spec["unit"]
        holder["spec_source"] = "template_kb"
        stats["filled"] += 1
        return
    b_cur = _parse_spec(str(cur))
    b_tpl = _parse_spec(raw)
    if b_cur is not None and b_tpl is not None and b_cur != b_tpl:
        findings.append({
            "page": page_no,
            "type": "template_spec_conflict",
            "severity": "warning",
            "description": (
                f"参数「{name}」已有规格 {cur} 与模板规格 {raw} 不一致，"
                f"未回填，请人工核对"
            ),
            "source": "rule",
            "rule_id": "TKB",
        })
        stats["conflicts"] += 1


def backfill_specs(pages: list[dict], specs: list[dict]) -> dict:
    """回填 confirmed 规格到 _normalize_pages 输出结构（原地修改匹配页）。

    返回 {"findings": [...], "stats": {matched_pages, filled, conflicts}}。
    """
    findings: list[dict] = []
    stats = {"matched_pages": 0, "filled": 0, "conflicts": 0}

    index: dict[tuple[str, str], list[dict]] = {}
    for sp in specs or []:
        fc = str(sp.get("file_code") or "").strip()
        ver = _norm_version(sp.get("version"))
        if not fc or not ver:
            continue
        index.setdefault((fc, ver), []).append(sp)
    if not index:
        return {"findings": findings, "stats": stats}

    for page in pages or []:
        pi = page.get("page_info") or {}
        fc = str(pi.get("file_code") or "").strip()
        ver = _norm_version(pi.get("version"))
        if not fc or not ver:
            continue
        matched = index.get((fc, ver))
        if not matched:
            continue
        stats["matched_pages"] += 1
        by_name: dict[str, dict] = {}
        for sp in matched:
            for key in (_norm_name(sp.get("param_name")),
                        _norm_name(sp.get("record_field"))):
                if key:
                    by_name.setdefault(key, sp)
        page_no = page.get("page")
        for step in page.get("steps", []) or []:
            for p in step.get("parameters", []) or []:
                sp_hit = by_name.get(_norm_name(p.get("name")))
                if sp_hit is not None:
                    _fill_or_conflict(
                        p, "spec_range", sp_hit, p.get("name"), page_no, findings, stats
                    )
            for m in step.get("measurements", []) or []:
                for col, v in (m.get("values") or {}).items():
                    if not isinstance(v, dict):
                        continue
                    sp_hit = by_name.get(_norm_name(col))
                    if sp_hit is not None:
                        _fill_or_conflict(
                            v, "spec", sp_hit, col, page_no, findings, stats
                        )
    return {"findings": findings, "stats": stats}