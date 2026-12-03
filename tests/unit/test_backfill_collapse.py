"""T9 回填脚本判据：默认只读、--apply 先备份、幂等、持锁拒写、不吞复核结论。

折叠判定本身已由 ``test_r121_doc_level_collapse.py`` 等钉住；这里只钉
``scripts/backfill_collapse.py`` 的**安全序列**（锁 → 备份 → 迁移 → 折叠 → 验证），
以及 replay 脚本 ``--export-findings`` 的导出口径（T5）。
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import aiosqlite
import pytest

from core.instance_lock import InstanceLock
from db.client import init_schema, migrate
from scripts.backfill_collapse import run_apply, run_dry


async def _make_db(path: Path) -> None:
    """最小真实库：两条跨页同文案的文档级 LLM completeness（必触发折叠）。"""
    db = await aiosqlite.connect(path)
    db.row_factory = aiosqlite.Row
    await init_schema(db)
    await migrate(db)
    await db.execute(
        "INSERT INTO jobs (id, filename, status, total_pages) "
        "VALUES ('j1', 'x.pdf', 'done', 10)"
    )
    for page in (5, 10):
        await db.execute(
            "INSERT INTO page_cache (job_id, page, raw_html) "
            "VALUES ('j1', ?, '<p>记录</p>')",
            (page,),
        )
        await db.execute(
            "INSERT INTO findings (job_id, page, type, severity, description, "
            "source, status) VALUES ('j1', ?, 'completeness', 'warning', "
            "'批生产记录缺少生产日期信息。', 'llm_page', 'pending')",
            (page,),
        )
    await db.commit()
    await db.close()


async def _total(path: Path) -> int:
    db = await aiosqlite.connect(path)
    try:
        cur = await db.execute("SELECT COUNT(*) FROM findings WHERE job_id='j1'")
        row = await cur.fetchone()
        return int(row[0])
    finally:
        await db.close()


class TestBackfillSafety:
    async def test_dry_run_never_writes_source(self, tmp_path):
        src = tmp_path / "data.db"
        await _make_db(src)
        before = src.read_bytes()
        results = await run_dry(src, None)
        assert results[0]["before"]["total"] == 2
        assert results[0]["after"]["total"] == 1
        assert results[0]["page_coverage"]["lost"] == []
        assert src.read_bytes() == before, "dry-run 不得写线上库"

    async def test_apply_backs_up_then_collapses(self, tmp_path):
        src = tmp_path / "data.db"
        await _make_db(src)
        out = await run_apply(src, None, backup_dir=tmp_path / "backups")
        assert out["lost"] == []
        backup = Path(out["backup"])
        assert backup.exists()
        assert await _total(backup) == 2, "备份必须是折叠前状态"
        assert await _total(src) == 1

    async def test_apply_is_idempotent(self, tmp_path):
        src = tmp_path / "data.db"
        await _make_db(src)
        await run_apply(src, None, backup_dir=tmp_path / "b")
        out2 = await run_apply(src, None, backup_dir=tmp_path / "b")
        r = out2["results"][0]
        assert r["before"]["total"] == r["after"]["total"] == 1
        assert all(
            s["update"] == 0 and s["delete"] == 0 for s in r["steps"].values()
        ), "第二次运行必须零改动"

    async def test_apply_refuses_while_instance_lock_held(self, tmp_path):
        src = tmp_path / "data.db"
        await _make_db(src)
        lock = InstanceLock(tmp_path / "server.lock")
        assert lock.acquire()
        try:
            with pytest.raises(SystemExit):
                await run_apply(src, None, backup_dir=tmp_path / "b")
        finally:
            lock.release()
        assert not (tmp_path / "b").exists(), "拒绝必须发生在备份/写入之前"
        assert await _total(src) == 2

    async def test_reviewed_rows_survive_backfill(self, tmp_path):
        src = tmp_path / "data.db"
        await _make_db(src)
        db = await aiosqlite.connect(src)
        await db.execute("UPDATE findings SET status='confirmed' WHERE page=10")
        await db.commit()
        await db.close()
        out = await run_apply(src, None, backup_dir=tmp_path / "b")
        assert out["results"][0]["after"]["total"] == 2, "已裁决行不得被折叠"

    async def test_presummarized_row_not_remerged(self, tmp_path):
        """T9 实测回归：带 aggregate_meta 的摘要行不得被 document_facts 二次折叠。

        第一遍折叠出摘要（覆盖第 5、10 页）后，新到一条同文案第 15 页 ——
        第二遍若把摘要当成员重并，会重建 meta 丢掉第 10 页证据。
        """
        src = tmp_path / "data.db"
        await _make_db(src)
        out1 = await run_apply(src, None, backup_dir=tmp_path / "b")
        assert out1["results"][0]["after"]["total"] == 1
        db = await aiosqlite.connect(src)
        await db.execute(
            "INSERT INTO page_cache (job_id, page, raw_html) "
            "VALUES ('j1', 15, '<p>记录</p>')"
        )
        await db.execute(
            "INSERT INTO findings (job_id, page, type, severity, description, "
            "source, status) VALUES ('j1', 15, 'completeness', 'warning', "
            "'批生产记录缺少生产日期信息。', 'llm_page', 'pending')"
        )
        await db.commit()
        await db.close()
        out2 = await run_apply(src, None, backup_dir=tmp_path / "b")
        r = out2["results"][0]
        assert r["after"]["total"] == 2, "摘要行不得与新成员重并"
        assert r["page_coverage"]["lost"] == [], "成员页证据不得丢失"


class TestExportFindings:
    def test_export_single_job_after_collapse(self, tmp_path):
        from scripts.replay_persisted_collapse import main as replay_main

        src = tmp_path / "data.db"
        asyncio.run(_make_db(src))
        out_json = tmp_path / "export.json"
        rc = replay_main([
            "--db", str(src), "--job", "j1",
            "--export-findings", str(out_json),
        ])
        assert rc == 0
        data = json.loads(out_json.read_text(encoding="utf-8"))
        assert data["job_id"] == "j1"
        rows = data["findings"]
        assert len(rows) == 1, "导出的必须是折叠后状态"
        assert rows[0]["page"] == 5
        assert isinstance(rows[0]["aggregate_meta"], dict), "成员明细须已解析"
        assert rows[0]["aggregate_meta"]["count"] == 2

    def test_export_requires_single_job(self, tmp_path):
        from scripts.replay_persisted_collapse import main as replay_main

        src = tmp_path / "data.db"
        asyncio.run(_make_db(src))

        async def _add_second_job():
            db = await aiosqlite.connect(src)
            await db.execute(
                "INSERT INTO jobs (id, filename, status) "
                "VALUES ('j2', 'y.pdf', 'done')"
            )
            await db.execute(
                "INSERT INTO findings (job_id, page, type, severity, "
                "description, source) VALUES ('j2', 1, 'completeness', "
                "'info', '第1页缺少签名', 'llm_page')"
            )
            await db.commit()
            await db.close()

        asyncio.run(_add_second_job())
        with pytest.raises(SystemExit):
            replay_main([
                "--db", str(src),
                "--export-findings", str(tmp_path / "x.json"),
            ])