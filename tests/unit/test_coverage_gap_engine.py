"""core.pipeline.engine 覆盖补齐 — 失败/重试/降级/取消路径。

只调用引擎公开入口或内部函数，避免真实 OCR/LLM：stage1/stage2/stage3
按需替换为协程桩，断言状态迁移、审计与日志。
"""
import asyncio
import logging
import time
from unittest.mock import AsyncMock

import pytest

import core.pipeline as pipeline_pkg
from core.pipeline import engine
from core.pipeline.locks import _pipeline_locks, _pipeline_tasks, register_pipeline_task
from core.pipeline.state import InvalidTransitionError


async def _seed_job(db, job_id="eng-job", status="pending"):
    await db.execute(
        "INSERT INTO jobs (id, filename, status) VALUES (?, ?, ?)",
        (job_id, "batch.pdf", status),
    )
    await db.commit()


async def _status(db, job_id):
    row = await (await db.execute("SELECT status FROM jobs WHERE id = ?", (job_id,))).fetchone()
    return row["status"]


def _fake_stage3(db, job_id):
    """Stage 3 桩：直接把 job 收敛为 review（不依赖前置状态迁移）。"""
    async def _stage3(*args, **kwargs):
        await db.execute("UPDATE jobs SET status = 'review' WHERE id = ?", (job_id,))
        await db.commit()
    return _stage3


@pytest.mark.asyncio
async def test_launch_warns_when_same_job_task_unfinished(monkeypatch, caplog):
    """同 job 已有未完成 task → 告警但仍注册新 task（lines 74-80）。"""
    async def _idle(job_id, pdf_path):
        await asyncio.sleep(3600)

    monkeypatch.setattr(pipeline_pkg, "run_pipeline", _idle)
    existing = asyncio.create_task(asyncio.sleep(3600))
    register_pipeline_task("dup-job", existing)

    with caplog.at_level(logging.WARNING, logger="core.pipeline.engine"):
        task = engine.launch_pipeline("dup-job", "x.pdf")
    assert "unfinished" in caplog.text
    assert len(_pipeline_tasks["dup-job"]) == 2

    task.cancel()
    existing.cancel()
    await asyncio.gather(task, existing, return_exceptions=True)
    _pipeline_tasks.pop("dup-job", None)
    _pipeline_locks.pop("dup-job", None)


@pytest.mark.asyncio
async def test_run_pipeline_logs_drain_failure(monkeypatch, caplog):
    """子任务收尾自身抛异常 → 只记 warning，不影响主流程（lines 141-142）。"""
    async def _impl(*args, **kwargs):
        return None

    class _BadChildren:
        async def drain(self, cancel=True, timeout=None):
            raise RuntimeError("drain boom")

    monkeypatch.setattr(engine, "_run_pipeline_impl", _impl)
    monkeypatch.setattr(engine, "ChildTasks", lambda job_id: _BadChildren())

    with caplog.at_level(logging.WARNING, logger="core.pipeline.engine"):
        await engine.run_pipeline("drain-job", "x.pdf")
    assert "子任务收尾异常" in caplog.text


@pytest.mark.asyncio
async def test_run_pipeline_flush_timeout_does_not_hang(monkeypatch):
    """进度 future 永不完成时，收尾只等 1s 后放弃（lines 150-155）。"""
    async def _impl(job_id, pdf_path, progress_futures, children):
        progress_futures.append(asyncio.get_running_loop().create_future())

    monkeypatch.setattr(engine, "_run_pipeline_impl", _impl)
    started = time.monotonic()
    await engine.run_pipeline("flush-job", "x.pdf")
    elapsed = time.monotonic() - started
    assert elapsed >= 0.9
    assert elapsed < 5.0


@pytest.mark.asyncio
async def test_duplicate_ocr_progress_is_deduped(test_db, monkeypatch):
    """同一 (done,total) 只调度一次进度更新（line 282）。"""
    await _seed_job(test_db)
    update = AsyncMock()
    monkeypatch.setattr(pipeline_pkg, "_update_ocr_progress", update)

    async def _stage1(db, job_id, pdf_path, cb, loop):
        cb(1, 1)
        cb(1, 1)
        return [{"page": 1, "markdown": {"text": "x"}}], "paddle", 5, [], []

    monkeypatch.setattr(engine, "_run_stage1_full", _stage1)
    monkeypatch.setattr(engine, "_run_stage2_analysis", AsyncMock(return_value=0))
    monkeypatch.setattr(engine, "_run_stage3_cross_analysis", _fake_stage3(test_db, "eng-job"))

    await engine.run_pipeline("eng-job", "x.pdf")
    assert update.await_count == 1
    assert await _status(test_db, "eng-job") == "review"


@pytest.mark.asyncio
async def test_ocr_progress_scheduling_failure_is_swallowed(test_db, monkeypatch, caplog):
    """进度回调调度失败 → warning，pipeline 正常收尾（lines 289-290）。"""
    await _seed_job(test_db)

    created = []

    def _boom(coro, *args, **kwargs):
        # 捕获被调度的协程对象，再模拟"调度失败"
        created.append(coro)
        raise RuntimeError("loop closed")

    monkeypatch.setattr(engine.asyncio, "run_coroutine_threadsafe", _boom)

    async def _stage1(db, job_id, pdf_path, cb, loop):
        cb(1, 1)
        return [{"page": 1, "markdown": {"text": "x"}}], "paddle", 5, [], []

    monkeypatch.setattr(engine, "_run_stage1_full", _stage1)
    monkeypatch.setattr(engine, "_run_stage2_analysis", AsyncMock(return_value=0))
    monkeypatch.setattr(engine, "_run_stage3_cross_analysis", _fake_stage3(test_db, "eng-job"))

    with caplog.at_level(logging.WARNING, logger="core.pipeline.engine"):
        await engine.run_pipeline("eng-job", "x.pdf")
    assert "OCR progress callback failed" in caplog.text
    assert await _status(test_db, "eng-job") == "review"
    # 对抗审查：调度失败后协程必须 close()，否则 GC 报 "never awaited"
    assert created and created[0].cr_frame is None


@pytest.mark.asyncio
async def test_unsupported_backend_falls_back_to_full_ocr(test_db, monkeypatch, caplog):
    """OCR_SLICES>1 但后端不支持分片 → 告警并回退整份 OCR（lines 299-304）。"""
    await _seed_job(test_db)
    monkeypatch.setattr(engine.config["app"], "ocr_slices", 2, raising=False)
    monkeypatch.setattr(
        "core.pipeline.ocr_support.supports_slicing", lambda backend: False
    )
    full = AsyncMock(return_value=([], "paddle", 5, [], []))
    monkeypatch.setattr(engine, "_run_stage1_full", full)
    monkeypatch.setattr(engine, "_run_stage2_analysis", AsyncMock(return_value=0))
    monkeypatch.setattr(engine, "_run_stage3_cross_analysis", _fake_stage3(test_db, "eng-job"))

    with caplog.at_level(logging.WARNING, logger="core.pipeline.engine"):
        await engine.run_pipeline("eng-job", "x.pdf")
    assert "ignored" in caplog.text
    full.assert_awaited_once()
    assert await _status(test_db, "eng-job") == "review"


def _enable_sliced(monkeypatch):
    monkeypatch.setattr(engine.config["app"], "ocr_slices", 2, raising=False)
    monkeypatch.setattr(engine.config["app"], "ocr_dual_compare", True, raising=False)
    monkeypatch.setattr(
        "core.pipeline.ocr_support.supports_slicing", lambda backend: True
    )


@pytest.mark.asyncio
async def test_sliced_dual_compare_skip_and_normalized_audit(test_db, monkeypatch):
    """分片模式记 dual_compare 跳过审计；规范化页记审计（lines 315-316, 334-339）。"""
    await _seed_job(test_db, status="pending")
    _enable_sliced(monkeypatch)
    monkeypatch.setattr(
        "core.procpool.run_cpu", AsyncMock(return_value=("/norm.pdf", [2]))
    )
    monkeypatch.setattr(
        "core.pipeline.ocr_support._pdf_page_diagnostics", lambda path: {}
    )
    sliced = AsyncMock(return_value=(5, 0, [], 2))
    monkeypatch.setattr(engine, "_run_sliced_stage1_2", sliced)
    monkeypatch.setattr(engine, "_run_stage3_cross_analysis", _fake_stage3(test_db, "eng-job"))

    await engine.run_pipeline("eng-job", "x.pdf")
    rows = await (
        await test_db.execute("SELECT action FROM audit_log WHERE job_id = ?", ("eng-job",))
    ).fetchall()
    actions = {r["action"] for r in rows}
    assert "dual_compare_skipped" in actions
    assert "ocr_input_normalized" in actions
    assert await _status(test_db, "eng-job") == "review"


@pytest.mark.asyncio
async def test_sliced_cancel_before_normalize(tmp_path, test_db, monkeypatch):
    """规范化前取消 → 不跑 CPU 规范化/分片 OCR（line 328）。"""
    await _seed_job(test_db, status="pending")
    _enable_sliced(monkeypatch)
    run_cpu = AsyncMock(return_value=("/norm.pdf", []))
    monkeypatch.setattr("core.procpool.run_cpu", run_cpu)
    sliced = AsyncMock(return_value=(0, 0, [], 0))
    monkeypatch.setattr(engine, "_run_sliced_stage1_2", sliced)
    monkeypatch.setattr("core.pipeline._is_cancelled", AsyncMock(return_value=True))

    await engine.run_pipeline("eng-job", "x.pdf")
    run_cpu.assert_not_awaited()
    sliced.assert_not_awaited()
    assert await _status(test_db, "eng-job") == "ocr_running"


@pytest.mark.asyncio
async def test_sliced_cancel_after_normalize(test_db, monkeypatch):
    """规范化完成后取消 → 不进入分片 OCR（line 333）。"""
    await _seed_job(test_db, status="pending")
    _enable_sliced(monkeypatch)
    run_cpu = AsyncMock(return_value=("/norm.pdf", []))
    monkeypatch.setattr("core.procpool.run_cpu", run_cpu)
    sliced = AsyncMock(return_value=(0, 0, [], 0))
    monkeypatch.setattr(engine, "_run_sliced_stage1_2", sliced)
    monkeypatch.setattr(
        "core.pipeline._is_cancelled", AsyncMock(side_effect=[False, True])
    )

    await engine.run_pipeline("eng-job", "x.pdf")
    run_cpu.assert_awaited_once()
    sliced.assert_not_awaited()
    assert await _status(test_db, "eng-job") == "ocr_running"


@pytest.mark.asyncio
async def test_sliced_pdf_diagnostics_failure_degrades(test_db, monkeypatch):
    """页级 PDF 诊断抛异常 → 以空诊断继续分片（lines 344-349）。"""
    await _seed_job(test_db, status="pending")
    _enable_sliced(monkeypatch)
    monkeypatch.setattr(
        "core.procpool.run_cpu", AsyncMock(return_value=("/norm.pdf", []))
    )

    def _boom(path):
        raise RuntimeError("diag boom")

    monkeypatch.setattr("core.pipeline.ocr_support._pdf_page_diagnostics", _boom)
    sliced = AsyncMock(return_value=(5, 0, [], 2))
    monkeypatch.setattr(engine, "_run_sliced_stage1_2", sliced)
    monkeypatch.setattr(engine, "_run_stage3_cross_analysis", _fake_stage3(test_db, "eng-job"))
    monkeypatch.setattr("core.pipeline._is_cancelled", AsyncMock(return_value=False))

    await engine.run_pipeline("eng-job", "x.pdf")
    assert sliced.await_args.kwargs["pdf_diags"] == {}
    assert await _status(test_db, "eng-job") == "review"


@pytest.mark.asyncio
async def test_cancelled_pipeline_transition_failure_is_swallowed(test_db, monkeypatch, caplog):
    """取消时状态已终态 → InvalidTransition 被吞，CancelledError 仍上抛（lines 400-402）。"""
    await _seed_job(test_db)

    async def _stage1(*args, **kwargs):
        raise asyncio.CancelledError()

    real_transition = engine.transition_status

    async def _transition(db, job_id, new_status, note=""):
        if new_status == "error":
            raise InvalidTransitionError("already terminal")
        return await real_transition(db, job_id, new_status, note)

    monkeypatch.setattr(engine, "_run_stage1_full", _stage1)
    monkeypatch.setattr(engine, "transition_status", _transition)

    with caplog.at_level(logging.WARNING, logger="core.pipeline.engine"):
        with pytest.raises(asyncio.CancelledError):
            await engine.run_pipeline("eng-job", "x.pdf")
    assert "Pipeline cancelled" in caplog.text


@pytest.mark.asyncio
async def test_invalid_transition_forces_error_and_notifies(test_db, monkeypatch):
    """非终态遇非法转换 → 强制 error + 审计 + 通知（lines 432-443, 452-456）。"""
    await _seed_job(test_db, status="pending")

    async def _stage1(*args, **kwargs):
        raise InvalidTransitionError("cannot review")

    notify = AsyncMock()
    monkeypatch.setattr(engine, "_run_stage1_full", _stage1)
    monkeypatch.setattr("core.notify.notify_job", notify)

    await engine.run_pipeline("eng-job", "x.pdf")
    row = await (
        await test_db.execute(
            "SELECT status, error_message FROM jobs WHERE id = ?", ("eng-job",)
        )
    ).fetchone()
    assert row["status"] == "error"
    assert row["error_message"].startswith("任务处理失败")
    audit = await (
        await test_db.execute(
            "SELECT action FROM audit_log WHERE job_id = ? AND action = ?",
            ("eng-job", "status_forced_error"),
        )
    ).fetchone()
    assert audit is not None
    notify.assert_awaited_once_with("eng-job", "error")


@pytest.mark.asyncio
async def test_cancelling_job_recovers_to_cancelled_even_if_notify_fails(test_db, monkeypatch):
    """cancelling → cancelled；通知失败也不外泄（lines 417-419, 457-458）。"""
    await _seed_job(test_db, status="pending")

    async def _stage1(db, *args, **kwargs):
        await db.execute("UPDATE jobs SET status = 'cancelling' WHERE id = ?", ("eng-job",))
        await db.commit()
        raise InvalidTransitionError("cannot review")

    monkeypatch.setattr(engine, "_run_stage1_full", _stage1)
    monkeypatch.setattr(
        "core.notify.notify_job", AsyncMock(side_effect=RuntimeError("notify down"))
    )

    await engine.run_pipeline("eng-job", "x.pdf")
    assert await _status(test_db, "eng-job") == "cancelled"


@pytest.mark.asyncio
async def test_recovery_exception_is_logged(test_db, monkeypatch, caplog):
    """恢复过程自身抛异常 → error 日志，不逃逸（lines 444-446）。"""
    await _seed_job(test_db, status="pending")

    async def _stage1(*args, **kwargs):
        raise InvalidTransitionError("cannot review")

    async def _audit(db, job_id, action, detail=""):
        if action == "status_forced_error":
            raise RuntimeError("audit down")

    monkeypatch.setattr(engine, "_run_stage1_full", _stage1)
    monkeypatch.setattr(engine, "_audit_log", _audit)

    with caplog.at_level(logging.ERROR, logger="core.pipeline.engine"):
        await engine.run_pipeline("eng-job", "x.pdf")
    assert "Recovery after InvalidTransition failed" in caplog.text
    assert await _status(test_db, "eng-job") == "error"


class _FailingDB:
    async def execute(self, *args, **kwargs):
        raise RuntimeError("db down")

    async def commit(self):
        raise RuntimeError("db down")


@pytest.mark.asyncio
async def test_error_message_write_failure_after_invalid_transition(monkeypatch, caplog):
    """已是终态且 DB 写 error_message 失败 → 只记日志（lines 483-491）。"""
    monkeypatch.setattr(engine, "get_db", AsyncMock(return_value=_FailingDB()))
    monkeypatch.setattr(engine, "_audit_log", AsyncMock())
    monkeypatch.setattr(
        engine, "transition_status", AsyncMock(side_effect=InvalidTransitionError("terminal"))
    )

    with caplog.at_level(logging.ERROR, logger="core.pipeline.engine"):
        await engine.run_pipeline("eng-job", "x.pdf")
    assert "Failed to update error_message" in caplog.text


class _CommitFailingAfterFlagDB:
    """初始状态迁移正常；标志置位后 commit 失败，模拟"能 UPDATE 但提交不了"。"""

    def __init__(self, db):
        self._db = db
        self.fail_commit = False

    def __getattr__(self, name):
        return getattr(self._db, name)

    async def execute(self, *args, **kwargs):
        return await self._db.execute(*args, **kwargs)

    async def commit(self):
        if self.fail_commit:
            raise RuntimeError("commit down")
        return await self._db.commit()


@pytest.mark.asyncio
async def test_error_message_commit_failure_after_invalid_transition(test_db, monkeypatch, caplog):
    """UPDATE 成功但 commit 失败 → 记 error 日志且不外抛（line 489）。"""
    await _seed_job(test_db, status="pending")
    proxy = _CommitFailingAfterFlagDB(test_db)

    async def _stage1(*args, **kwargs):
        raise RuntimeError("pipeline boom")

    real_transition = engine.transition_status

    async def _transition(db, job_id, new_status, note=""):
        if new_status == "error":
            # 外层 transition 已判终态；内层补写 error_message 时 commit 才失败
            proxy.fail_commit = True
            raise InvalidTransitionError("already terminal")
        return await real_transition(db, job_id, new_status, note)

    monkeypatch.setattr(engine, "get_db", AsyncMock(return_value=proxy))
    monkeypatch.setattr(engine, "_run_stage1_full", _stage1)
    monkeypatch.setattr(engine, "transition_status", _transition)
    monkeypatch.setattr(engine, "_audit_log", AsyncMock())

    with caplog.at_level(logging.ERROR, logger="core.pipeline.engine"):
        await engine.run_pipeline("eng-job", "x.pdf")
    assert "Failed to update error_message" in caplog.text


@pytest.mark.asyncio
async def test_sliced_without_children_handles_queue_timeout(test_db, monkeypatch):
    """children=None 时自建登记器；队列超时但 OCR 未结束走 continue（lines 549, 580, 764）。"""
    await _seed_job(test_db, status="ocr_running")
    await test_db.execute(
        "INSERT INTO page_cache (job_id, page, raw_html, structured_json) VALUES (?, ?, ?, ?)",
        ("eng-job", 1, "<p>x</p>", "{bad-json"),
    )
    await test_db.commit()
    monkeypatch.setattr(engine, "_SLICE_QUEUE_TIMEOUT", 0.05)

    def _slow_ocr(pdf_path, slice_pages, on_batch, cb, job_id=None):
        time.sleep(0.2)

    monkeypatch.setattr("core.mineru_client.run_ocr_sliced", _slow_ocr)
    monkeypatch.setattr(engine, "_analyze_one", AsyncMock(return_value=None))
    heal = AsyncMock(return_value=[])
    monkeypatch.setattr(pipeline_pkg, "_self_heal_empty_pages", heal)
    monkeypatch.setattr("core.pipeline._is_cancelled", AsyncMock(return_value=False))

    await engine._run_sliced_stage1_2(
        test_db, "eng-job", "x.pdf", 2, lambda *args: None
    )
    # H3(b)：零产出早退 — 不转 ocr_done/analyzing、不自愈，保持
    # ocr_running 交由 engine 改走整份主备链。
    assert await _status(test_db, "eng-job") == "ocr_running"
    audit = await (
        await test_db.execute(
            "SELECT action FROM audit_log WHERE job_id = ? AND action = ?",
            ("eng-job", "stage1_complete"),
        )
    ).fetchone()
    assert audit is None
    heal.assert_not_awaited()
