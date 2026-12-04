"""fail-closed 规格抽取 —— LLM 可注入，逐条证据校验，绝不丢弃存疑条目。

三道校验（任一不过 → needs_review + review_reason，留给人工确认）：
1. spec_raw 必须能被规格解析权威 ``_parse_spec`` 解析；
2. evidence 去空白后必须是页文本去空白后的子串（逐字连续片段）；
3. spec_raw 中所有数字 token 必须出现在 evidence 中（防"引真文编假数"）。

LLM 返回非法结构 / 抛异常 → 返回 []（logger.warning），不猜。
"""
from __future__ import annotations

import logging
import re

from core.rules.parsing import _parse_spec

logger = logging.getLogger(__name__)

_WS_RE = re.compile(r"\s+")
_NUM_TOKEN_RE = re.compile(r"\d+(?:\.\d+)?")

SYSTEM_PROMPT = """你是制药批记录空白模板的规格抽取器。输入是一页模板文本（可能来自 OCR，\
数字中间可能被插入空格）。

任务：只抽取页面上**印刷的参数要求范围**（岗位操作指导 / 工艺参数栏里印好的数值要求，\
如区间、上限、下限、±公差）。不要抽取记录栏里的空白待填项，不要抽取表格表头、\
页码、版本号、日期、设备编号等非参数数字。

输出 JSON（不要输出其他内容）：
{"specs": [{"param_name": "参数名", "spec_raw": "规格原文（去掉 OCR 插入的空格）", \
"unit": "单位（没有则空串）", "record_field": "对应记录栏位名（没有则空串）", \
"critical": false, "evidence": "页文本中的逐字连续片段"}]}

硬性要求：
- evidence 必须是输入页文本中**逐字连续**的片段（包含该规格及其上下文），禁止改写；
- spec_raw 中的每个数字都必须原样出现在 evidence 里，禁止推测、换算或编造任何数字；
- 参数名带下划线（关键工艺参数）或 ★（质量控制点）标记时 critical=true，否则 false；
- 本页抽不到任何印刷规格时输出 {"specs": []}。"""


def _validate_spec(spec: dict, page_text: str) -> tuple[bool, str]:
    """逐条校验。返回 (ok, reason)；ok=True 时 reason 为空串。"""
    if not isinstance(spec, dict):
        return False, "invalid_item"
    raw = spec.get("spec_raw")
    if _parse_spec(raw if isinstance(raw, str) else None) is None:
        return False, "unparseable"
    ev = _WS_RE.sub("", str(spec.get("evidence") or ""))
    page = _WS_RE.sub("", str(page_text or ""))
    if not ev or ev not in page:
        return False, "evidence_not_found"
    for tok in _NUM_TOKEN_RE.findall(_WS_RE.sub("", str(raw))):
        if tok not in ev:
            return False, "number_not_in_evidence"
    return True, ""


async def extract_page_specs(
    page_text: str,
    *,
    page_no: int,
    file_code: str,
    version: str,
    llm,
    audit_ctx: dict | None = None,
) -> list[dict]:
    """抽取一页的印刷规格。llm 为注入对象（真实 LLMClient / 测试 fake）。

    返回条目含 status=pending（校验通过）或 needs_review（校验未过，
    附 review_reason）。needs_review 条目**绝不丢弃**，留给人工确认。
    """
    try:
        result = await llm.chat_json(
            SYSTEM_PROMPT, page_text,
            max_tokens=4000, temperature=0.1, audit_ctx=audit_ctx,
        )
    except Exception as e:
        logger.warning("模板规格抽取失败 page=%s: %s", page_no, e)
        return []
    if not isinstance(result, dict) or not isinstance(result.get("specs"), list):
        logger.warning("模板规格抽取返回非法结构 page=%s: %r", page_no, type(result))
        return []

    out: list[dict] = []
    for item in result["specs"]:
        ok, reason = _validate_spec(item, page_text)
        if not isinstance(item, dict):
            logger.warning("模板规格条目非 dict，跳过 page=%s: %r", page_no, item)
            continue
        out.append({
            "page": page_no,
            "file_code": file_code,
            "version": version,
            "param_name": str(item.get("param_name") or ""),
            "spec_raw": str(item.get("spec_raw") or ""),
            "unit": str(item.get("unit") or ""),
            "record_field": str(item.get("record_field") or ""),
            "critical": bool(item.get("critical")),
            "evidence": str(item.get("evidence") or ""),
            "status": "pending" if ok else "needs_review",
            "review_reason": "" if ok else reason,
        })
    return out