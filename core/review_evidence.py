"""复核证据并排（W2）：OCR 值解析 + 结构化值定位（纯函数）。

设计边界：
- **只展示，不判定**。这里把 `ocr_text` 拆成"目标/规格/读数"，再在
  `structured_json` 里找同名字段；找不到就如实留空，不用模糊匹配猜值。
- **区域级**。裁剪 bbox 来自 `regions.page_bbox`，Paddle/MinerU 都不回传
  单元格级 bbox，前端与接口都标注"区域级裁剪（非单元格级）"。
- 纯函数，API 与单测共用；不读数据库、不碰文件系统。
"""
from __future__ import annotations

import json
import re
from typing import Any

#: ``subject: spec=..., value=...`` / ``where subject: spec=..., actual=...``。
#: 用 ``[^,；;]`` 限制在单个字段内，避免把多条聚合证据串成一个值。
_SPEC_RE = re.compile(
    r"spec=(?P<spec>[^,；;]*)\s*[,，]\s*(?:actual|value)=(?P<value>[^；;]*)"
)
_TIME_PREFIX_RE = re.compile(r"^(?P<time>\d{1,2}:\d{2}(?::\d{2})?)\s+(?P<rest>.*)$")
_PAGE_PREFIX_RE = re.compile(r"^第\d+页\s*(?:参数\s*)?")
_TRAILING_RE = re.compile(r"[\s,，:：]+$")

_MAX_WALK_DEPTH = 8
_STRUCT_KEYS = (
    "name", "parameter", "item", "label", "field", "key",
)
_VALUE_KEYS = ("value", "actual", "result", "reading")
_SPEC_KEYS = ("spec", "spec_range", "range", "limit")


def parse_ocr_values(ocr_text: str) -> dict[str, str]:
    """把 finding.ocr_text 拆成 ``{target,where,spec,value,raw}``。

    解析失败不抛错：返回 ``{"raw": 原文}``，前端原样展示 —— 复核员看到
    "系统给的证据文本"本身，也好过看到一个空白面板。
    """
    raw = (ocr_text or "").strip()
    if not raw:
        return {}
    match = _SPEC_RE.search(raw)
    if not match:
        return {"raw": raw}
    left = _TRAILING_RE.sub("", raw[:match.start()])
    where = ""
    time_match = _TIME_PREFIX_RE.match(left)
    if time_match:
        where, left = time_match.group("time"), time_match.group("rest")
    left = _PAGE_PREFIX_RE.sub("", left).strip()
    # 矩阵单元格的证据形如 "12:10 残留溶剂: spec=..."；where 单独给出时间，
    # target 只留参数名，便于与 structured_json 的 name 对齐。
    return {
        "target": left,
        "where": where,
        "spec": match.group("spec").strip(),
        "value": match.group("value").strip(),
        "raw": raw,
    }


def _walk_structured(node: Any, depth: int = 0):
    """深度优先收集"像参数字典"的节点（不依赖具体 schema 版本）。

    只读展示用：匹配不到就返回 None，宁可少显示也不猜。
    """
    if depth > _MAX_WALK_DEPTH:
        return
    if isinstance(node, dict):
        name = next(
            (node.get(k) for k in _STRUCT_KEYS if isinstance(node.get(k), str)),
            None,
        )
        has_value = any(k in node for k in _VALUE_KEYS + _SPEC_KEYS)
        if name and has_value:
            yield node
        for key, value in node.items():
            # 矩阵单元格常见形态：``values={"残留溶剂": {"spec":..., "actual":...}}``
            # —— 名称是**父字典的键**，单元格本身没有 name 字段。用键补名，
            # 否则证据面板永远匹配不到基质/时间点表格。
            if (
                isinstance(key, str)
                and isinstance(value, dict)
                and any(k in value for k in _VALUE_KEYS + _SPEC_KEYS)
            ):
                wrapped = dict(value)
                wrapped.setdefault("name", key)
                yield wrapped
            yield from _walk_structured(value, depth + 1)
    elif isinstance(node, list):
        for value in node:
            yield from _walk_structured(value, depth + 1)


def _norm(text: str) -> str:
    return re.sub(r"\s+", "", (text or "")).lower()


def find_structured_value(structured: dict | None,
                          target: str) -> dict | None:
    """在结构化页数据中按参数名找同名字段；找不到返回 None。

    先精确匹配（归一化空白/大小写），再退一步做双向子串匹配。只返回
    展示所需字段，避免把整页 JSON 暴露给前端。
    """
    if not structured or not target:
        return None
    wanted = _norm(target)
    if not wanted:
        return None
    candidates = list(_walk_structured(structured))
    if not candidates:
        return None

    def _name(node: dict) -> str:
        for key in _STRUCT_KEYS:
            if isinstance(node.get(key), str):
                return node[key]
        return ""

    exact = [n for n in candidates if _norm(_name(n)) == wanted]
    loose = [
        n for n in candidates
        if wanted in _norm(_name(n)) or _norm(_name(n)) in wanted
    ]
    hit = (exact or loose)
    if not hit:
        return None
    node = hit[0]
    out: dict[str, Any] = {"name": _name(node)}
    for key in ("unit", "value_source", "in_spec", "key_param", "time",
                "step_no", "operation"):
        if key in node:
            out[key] = node[key]
    for keys, out_key in ((_SPEC_KEYS, "spec"), (_VALUE_KEYS, "value")):
        for key in keys:
            if key in node:
                out[out_key] = node[key]
                break
    return out


def build_evidence_payload(
    finding: dict,
    *,
    structured: dict | None = None,
    region_ref: dict | None = None,
    page_total: int | None = None,
    crop_url: str | None = None,
    reread: list[dict] | None = None,
) -> dict:
    """组装复核页"证据并排"需要的全部只读数据。"""
    values = parse_ocr_values(str(finding.get("ocr_text") or ""))
    structured_hit = find_structured_value(
        structured, values.get("target", "")
    ) if structured else None

    meta = finding.get("aggregate_meta")
    if isinstance(meta, str) and meta:
        try:
            meta = json.loads(meta)
        except (TypeError, ValueError):
            meta = None

    bbox = (region_ref or {}).get("page_bbox")
    crop = None
    if crop_url and isinstance(bbox, (list, tuple)) and len(bbox) == 4:
        crop = {
            "url": crop_url,
            "bbox": [round(float(v), 6) for v in bbox],
            "label": "区域级裁剪（非单元格级）",
        }

    return {
        "finding": {
            key: finding.get(key)
            for key in (
                "id", "page", "type", "severity", "description", "ocr_text",
                "operator", "source", "status", "guard_reason",
                "evidence_strength", "confidence", "corrected_text",
                "reviewer_note",
            )
        },
        "page": {
            "n": finding.get("page"),
            "total": page_total,
        },
        "crop": crop,
        "values": values,
        "structured": structured_hit,
        "aggregate": meta if isinstance(meta, dict) else None,
        "reread": reread or [],
    }
