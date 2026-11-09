"""复核页 — 单页 OCR 原文 / 结构化数据 / 测量矩阵读接口。

从 `api/review.py` 拆出（TODO 0-86）：只读 page_cache，不参与裁决写路径。
"""
from __future__ import annotations

import json

from fastapi import APIRouter, HTTPException, Request

from db.client import get_db

router = APIRouter(tags=["review"])


@router.get("/jobs/{job_id}/pages/{page}")
async def get_page(job_id: str, page: int, request: Request = None):
    """Get raw OCR HTML and structured data for a page.

    全项目唯一单页数据端点（jobs.py 曾有一个路径冲突的 get_page_data
    死端点，已合并删除）。structured 返回完整 JSON，前端自行提取
    overall_confidence / _parse_error（review.js updatePageLevelUI）。
    """
    # P2-1: GET 读端点守卫统一
    from core.security import is_local_request
    if request is not None and not is_local_request(request):
        raise HTTPException(403, "Forbidden (non-local request)")
    db = await get_db()
    cursor = await db.execute(
        "SELECT raw_html, ocr_diagnostics, structured_json FROM page_cache WHERE job_id = ? AND page = ?",
        (job_id, page),
    )
    row = await cursor.fetchone()
    if not row:
        raise HTTPException(404, "Page not found")
    # 对抗审查(cr-6): structured_json 可能非 JSON（旧版本/手动编辑），
    # 直接 json.loads 会让 review 页 500；与 jobs.get_page_data 一致降级。
    try:
        structured = json.loads(row["structured_json"]) if row["structured_json"] else None
    except json.JSONDecodeError:
        structured = None
    try:
        ocr_diagnostics = json.loads(row["ocr_diagnostics"]) if row["ocr_diagnostics"] else None
    except json.JSONDecodeError:
        ocr_diagnostics = None
    return {
        "job_id": job_id,
        "page": page,
        "raw_html": row["raw_html"],
        "ocr_diagnostics": ocr_diagnostics,
        "structured": structured,
    }


@router.get("/jobs/{job_id}/pages/{page}/measurements")
async def get_page_measurements(job_id: str, page: int, request: Request = None):
    """Return measurement matrix for rendering on review page (Phase 3).

    Extracts all step[].measurements[] from the page's structured_json so the
    review template can render a time × column table with in_spec cell colors.
    """
    # P2-1: GET 读端点守卫统一 — 守卫必须在 DB 查询之前（其余端点均前置；
    # 后置会让非本地请求先触发查询，且 404 先于 403 泄露页存在性）
    from core.security import is_local_request
    if request is not None and not is_local_request(request):
        raise HTTPException(403, "Forbidden (non-local request)")
    db = await get_db()
    cursor = await db.execute(
        "SELECT structured_json FROM page_cache WHERE job_id = ? AND page = ?",
        (job_id, page),
    )
    row = await cursor.fetchone()
    if not row:
        raise HTTPException(404, "Page not found")
    # 对抗审查(cr-6): 同 get_page_data — 非 JSON 的 structured_json 降级为空。
    try:
        data = json.loads(row["structured_json"]) if row["structured_json"] else {}
    except json.JSONDecodeError:
        data = {}
    measurements = []
    column_set: dict[str, None] = {}  # ordered set of column names
    for step in data.get("steps", []) or []:
        for m in step.get("measurements", []) or []:
            values = m.get("values") or {}
            for col in values.keys():
                column_set.setdefault(col, None)
            measurements.append({
                "step_no": step.get("step_no"),
                "time": m.get("time"),
                "values": values,
            })
    return {
        "page": page,
        "columns": list(column_set.keys()),
        "measurements": measurements,
        "count": len(measurements),
    }
