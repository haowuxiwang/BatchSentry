"""模板规格知识库确认 API（仿 api/settings 子域范式）。

路由注册（main.py include_router + 页面路由）由主会话集成时完成，本模块只声明。
DB 访问：store 函数收同步 sqlite3.Connection，故经 asyncio.to_thread 在
独立短连接上执行（与 app DB 同路径；表结构由启动期 init_schema 保证）。
"""
from __future__ import annotations

import asyncio
import logging
import sqlite3

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from config import config
from core.template_spec import store

logger = logging.getLogger(__name__)
router = APIRouter(tags=["templates"])

#: POST 允许的人工操作（needs_review 由抽取器写入，人工只做 确认/停用/退回待定）
_ALLOWED_ACTIONS = {"confirmed", "disabled", "pending"}
_ALLOWED_FILTERS = {"pending", "confirmed", "disabled", "needs_review"}


def _is_local(request: Request | None) -> bool:
    from core.security import is_local_request
    return request is None or is_local_request(request)


def _run_sync(fn, *args):
    """在独立短连接上执行 store 同步函数（线程内运行，不阻塞事件循环）。"""
    def work():
        conn = sqlite3.connect(str(config["app"].database_path))
        try:
            return fn(conn, *args)
        finally:
            conn.close()
    return asyncio.to_thread(work)


def _templates_with_counts(conn: sqlite3.Connection) -> list[dict]:
    templates = store.list_templates(conn)
    counts: dict[int, dict] = {}
    for s in store.list_specs(conn):
        c = counts.setdefault(s["template_id"], {
            "total": 0, "pending": 0, "confirmed": 0,
            "disabled": 0, "needs_review": 0,
        })
        c["total"] += 1
        if s["status"] in c:
            c[s["status"]] += 1
    for t in templates:
        t["spec_counts"] = counts.get(t["id"], {
            "total": 0, "pending": 0, "confirmed": 0,
            "disabled": 0, "needs_review": 0,
        })
    return templates


@router.get("/api/templates")
async def get_templates(request: Request = None):
    """模板列表 + 各状态规格计数。"""
    if not _is_local(request):
        raise HTTPException(status_code=403, detail="仅本机可访问模板规格库")
    templates = await _run_sync(_templates_with_counts)
    return {"templates": templates}


@router.get("/api/templates/specs")
async def get_specs(
    request: Request = None,
    status: str = "",
    template_id: int | None = None,
):
    """规格明细，按 status / template_id 过滤。"""
    if not _is_local(request):
        raise HTTPException(status_code=403, detail="仅本机可访问模板规格库")
    if status and status not in _ALLOWED_FILTERS:
        raise HTTPException(status_code=400, detail=f"非法状态过滤: {status}")
    specs = await _run_sync(
        store.list_specs, status or None, template_id
    )
    return {"specs": specs}


class SpecStatusRequest(BaseModel):
    status: str
    reviewer_note: str = ""


@router.post("/api/templates/specs/{spec_id}/status")
async def set_spec_status(
    spec_id: int, body: SpecStatusRequest, request: Request = None
):
    """人工确认 / 停用 / 退回待定。"""
    if not _is_local(request):
        raise HTTPException(status_code=403, detail="仅本机可操作模板规格库")
    if body.status not in _ALLOWED_ACTIONS:
        raise HTTPException(status_code=400, detail=f"非法操作: {body.status}")
    ok = await _run_sync(
        store.set_spec_status, spec_id, body.status, body.reviewer_note
    )
    if not ok:
        raise HTTPException(status_code=404, detail=f"规格不存在: {spec_id}")
    return {"ok": True, "id": spec_id, "status": body.status}