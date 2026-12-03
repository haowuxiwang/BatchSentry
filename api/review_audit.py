"""复核页 — 审计追踪 / LLM 调用台账 / 归档台账读接口。

从 `api/review.py` 拆出（TODO 0-86）：三个端点都是只读台账，与复核工作集
（findings / suppressions / exemption）的写路径无关。
"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, HTTPException, Request

from db.audit import verify_audit_chain
from db.client import get_db

router = APIRouter(tags=["review"])


@router.get("/audit/verify")
async def verify_audit(request: Request = None):
    """整库审计追踪哈希链校验（TODO 0-88）。

    按 `id ASC` 重算每一行的 SHA-256：任何改写、插入、删行、断链都会定位到
    **第一处**异常行（``first_bad_id``）。这是 GMP 审计追踪"可验证"的实现
    —— 链只证明"自写入以来未被改动"，不证明写入时的业务判断正确。

    ⚠️ 只读、**不修复**：断链可能由失败事务回滚造成，也可能是篡改，必须
    人工确认；自动重算/重排会直接销毁证据。GET 本地守卫与其他读端点一致。
    """
    from core.security import is_local_request
    if request is not None and not is_local_request(request):
        raise HTTPException(403, "Forbidden (non-local request)")
    db = await get_db()
    return await verify_audit_chain(db)


async def _llm_usage_summary(db, job_id: str) -> dict:
    """本次任务的全部 LLM 调用 / Token 用量汇总（TODO 0-86①）。

    **刻意不共用 entries 的 `limit`**：limit 只截断逐条列表，汇总必须覆盖
    全部行。否则「看了 200 条以为只花了 5 万 token、实际花了 50 万」——
    成本可见性会变成假结论。

    Token 求和保留 NULL（不 COALESCE 成 0）：调用失败 / 上游未返回用量时
    是「没记录」，不是「用了 0」。前端显示 `—`。失败的调用仍计入 `calls`，
    并单独计入 `failed` —— 失败也是一次调用。
    """
    cursor = await db.execute(
        "SELECT COUNT(*) AS calls,"
        " SUM(CASE WHEN success = 1 THEN 1 ELSE 0 END) AS ok,"
        " SUM(prompt_tokens) AS prompt_tokens,"
        " SUM(completion_tokens) AS completion_tokens,"
        " SUM(total_tokens) AS total_tokens"
        " FROM llm_call_audit WHERE job_id = ?",
        (job_id,),
    )
    row = await cursor.fetchone()
    calls = int((row["calls"] if row else 0) or 0)
    ok = int((row["ok"] if row else 0) or 0)

    def _tok(key: str) -> Optional[int]:
        v = row[key] if row else None
        return None if v is None else int(v)

    # by_model：按 token 总量倒序（NULL 在 SQLite DESC 下自然排在末尾），
    # 同量再按调用次数、provider/model 名排序 —— 保证同样数据每次顺序一致。
    cursor = await db.execute(
        "SELECT provider, model, COUNT(*) AS calls,"
        " SUM(prompt_tokens) AS prompt_tokens,"
        " SUM(completion_tokens) AS completion_tokens,"
        " SUM(total_tokens) AS total_tokens"
        " FROM llm_call_audit WHERE job_id = ?"
        " GROUP BY provider, model"
        " ORDER BY total_tokens DESC, calls DESC, provider ASC, model ASC",
        (job_id,),
    )
    by_model_rows = await cursor.fetchall()
    by_model = []
    for r in by_model_rows:
        item = dict(r)
        for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
            if item.get(key) is not None:
                item[key] = int(item[key])
        by_model.append(item)

    return {
        "calls": calls,
        "success": ok,
        "failed": calls - ok,
        "prompt_tokens": _tok("prompt_tokens"),
        "completion_tokens": _tok("completion_tokens"),
        "total_tokens": _tok("total_tokens"),
        "by_model": by_model,
    }


@router.get("/jobs/{job_id}/llm_audit")
async def get_llm_audit_log(job_id: str, limit: int = 100, request: Request = None):
    """Get LLM call audit log for a job (Phase 7 GMP traceability).

    Returns every LLM call made during this job's pipeline run, including
    provider / model / prompt_version / token usage / latency / success.
    Used to answer "which model version produced this finding?".

    `summary` 是**全量**聚合（不受 `limit` 影响）：复核员先看总量，再往下
    看逐条调用明细。`limit` 仍只作用于 `entries`。
    """
    # P2-1: GET 读端点守卫统一
    from core.security import is_local_request
    if request is not None and not is_local_request(request):
        raise HTTPException(403, "Forbidden (non-local request)")
    db = await get_db()
    cursor = await db.execute(
        "SELECT * FROM llm_call_audit WHERE job_id = ? ORDER BY id ASC LIMIT ?",
        (job_id, limit),
    )
    rows = list(await cursor.fetchall())
    return {
        "entries": [dict(r) for r in rows],
        "count": len(rows),
        "summary": await _llm_usage_summary(db, job_id),
    }


@router.get("/jobs/{job_id}/archived_findings")
async def get_archived_findings(
    job_id: str, limit: int = 100, offset: int = 0, request: Request = None
):
    """重分析前的 findings 归档台账（TODO 0-53）。

    `findings_archive` 自 v14（0-44）起一直在写 —— `review -> retry` 的"全量
    重新分析"会先把已裁决行搬进来再删工作集（`api/jobs/actions.py`），
    `core/pipeline/stage3.py` 的 LLM 层重算也会归档。但**没有任何读接口**：
    GMP 要求"记录可追溯"，只写不读等于把台账锁进保险柜。

    ⚠️ 路径必须是 `/archived_findings`，**不能**叫 `/findings_archive`：
    同文件的 `GET /jobs/{job_id}/findings/{finding_id}` 先注册，而
    `finding_id: int` 会把 `findings_archive` 当路径参数解析 ⇒ 422
    （既不 404 也不落到本函数）。换个不以 `findings/` 开头的段名是零风险解法。

    只读：不写库、不写审计（读台账不是数据变更）。
    """
    # P2-1: GET 读端点守卫统一
    from core.security import is_local_request
    if request is not None and not is_local_request(request):
        raise HTTPException(403, "Forbidden (non-local request)")
    # 上限 500：一次 200 条已够复核页看，但别让 `?limit=999999` 拉爆响应
    limit = max(1, min(int(limit), 500))
    offset = max(0, int(offset))
    db = await get_db()
    cursor = await db.execute(
        "SELECT COUNT(*) AS n FROM findings_archive WHERE job_id = ?", (job_id,)
    )
    row = await cursor.fetchone()
    total = int((row["n"] if row else 0) or 0)
    cursor = await db.execute(
        "SELECT archive_id, finding_id, page, type, severity, description,"
        " status, reviewer_note, corrected_text, source, rule_id, created_at,"
        " reviewed_at, archived_at, archive_reason"
        " FROM findings_archive WHERE job_id = ?"
        " ORDER BY archive_id DESC LIMIT ? OFFSET ?",
        (job_id, limit, offset),
    )
    rows = list(await cursor.fetchall())
    return {"entries": [dict(r) for r in rows], "count": len(rows), "total": total}
