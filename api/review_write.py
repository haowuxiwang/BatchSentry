"""Review API 写侧 — 复核事件埋点 / finding 裁决 / 页面 OCR 豁免。

自 api/review.py 拆出（God-file ceiling，见 CLAUDE.md）。叶子模块：
只 import db / core，**绝不反向 import api.review**（避免循环）。
路由无 prefix —— 由 api/review.py 的 router（prefix="/api"）include，
include 位置保持原注册顺序（evidence 之后、audit 之前）。

留守 api/review.py 的写端点：suppressions/{id}/revert ——
tests/unit/test_suppression_ledger.py 源码锁定该模块必须含回退端点
与 `suppression_reverted` 审计动作名。

⚠️ 打桩点随函数搬移：并发原子性护栏测试须 patch
`api.review_write.db_lock`（不再是 `api.review.db_lock`）。
"""
import json
import logging
from typing import Annotated, Optional, Any

from fastapi import APIRouter, Body, HTTPException, Form, Request

from db.client import get_db
from db.audit import insert_audit
from core.finding_fingerprint import structured_fingerprint
from core.pipeline import db_lock

logger = logging.getLogger(__name__)
router = APIRouter(tags=["review"])


@router.post("/jobs/{job_id}/review-events")
async def post_review_event(
    job_id: str, payload: dict = Body(...), request: Request = None
):
    """前端复核事件埋点（W2-4）：``evidence_open`` / ``page_view``。

    只回答"复核员是否真的打开过证据、从打开到裁决隔了多久、每页停留多久"，
    **不参与**任何判定。写 audit_log 而不是新表：事件量与裁决同阶，审计链
    已有哈希，无需再造一套存储。时间戳由 ``insert_audit`` 生成，前端无法伪造。
    """
    from core.security import is_local_request
    if request is not None and not is_local_request(request):
        raise HTTPException(403, "Forbidden (non-local request)")
    action = str(payload.get("action") or "")
    if action == "page_view":
        raw_page = payload.get("page")
        if isinstance(raw_page, bool):
            raise HTTPException(400, "page 必须是正整数")
        try:
            page = int(str(raw_page))
        except (TypeError, ValueError):
            raise HTTPException(400, "page 必须是正整数")
        if page < 1:
            raise HTTPException(400, "page 必须是正整数")
        db = await get_db()
        cursor = await db.execute(
            "SELECT id FROM jobs WHERE id = ? AND deleted_at IS NULL", (job_id,)
        )
        if not (await cursor.fetchone()):
            raise HTTPException(404, "Job 不存在")
        detail = json.dumps({"action": action, "page": page}, ensure_ascii=False)
        async with db_lock:
            try:
                await insert_audit(db, job_id, "page_view", detail=detail,
                                   operator="local_user")
                await db.commit()
            except Exception:
                # R141 P1：共享单连接上中途失败必须回滚，否则未决事务会被
                # 锁释放后下一个任意写者的 commit 固化成半写态。
                await db.rollback()
                raise
        return {"ok": True}
    if action != "evidence_open":
        raise HTTPException(400, "仅支持 action=evidence_open / page_view")
    raw_fid = payload.get("finding_id")
    if raw_fid is None:
        raise HTTPException(400, "finding_id 必须是整数")
    try:
        finding_id = int(raw_fid)
    except (TypeError, ValueError):
        raise HTTPException(400, "finding_id 必须是整数")
    db = await get_db()
    cursor = await db.execute(
        "SELECT page FROM findings WHERE id = ? AND job_id = ?",
        (finding_id, job_id),
    )
    row = await cursor.fetchone()
    if not row:
        raise HTTPException(404, "问题记录不存在")
    detail = json.dumps(
        {"action": action, "finding_id": finding_id, "page": row["page"]},
        ensure_ascii=False,
    )
    async with db_lock:
        try:
            await insert_audit(
                db, job_id, "evidence_open", detail=detail, finding_id=finding_id,
                operator="local_user",
            )
            await db.commit()
        except Exception:
            # R141 P1：中途失败回滚，防未决事务被下一个写者的 commit 固化。
            await db.rollback()
            raise
    return {"ok": True}


@router.post("/jobs/{job_id}/findings/{finding_id}")
async def update_finding(
    job_id: str,
    finding_id: int,
    request: Request = None,
    # Annotated 口径：Form 元数据放注解里，Python 默认值是真正的 None。
    # 旧写法 `= Form(default=None)` 在护栏测试直接调用本函数（不经 FastAPI
    # 依赖解析）时，缺省参数会拿到 Form 对象本身 ⇒ len(Form) TypeError /
    # 「无效状态」。HTTP 行为两种写法完全一致。
    status: Annotated[Optional[str], Form()] = None,
    reviewer_note: Annotated[Optional[str], Form()] = None,
    corrected_text: Annotated[Optional[str], Form()] = None,
):
    """Update a finding (confirm/reject/correct).

    Phase 3 fix: parameters use Form() because the review.html frontend posts
    application/x-www-form-urlencoded. Without Form(), FastAPI treats them as
    query params and returns 400 'No fields to update'.
    """
    # 对抗审查（cr-18）：Form 编码为 CORS 简单请求（无 preflight），
    # 恶意网页可跨站篡改 findings 状态/意见，污染 GMP 审计。与上传端点对齐。
    from core.security import is_local_request
    if request is not None and not is_local_request(request):
        raise HTTPException(403, "Forbidden (non-local request)")
    db = await get_db()

    # Validate status value
    valid_statuses = {"confirmed", "rejected", "corrected", "pending"}
    if status and status not in valid_statuses:
        logger.warning(f"[{job_id}] Invalid status update: finding={finding_id} status={status}")
        raise HTTPException(400, f"无效状态: {status}. 只能是 {valid_statuses} 之一")

    # GMP 数据卫生（对抗审查）：复核意见/修正文本无上限会推高 DB 体积，
    # 且多 MB 表单文本经 aiosqlite 单连接无缓冲写入易卡顿。上限 2000 字符。
    _MAX_NOTE_LEN = 2000
    for label, val in (("reviewer_note", reviewer_note), ("corrected_text", corrected_text)):
        if val is not None and len(val) > _MAX_NOTE_LEN:
            raise HTTPException(
                400,
                f"{label} 超过 {_MAX_NOTE_LEN} 字符上限 "
                f"(实际 {len(val)} 字符, 截断示例 {val[:_MAX_NOTE_LEN]!r}...)",
            )

    sets: list[str] = []
    params: list[Any] = []
    if status:
        sets.append("status = ?")
        params.append(status)
    if reviewer_note is not None:
        sets.append("reviewer_note = ?")
        params.append(reviewer_note)
    if corrected_text is not None:
        sets.append("corrected_text = ?")
        params.append(corrected_text)
    if status in ("confirmed", "rejected", "corrected"):
        sets.append("reviewed_at = datetime('now','localtime')")
    elif status == "pending":
        sets.append("reviewed_at = NULL")

    if not sets:
        raise HTTPException(400, "没有需要更新的字段")

    params.extend([finding_id, job_id])

    # P-ADV3 修复：UPDATE findings + INSERT audit_log + commit 必须在 db_lock
    # 内原子执行，与 pipeline 的并发写入共享同一锁，防止 aiosqlite 单连接
    # 上的事务边界被穿插。
    #
    # F4（2026-10-20 实测复现）：读 `old_status` 的 SELECT **也**必须在这把锁里。
    # 此前它在锁外读、锁内写，两个并发 `confirmed` 都读到 `pending`，审计于是写成
    # 两条 `pending → confirmed` —— 终态对，但**审计轨迹错**（21 CFR 11.10(e)：
    # 审计不得给出错误的历史）。护栏：tests/integration/test_finding_update_audit_race.py
    # ⚠️ 不要改成 `UPDATE ... RETURNING status`：实测（sqlite 3.45.1）RETURNING
    # 返回的是**更新后**的值，拿不到 old_status ⇒ 解决不了本条。
    async with db_lock:
        try:
            cursor = await db.execute(
                "SELECT id, status, page, source, type, rule_id, user_rule_id, "
                "reviewer_note, corrected_text FROM findings WHERE id = ? AND job_id = ?",
                (finding_id, job_id),
            )
            row = await cursor.fetchone()
            if not row:
                logger.warning(f"[{job_id}] Finding not found: {finding_id}")
                raise HTTPException(404, "问题记录不存在")

            old_status = row["status"]

            # 阶段③ T3-3：裁决台账（finding_verdicts，schema v24）。
            # rejected 必须带有效理由（本次新 note 或行上既有 note）——在任何写
            # 之前校验，DB CHECK 只是兜底；API 层 400 给复核员可操作的报错。
            # R141 P2：按**生效后的状态**（effective_status）统一校验 —— 仅改
            # note（status=None）作用于已 rejected 行时，同样不得把当前态理由
            # 清空（台账留痕仍在但当前态无理由 = 驳回不可解释）。
            # 台账入账条件不变：仅显式三态裁决（见下方 INSERT 的 if）。
            effective_status = status or old_status
            verdict_note = (reviewer_note if reviewer_note is not None
                            else row["reviewer_note"])
            if effective_status == "rejected" and not str(verdict_note or "").strip():
                raise HTTPException(400, "驳回必须填写理由（reviewer_note 不能为空）")

            action_parts = []
            if status:
                action_parts.append(f"status: {old_status} → {status}")
            if reviewer_note is not None:
                action_parts.append(f"note: '{reviewer_note[:50]}'")
            if corrected_text is not None:
                action_parts.append(f"corrected: '{corrected_text[:50]}'")

            await db.execute(
                f"UPDATE findings SET {', '.join(sets)} WHERE id = ? AND job_id = ?",
                params,
            )
            await insert_audit(
                db, job_id, "finding_update",
                finding_id=finding_id,
                detail="; ".join(action_parts),
                operator="local_user",
            )
            if status in ("confirmed", "rejected", "corrected"):
                # 只增不改的台账：每次裁决各记一行（pending 不入账），消费侧按
                # (job_id, finding_id) 取最新行。与 UPDATE/audit 同一事务提交。
                await db.execute(
                    "INSERT INTO finding_verdicts "
                    "(job_id, finding_id, fingerprint, page, source, type, rule_id, "
                    "user_rule_id, verdict, reviewer_note, corrected_text, origin) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'ui')",
                    (job_id, finding_id, structured_fingerprint(dict(row)),
                     row["page"], row["source"] or "", row["type"],
                     row["rule_id"], row["user_rule_id"], status, verdict_note,
                     corrected_text if corrected_text is not None
                     else row["corrected_text"]),
                )
            await db.commit()
        except Exception:
            # R141 P1：共享单连接上中途失败必须回滚 —— 否则未决事务挂在连接上，
            # 锁释放后下一个任意写者的 commit 会把半写态固化（UPDATE 生效而
            # audit/台账缺失）。HTTPException 也走此路径（校验失败时尚无写，
            # 回滚无副作用）。
            await db.rollback()
            raise

    logger.info(
        f"[{job_id}] Finding update: id={finding_id} "
        f"{old_status}→{status or '(unchanged)'}"
        + (f" note={reviewer_note[:30]!r}" if reviewer_note else "")
        + (f" corrected={corrected_text[:30]!r}" if corrected_text else "")
    )
    return {"ok": True}


@router.post("/jobs/{job_id}/pages/{page}/exemption")
async def set_page_exemption(
    job_id: str,
    page: int,
    request: Request = None,
    reason: Optional[str] = Form(default=None),
    revoke: int = Form(default=0),
):
    """Set or revoke a manual OCR-integrity exemption for a page.

    门禁 2（docs/OCR_GOLDEN_CORPUS.md）：每页必须 integrity=ok 或带有人工
    确认的豁免及原因。复核者对照 PDF 原图确认该页可接受后，在此记录
    豁免原因 — 写入 page_cache.ocr_diagnostics.exemption，GMP 可追溯
    （audit_log 记录 action=ocr_exemption / ocr_exemption_revoke）。
    """
    # 与 finding 更新一致：is_local_request 防 CSRF。
    from core.security import is_local_request
    if request is not None and not is_local_request(request):
        raise HTTPException(403, "Forbidden (non-local request)")
    _MAX_REASON_LEN = 500
    if not revoke:
        if not reason or not reason.strip():
            raise HTTPException(400, "豁免原因不能为空")
        if len(reason) > _MAX_REASON_LEN:
            raise HTTPException(
                400,
                f"豁免原因超过 {_MAX_REASON_LEN} 字符上限（实际 {len(reason)}）",
            )
    db = await get_db()
    # F3-b（2026-10-20 实测复现）：读-改-写必须在**同一临界区**。
    # 此前 SELECT 在锁外，UPDATE 写回的是**锁外读到的那份副本** ⇒ 中间任何写者
    # 刚写进这一行的内容会被整份覆盖；而 `self_heal._rotation_heal` 就是这样的
    # 写者（且它根本不拿锁）。后果：设了豁免再自愈 ⇒ 豁免没了；反过来 ⇒ 自愈
    # 诊断没了。护栏：tests/integration/test_page_exemption_atomicity.py
    # 注：审计在这里必须用裸 INSERT —— `_audit_log` 自取 db_lock（非重入）。
    async with db_lock:
        try:
            cursor = await db.execute(
                "SELECT ocr_diagnostics FROM page_cache WHERE job_id = ? AND page = ?",
                (job_id, page),
            )
            row = await cursor.fetchone()
            if not row:
                raise HTTPException(404, "页面不存在")

            diag_str = row["ocr_diagnostics"] or "{}"
            try:
                diag = json.loads(diag_str) if isinstance(diag_str, str) else {}
            except json.JSONDecodeError:
                diag = {}
            if not isinstance(diag, dict):
                diag = {}

            if revoke:
                had = "exemption" in diag
                diag.pop("exemption", None)
                if not had:
                    raise HTTPException(400, "该页面没有已记录的豁免")
            else:
                # 上文 650-657 已保证非 revoke 分支 reason 非空
                assert reason is not None
                diag["exemption"] = {
                    "reason": reason.strip()[: _MAX_REASON_LEN],
                    "created_at": __import__("time").strftime("%Y-%m-%d %H:%M:%S"),
                }

            await db.execute(
                "UPDATE page_cache SET ocr_diagnostics = ? WHERE job_id = ? AND page = ?",
                (json.dumps(diag, ensure_ascii=False), job_id, page),
            )
            action = "ocr_exemption_revoke" if revoke else "ocr_exemption"
            detail = (
                f"page={page} 撤销豁免"
                if revoke
                else f"page={page} reason={(reason or '').strip()[:100]!r}"
            )
            await insert_audit(db, job_id, action, detail=detail,
                               operator="local_user")
            await db.commit()
        except Exception:
            # R141 P1：中途失败回滚，防未决事务被下一个写者的 commit 固化。
            # HTTPException（404/400）也走此路径：此前无写，回滚无副作用。
            await db.rollback()
            raise
    logger.info(
        f"[{job_id}] Page exemption {'revoked' if revoke else 'set'}: page={page}"
    )
    return {"ok": True, "exemption": diag.get("exemption")}