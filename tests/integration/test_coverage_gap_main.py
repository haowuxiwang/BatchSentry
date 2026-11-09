"""main.py 覆盖补齐 — lifespan 启动分支、非 HTTP 中间件放行、守卫与 SSR 容错。"""
import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException


@pytest.mark.asyncio
async def test_lifespan_skips_recovery_when_data_dir_not_owned(test_db, monkeypatch, caplog):
    """拿不到数据目录锁时跳过启动恢复，只记 warning（lines 112-117）。"""
    import main
    from core import instance_lock

    recover = AsyncMock(return_value=0)
    monkeypatch.setattr(main, "recover_stuck_jobs", recover)
    monkeypatch.setattr(instance_lock, "startup_recovery_allowed", lambda: False)

    with caplog.at_level(logging.WARNING, logger="main"):
        async with main.lifespan(main.app):
            await asyncio.sleep(0.05)
    assert "跳过启动恢复" in caplog.text
    recover.assert_not_awaited()


@pytest.mark.asyncio
async def test_lifespan_watchdog_disabled(monkeypatch, test_db, caplog):
    """PBC_WATCHDOG_ENABLED 关闭时只记 info 并退出后台任务（lines 131-133）。"""
    import main
    from core import instance_lock, watchdog

    monkeypatch.setattr(main, "recover_stuck_jobs", AsyncMock(return_value=0))
    monkeypatch.setattr(instance_lock, "startup_recovery_allowed", lambda: True)
    monkeypatch.setattr(instance_lock, "release_data_dir_lock", MagicMock())
    monkeypatch.setattr(watchdog, "enabled", lambda: False)

    with caplog.at_level(logging.INFO, logger="main"):
        async with main.lifespan(main.app):
            await asyncio.sleep(0.05)
    assert "watchdog disabled" in caplog.text


@pytest.mark.asyncio
async def test_lifespan_watchdog_crash_is_logged(monkeypatch, test_db, caplog):
    """看门狗巡检自身抛异常 → error 日志，不拖垮 lifespan（lines 134-136）。"""
    import main
    from core import instance_lock, watchdog

    monkeypatch.setattr(main, "recover_stuck_jobs", AsyncMock(return_value=0))
    monkeypatch.setattr(instance_lock, "startup_recovery_allowed", lambda: True)
    monkeypatch.setattr(instance_lock, "release_data_dir_lock", MagicMock())
    monkeypatch.setattr(watchdog, "enabled", lambda: True)
    monkeypatch.setattr(watchdog, "watchdog_loop", AsyncMock(side_effect=RuntimeError("boom")))

    with caplog.at_level(logging.ERROR, logger="main"):
        async with main.lifespan(main.app):
            await asyncio.sleep(0.05)
    assert "watchdog crashed" in caplog.text


@pytest.mark.asyncio
async def test_lifespan_kb_seed_failure_is_logged(monkeypatch, test_db, caplog):
    """知识库镜像装载失败只记 warning（lines 150-151）。"""
    import main
    from core import instance_lock, kb

    monkeypatch.setattr(main, "recover_stuck_jobs", AsyncMock(return_value=0))
    monkeypatch.setattr(instance_lock, "startup_recovery_allowed", lambda: True)
    monkeypatch.setattr(instance_lock, "release_data_dir_lock", MagicMock())
    monkeypatch.setattr(kb, "ensure_db_seeded", AsyncMock(side_effect=RuntimeError("seed down")))

    with caplog.at_level(logging.WARNING, logger="main"):
        async with main.lifespan(main.app):
            await asyncio.sleep(0.05)
    assert "kb seed skipped" in caplog.text


@pytest.mark.asyncio
async def test_local_guard_passes_non_http_scope():
    """websocket/lifespan 等非 HTTP scope 直接放行（lines 418-420）。"""
    import main

    calls = []

    async def _inner(scope, receive, send):
        calls.append(scope["type"])

    async def _receive():
        return {"type": "websocket.disconnect"}

    async def _send(message):
        return None

    middleware = main.LocalGuardMiddleware(_inner, max_body_bytes=1024)
    await middleware({"type": "websocket"}, _receive, _send)
    assert calls == ["websocket"]


def test_asset_ver_missing_file_returns_zero():
    """静态资源不存在时版本号回退 '0'（lines 566-567）。"""
    import main

    assert main.asset_ver("does-not-exist.js") == "0"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "func,args",
    [
        ("health_watchdog", ()),
        ("shutdown_endpoint", ()),
        ("health_downstream", ()),
        ("serve_pdf", ("ui-job",)),
    ],
)
async def test_main_guards_reject_non_local(func, args, monkeypatch):
    """四条本地守卫端点直接返回 403（lines 676/705/747/1048）。"""
    import main

    monkeypatch.setattr("core.security.is_local_request", lambda request: False)
    with pytest.raises(HTTPException) as exc:
        await getattr(main, func)(*args, request=object())
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_review_page_tolerates_broken_page_json(test_db, test_client):
    """SSR 复核页遇到损坏的 ocr_diagnostics/regions_json 仍返回 200（lines 781-793）。"""
    await test_db.execute(
        "INSERT INTO jobs (id, filename, status, total_pages, failed_pages) "
        "VALUES (?, ?, 'review', 1, '[]')",
        ("ui-job", "batch.pdf"),
    )
    await test_db.execute(
        "INSERT INTO page_cache (job_id, page, raw_html, ocr_diagnostics, regions_json, "
        "structured_json) VALUES (?, 1, ?, ?, ?, NULL)",
        ("ui-job", "<p>hello page</p>", "{bad-diag", "{bad-regions"),
    )
    await test_db.commit()

    r = await test_client.get("/jobs/ui-job/review")
    assert r.status_code == 200
    assert "hello page" in r.text
