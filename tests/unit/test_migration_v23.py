"""v23 迁移测试 —— `jobs.allow_external`（H0 混合路由）。

按 v10/v15 测试同一模式：手工构造 v22 形态的库 → migrate() → 断言新列
存在、旧数据无损（NULL=跟随全局）、显式授权可写、重复 migrate 幂等。
"""
from __future__ import annotations

import aiosqlite
import pytest


async def _make_v22_db(db):
    db.row_factory = aiosqlite.Row
    await db.execute("""
        CREATE TABLE jobs (
            id TEXT PRIMARY KEY,
            filename TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            pdf_path TEXT
        )
    """)
    await db.execute(
        "INSERT INTO jobs (id, filename, status) VALUES ('old', 'old.pdf', 'review')"
    )
    await db.execute("PRAGMA user_version = 22")
    await db.commit()


async def _cols(db, table: str) -> set[str]:
    cur = await db.execute(f"PRAGMA table_info({table})")
    return {r["name"] for r in await cur.fetchall()}


@pytest.mark.asyncio
async def test_v22_to_v23_adds_allow_external_null_default(tmp_path):
    from db.client import SCHEMA_VERSION, migrate

    async with aiosqlite.connect(str(tmp_path / "v23.db")) as db:
        await _make_v22_db(db)
        await migrate(db)

        assert "allow_external" in await _cols(db, "jobs")
        cur = await db.execute(
            "SELECT status, allow_external FROM jobs WHERE id = 'old'")
        row = await cur.fetchone()
        assert row["status"] == "review"       # 旧数据无损
        assert row["allow_external"] is None   # NULL = 跟随全局（fail-closed）
        ver = (await (await db.execute("PRAGMA user_version")).fetchone())[0]
        assert ver == SCHEMA_VERSION >= 23


@pytest.mark.asyncio
async def test_v23_explicit_grant_deny_and_idempotent(tmp_path):
    from db.client import migrate

    async with aiosqlite.connect(str(tmp_path / "v23.db")) as db:
        await _make_v22_db(db)
        await migrate(db)
        await db.execute(
            "INSERT INTO jobs (id, filename, status, allow_external) "
            "VALUES ('yes', 'a.pdf', 'pending', 1)")
        await db.execute(
            "INSERT INTO jobs (id, filename, status, allow_external) "
            "VALUES ('no', 'b.pdf', 'pending', 0)")
        await db.commit()

        await migrate(db)  # 幂等：不炸、不丢授权
        cur = await db.execute(
            "SELECT id, allow_external FROM jobs ORDER BY id")
        rows = {r["id"]: r["allow_external"] for r in await cur.fetchall()}
        assert rows == {"no": 0, "old": None, "yes": 1}