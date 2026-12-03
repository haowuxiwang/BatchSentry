"""Job lifecycle actions — cancel / retry / archive / unarchive / delete."""
from __future__ import annotations

import logging
from pathlib import Path

from fastapi import HTTPException, Request

from config import config
from db.client import get_db
from db.audit import insert_audit
from api.jobs import router
from api.jobs.page_image import _invalidate_pdf_doc

logger = logging.getLogger(__name__)

@router.post("/{job_id}/cancel")
async def cancel_job(job_id: str, request: Request = None):
    """Cancel a running job."""
    # Runtime resolution — tests monkeypatch api.jobs.{transition_status,
    # InvalidTransitionError}.
    from api.jobs import InvalidTransitionError, transition_status
    # 对抗审查（cr-18）：cancel/retry/archive/unarchive 为无请求体 POST
    # （CORS 简单请求，恶意网页可跨站触发），补齐 is_local_request 守卫
    # 与上传端点（cr-13）对齐。request=None 时跳过（单元测试直调场景）。
    from core.security import is_local_request
    if request is not None and not is_local_request(request):
        raise HTTPException(403, "Forbidden (non-local request)")
    db = await get_db()
    try:
        await transition_status(db, job_id, "cancelling", "用户请求取消")
        logger.info(f"[{job_id}] Cancel requested by user")
    except InvalidTransitionError as e:
        logger.warning(f"[{job_id}] Cancel blocked: {e}")
        raise HTTPException(400, str(e))
    return {"ok": True, "status": "cancelling"}

@router.post("/{job_id}/retry")
async def retry_job(job_id: str, request: Request = None):
    """Retry a failed or cancelled job from where it left off."""
    # Runtime resolution — tests monkeypatch api.jobs.{Path,
    # _ACTIVE_STATUSES, _MAX_CONCURRENT_JOBS, db_lock, launch_pipeline,
    # InvalidTransitionError}.
    from api.jobs import (
        Path,
        _ACTIVE_STATUSES,
        _MAX_CONCURRENT_JOBS,
        InvalidTransitionError,
        _count_active_jobs,
        db_lock,
        launch_pipeline,
    )
    # cr-18: CSRF 守卫（retry 会真实启动 pipeline 消耗 OCR/LLM 配额）。
    from core.security import is_local_request
    if request is not None and not is_local_request(request):
        raise HTTPException(403, "Forbidden (non-local request)")
    db = await get_db()
    cursor = await db.execute(
        "SELECT * FROM jobs WHERE id = ? AND deleted_at IS NULL", (job_id,))
    job = await cursor.fetchone()
    if not job:
        raise HTTPException(404, "任务不存在")

    # Concurrency guard: retry must respect MAX_CONCURRENT_JOBS like upload.
    # Without this, mass-retrying failed jobs spawns unbounded pipelines,
    # defeating the memory protection (OCR results held in RAM per job).
    #
    # P1-1（对抗审查）：配额 COUNT 与 `pending` 迁移必须在**同一临界区**内
    # 完成。旧实现在锁内只做 COUNT、出锁后才 transition —— 两个并发 retry
    # 可以各自读到"未超限"再各自迁移，上限形同虚设（与 upload B2-7 同源
    # 的 TOCTOU）。迁移改用 `_transition_status_unlocked`：`transition_status`
    # **自取** `db_lock`，而该锁**非重入**，已持锁时调它必然永久挂住。
    # PDF 存在性检查一并挪入：它必须在迁移**之前**判定 —— 否则缺 PDF 的
    # job 会先被写成 `pending` 再 400，留下"无 task 的无终态黑洞"。
    try:
        from core.pipeline import _transition_status_unlocked
        async with db_lock:
            active_count = await _count_active_jobs(db, _ACTIVE_STATUSES)
            if active_count >= _MAX_CONCURRENT_JOBS:
                raise HTTPException(
                    409,
                    f"已有 {active_count} 个任务在处理中，上限为 {_MAX_CONCURRENT_JOBS}。请等待完成或取消后再试。",
                )
            if not job["pdf_path"] or not Path(job["pdf_path"]).exists():
                raise HTTPException(400, "PDF 文件不存在于磁盘")
            await _transition_status_unlocked(
                db, job_id, "pending", f"从 {job['status']} 重试")

        # 0-55（对抗审查 F2-3.2）：从「清错误信息」到「commit」必须**整体**在
        # db_lock 内 —— 一次 commit 只保证"这一次提交原子"，**不**保证"中间没有
        # 别人的提交插进来"。aiosqlite 是单连接，并发协程共用它；不持锁时可能出现
        # 「归档已插入、删除还没执行」的**持久化**中间态（GMP 追溯最怕的那类）。
        # ⚠️ 锁内不得调 `_audit_log()`（同样自取锁）：审计只能用裸 INSERT。
        async with db_lock:
            # 清除上次的 error_message，避免 review 页面残留旧的错误提示
            # （recover_stuck_jobs / 之前失败会写入 error_message，重试应视为全新尝试）
            #
            # #147：`failed_pages` 与三个阶段耗时**必须一起清**。原先这里只清
            # error_message / finished_at，而 `failed_pages` 要等 Stage 3 的终态
            # UPDATE 才被覆盖 ⇒ 重跑期间（OCR + 逐页分析可能几十分钟）复核页、
            # 任务列表、报告一直在展示**上一轮**的失败页：用户刚点重试就看到
            # "2 页失败"，无法分辨那是旧结果还是本次新失败（GMP 审阅下这是
            # 错误陈述）。阶段耗时同理 —— 新一次运行还没产生计时，留着旧值
            # 就是谎报。
            #
            # 清空逻辑与 `core/pipeline/engine.py::reset_run_state` 同源（列集合
            # 由 `test_r123_failure_state_reset.py` 的两条行为用例锁死），但这里
            # 不能直接调它：retry 要求"清空"与"归档/删除 findings"在**同一次
            # commit**（0-55），而审计在锁内只能用裸 INSERT（`_audit_log` 自取
            # db_lock，非重入）。`job` 是 transition 之前的快照 ⇒ 正好是旧值。
            from core.pipeline.engine import format_reset_detail, reset_run_state
            stale = await reset_run_state(db, job_id)
            if stale:
                await insert_audit(
                    db, job_id, "retry_reset",
                    detail=format_reset_detail(stale),
                    operator="local_user",
                )
            # P1-6: review → pending = 全量重新分析。review 是完整终态，其分析
            # 产物（findings + structured_json）代表上一次完整结果 — 用户重试
            # 的意图是"重新分析"而非"补页"（补页是 partial_review 的语义）。
            # 保留 raw_html（OCR 缓存），Stage 1 走 stage1_skipped 复用路径，
            # 不重复消耗 OCR 配额；清空后 Stage 2 全量重新提取、Stage 3 重跑规则。
            if job["status"] == "review":
                # 0-44（对抗审查 F1）：删之前先归档。
                # "全量重新分析"不等于"把人工裁决扔掉"——已裁决行的 reviewer_note /
                # reviewed_at / corrected_text 必须先搬进 findings_archive，否则一次
                # 常规工作流动作就造成**不可重建**的丢失（GMP：记录可追溯）。
                # 归档与删除在**同一把锁、同一次 commit** 内（0-55 起显式持锁；
                # 此前只靠"都在 commit 之前"，但别人的 commit 会插进来）⇒ 不会
                # 出现"删了没归档"的持久化中间态。
                #
                # ⚠️ 同仓**另一处口径**：`core/pipeline/stage3.py` 只删「LLM 生成且待审」
                # （rule 行靠 UNIQUE 去重即可，已裁决保留）。两者**故意不同**：那边只重算
                # LLM 层，这边是整份分析作废重来 ⇒ **改任一处都要先看另一处**。
                cur = await db.execute(
                    "SELECT status, COUNT(*) AS n FROM findings WHERE job_id = ? "
                    "GROUP BY status",
                    (job_id,),
                )
                dist = {r["status"] or "pending": int(r["n"]) for r in await cur.fetchall()}
                total = sum(dist.values())
                if total:
                    await db.execute(
                        "INSERT INTO findings_archive ("
                        " finding_id, job_id, page, type, severity, description, ocr_text,"
                        " operator, reviewer_note, status, corrected_text, source,"
                        " user_rule_id, rule_id, gmp_basis, kb_refs, confidence, raw_type, guard_reason,"
                        " created_at, reviewed_at, archive_reason"
                        ") SELECT id, job_id, page, type, severity, description, ocr_text,"
                        " operator, reviewer_note, status, corrected_text, source,"
                        " user_rule_id, rule_id, gmp_basis, kb_refs, confidence, raw_type, guard_reason,"
                        " created_at, reviewed_at, ?"
                        " FROM findings WHERE job_id = ?",
                        ("review_retry_full_reanalysis", job_id),
                    )
                await db.execute("DELETE FROM findings WHERE job_id = ?", (job_id,))
                await db.execute(
                    "UPDATE page_cache SET structured_json = NULL, analyzed_at = NULL "
                    "WHERE job_id = ? AND raw_html IS NOT NULL",
                    (job_id,),
                )
                # 审计必须**可重建**：条数 + 状态分布，而不是固定文案。
                # 只有固定文案时，事后无法回答"清空前有几条被确认过、驳回理由是什么"。
                dist_txt = ("、".join(f"{k}={v}" for k, v in sorted(dist.items()))
                            if dist else "无")
                await insert_audit(
                    db, job_id, "analysis_reset",
                    detail=(f"从 review 重试：归档并清空 findings {total} 条（{dist_txt}）"
                            f"与结构化分析（全量重新分析，保留 OCR 缓存）"),
                    operator="local_user",
                )
            await db.commit()
        logger.info(f"[{job_id}] Retry requested from status={job['status']}")
    except InvalidTransitionError as e:
        logger.warning(f"[{job_id}] Retry blocked: {e}")
        raise HTTPException(400, str(e))

    # #142：launch 必须包在 try 里 —— 否则 create_task 失败（无运行中事件循环
    # 等）会让端点抛异常，而 job 已被写成 `pending` 且注册表无 task ⇒
    # 无终态黑洞（看门狗不监视"pending 且无活 task"，启动恢复只认跨进程孤儿，
    # SSE 只认终态）⇒ 界面无限转圈且无提示。失败即刻转 error + 审计。
    try:
        launch_pipeline(job_id, job["pdf_path"])
    except Exception as e:
        logger.error(f"[{job_id}] launch_pipeline failed on retry: {e!r}", exc_info=True)
        from api.jobs import mark_launch_failed
        await mark_launch_failed(job_id, e)
        raise HTTPException(500, "重试已受理但流水线启动失败，请再次重试")
    return {"ok": True, "status": "pending"}

@router.post("/{job_id}/archive")
async def archive_job(job_id: str, keep_pdf: bool = True, request: Request = None):
    """归档 job — 标记为已归档，从前端列表隐藏，但保留数据用于审计。

    Args:
        keep_pdf: True（默认）保留 PDF 用于审计追溯；False 删除 PDF 释放磁盘。
                  数据库记录始终保留。
    """
    # Runtime resolution — tests monkeypatch api.jobs.{_ACTIVE_STATUSES,
    # transition_status, InvalidTransitionError}.
    from api.jobs import _ACTIVE_STATUSES, InvalidTransitionError, transition_status
    # cr-18: CSRF 守卫。
    from core.security import is_local_request
    if request is not None and not is_local_request(request):
        raise HTTPException(403, "Forbidden (non-local request)")
    db = await get_db()
    # 状态机健壮性（Round 3 审计）：归档 = 已完成任务的存档。运行中的 job
    # （pipeline 正持有，会继续向 DB 写入并尝试状态转换）若被归档，pipeline
    # 末尾的 transition 会撞 InvalidTransitionError 并把 job 强改 error —
    # 状态错乱且用户困惑。与 delete_job 的 _ACTIVE_STATUSES 拒绝对齐。
    cursor = await db.execute(
        "SELECT status FROM jobs WHERE id = ? AND deleted_at IS NULL", (job_id,))
    row = await cursor.fetchone()
    if not row:
        raise HTTPException(404, "任务不存在")
    if row["status"] in _ACTIVE_STATUSES:
        logger.warning(
            f"[{job_id}] Archive blocked: job is active (status={row['status']})"
        )
        raise HTTPException(
            409,
            f"任务正在处理中（状态: {row['status']}），请等待进入复核/终态后再归档。",
        )
    try:
        await transition_status(db, job_id, "archived", "用户归档")
        logger.info(f"[{job_id}] Archived by user (keep_pdf={keep_pdf})")
    except InvalidTransitionError as e:
        logger.warning(f"[{job_id}] Archive blocked: {e}")
        raise HTTPException(400, str(e))

    # 可选：归档时删除 PDF 释放磁盘（数据库记录保留）
    if not keep_pdf:
        cursor = await db.execute(
            "SELECT pdf_path FROM jobs WHERE id = ? AND deleted_at IS NULL",
            (job_id,),
        )
        row = await cursor.fetchone()
        if row and row["pdf_path"]:
            pdf = Path(row["pdf_path"])
            output_root = Path(config["app"].output_dir).resolve()
            try:
                job_dir = pdf.parent.resolve()
                job_dir.relative_to(output_root)
                # 对抗审查(cr-8): 纵深防御 — pdf_path 恰为 output 根时
                # relative_to 返回 '.' 通过校验，rmtree 会删除全部 job 目录
                if job_dir == output_root or job_dir.name != job_id:
                    logger.warning(
                        f"[{job_id}] Archive PDF cleanup skipped (unsafe path: {job_dir})"
                    )
                elif pdf.exists():
                    import shutil
                    # 对抗审查（P1-3）：归档删除 PDF 前必须先失效
                    # _get_pdf_doc 的 fitz 文档句柄缓存 — 用户在 review 页
                    # 预览过该 PDF 后缓存句柄持有文件锁（Windows），
                    # rmtree(ignore_errors=True) 静默失败 → "删除 PDF"实际
                    # 未删除（GMP 数据卫生 + 磁盘不释放）。delete_job 已有
                    # 此调用（jobs.py:1069），归档路径此前漏了。
                    _invalidate_pdf_doc(job_id)
                    shutil.rmtree(job_dir, ignore_errors=True)
                    logger.info(f"[{job_id}] Archived + PDF removed: {job_dir}")
            except (ValueError, RuntimeError) as e:
                logger.warning(f"[{job_id}] Archive PDF cleanup skipped (path check): {e}")

    return {"ok": True, "status": "archived"}

@router.post("/{job_id}/unarchive")
async def unarchive_job(job_id: str, request: Request = None):
    """取消归档 — 恢复到 review 状态。"""
    # Runtime resolution — tests monkeypatch api.jobs.{Path,
    # transition_status, InvalidTransitionError}.
    from api.jobs import Path, InvalidTransitionError, transition_status
    # cr-18: CSRF 守卫。
    from core.security import is_local_request
    if request is not None and not is_local_request(request):
        raise HTTPException(403, "Forbidden (non-local request)")
    db = await get_db()
    # 对抗审查(cr-9): 归档时 keep_pdf=False 会删除 PDF，恢复后 review 页
    # PDF 预览 404、retry 报"PDF file not found"。无 PDF 的 job 允许恢复
    # 查看 findings（数据仍完整），但给出明确提示由前端展示。
    cursor = await db.execute(
        "SELECT pdf_path FROM jobs WHERE id = ? AND deleted_at IS NULL", (job_id,))
    row = await cursor.fetchone()
    pdf_missing = bool(row and (not row["pdf_path"] or not Path(row["pdf_path"]).exists()))
    try:
        await transition_status(db, job_id, "review", "用户取消归档")
        logger.info(f"[{job_id}] Unarchived by user (pdf_missing={pdf_missing})")
    except InvalidTransitionError as e:
        logger.warning(f"[{job_id}] Unarchive blocked: {e}")
        raise HTTPException(400, str(e))
    return {"ok": True, "status": "review", "pdf_missing": pdf_missing}

@router.delete("/{job_id}")
async def delete_job(job_id: str, keep_pdf: bool = False, request: Request = None):
    """删除 job — **软删除** jobs 行 + 物理删除分析产物与 PDF 文件（0-18）。

    生产环境清理必需，避免数据无限累积；但 GMP 要求"删除"这一动作本身与
    既有的审计追踪都必须留得住，所以这里**不**销毁 `audit_log` /
    `llm_call_audit`（用户拍板：软删除 + 审计行永不删）。

    Args:
        keep_pdf: True 时保留 PDF 原文件（用于审计），False 时一并删除
    """
    # P2-1: DELETE 破坏性端点守卫（与 cancel/archive 等统一）。
    # request=None 时跳过守卫（单元测试直接调用路径）。
    # Runtime resolution — tests monkeypatch api.jobs.{_ACTIVE_STATUSES, db_lock}.
    from api.jobs import (
        _ACTIVE_STATUSES,
        db_lock,
    )
    from core.security import is_local_request
    if request is not None and not is_local_request(request):
        raise HTTPException(403, "Forbidden (non-local request)")
    import shutil

    db = await get_db()
    cursor = await db.execute(
        "SELECT pdf_path, status, filename FROM jobs "
        "WHERE id = ? AND deleted_at IS NULL",
        (job_id,),
    )
    row = await cursor.fetchone()
    if not row:
        raise HTTPException(404, "任务不存在")

    # 安全检查：拒绝删除正在运行的 job。运行中的 pipeline task 仍会
    # 向 DB / 文件系统写入，强行删除会留下孤儿 task 与不一致状态。
    # 用户应先 cancel 等待终态后再删除。
    if row["status"] in _ACTIVE_STATUSES:
        logger.warning(
            f"[{job_id}] Delete blocked: job is active (status={row['status']})"
        )
        if row["status"] == "cancelling":
            # P1-2: 文案与实现一致 — 单次 LLM 调用最长 240s（4 分钟），
            # 取消检查点位于调用之间，取消后还需等当前调用自然结束
            msg = "任务正在取消中，请等待当前 LLM 调用结束（最长约 4 分钟）后再删除。"
        else:
            msg = f"任务正在处理中（状态: {row['status']}），请先取消并等待任务进入终态后再删除。"
        raise HTTPException(409, msg)

    pdf_path = row["pdf_path"]
    # P-ADV3 修复：DELETE 操作的 audit_log INSERT + 级联 DELETE 必须在 db_lock
    # 内原子执行，与 pipeline 的 transition_status / _record_llm_call 共享
    # 同一锁，防止 aiosqlite 单连接上的事务边界被穿插（一个 commit 可能
    # 提前提交另一方的未完成写入）。
    async with db_lock:
        # GMP 可追溯：删除动作本身必须留痕。job_id 用**真实** id（行已软删除，
        # 审计端点仍按 job_id 取回），如此该 job 自己的链条上也能看到"已删除"。
        await insert_audit(
            db, job_id, "job_deleted",
            detail=f"filename={row['filename']} status={row['status']} keep_pdf={keep_pdf} soft_delete=True",
            operator="local_user",
        )
        logger.info(f"[{job_id}] Delete requested: filename={row['filename']} keep_pdf={keep_pdf}")

        # 0-18：软删除 jobs 行（保留以便审计可回溯），审计两表**不删**；
        # 分析产物（page_cache / findings）仍物理删除 —— 用户已表示不再需要
        # 该次分析结果，保留即数据最小化原则的反面。极端场景下要复核附件，
        # 有 keep_pdf 与 audit_log 留痕。
        try:
            await db.execute("DELETE FROM page_cache WHERE job_id = ?", (job_id,))
            await db.execute("DELETE FROM findings WHERE job_id = ?", (job_id,))
            await db.execute(
                "UPDATE jobs SET deleted_at = datetime('now','localtime') "
                "WHERE id = ?",
                (job_id,),
            )
            await db.commit()
        except Exception:
            await db.rollback()
            raise

    # 删除 PDF 文件
    if not keep_pdf and pdf_path:
        # 先失效渲染缓存：fitz 句柄在 Windows 上锁住 PDF，rmtree 会
        # WinError 32 失败导致 output 目录残留（E2E 实测复现）。
        _invalidate_pdf_doc(job_id)
        pdf = Path(pdf_path)
        # Security: validate job_dir is inside output_dir to prevent
        # rmtree on arbitrary paths if pdf_path was tampered with.
        output_root = Path(config["app"].output_dir).resolve()
        try:
            job_dir = pdf.parent.resolve()
            job_dir.relative_to(output_root)
            # 对抗审查(cr-8): 纵深防御 — pdf_path 恰为 output 根时
            # relative_to 返回 '.' 通过校验，rmtree 会删除全部 job 目录
            if job_dir == output_root:
                raise ValueError("job_dir is output root")
        except (ValueError, RuntimeError):
            logger.error(
                f"[{job_id}] Refused delete: job_dir {pdf.parent} "
                f"outside output_root {output_root}"
            )
            raise HTTPException(400, "Refused to delete: path outside output dir")
        if pdf.exists():
            # Phase 7: rmtree failures (file locked on Windows) no longer
            # leave the system inconsistent — DB records are already deleted
            # above, so we log a warning + return partial_success. The
            # orphaned dir is harmless (no DB references it) and can be
            # cleaned up by the user or a future gc pass.
            try:
                shutil.rmtree(job_dir, ignore_errors=False)
                logger.info(f"[{job_id}] Removed job_dir: {job_dir}")
            except (OSError, shutil.Error) as e:
                logger.warning(
                    f"[{job_id}] rmtree failed (DB already cleaned): {e}"
                )
                # Mark as best-effort: DB is consistent, file remains.
                # Caller can retry deletion or manually clean output_dir.
                return {
                    "ok": True, "deleted": True, "keep_pdf": keep_pdf,
                    "warning": f"数据库记录已删除，但文件清理失败: {e}",
                }
        else:
            logger.warning(f"[{job_id}] PDF missing on delete: {pdf_path}")
    logger.info(f"[{job_id}] Delete complete")

    return {"ok": True, "deleted": True, "keep_pdf": keep_pdf}
