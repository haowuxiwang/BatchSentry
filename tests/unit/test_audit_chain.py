"""审计追踪哈希链（TODO 0-88）：写入 → 校验 → 迁移回填。

钉住四件事：
1. 正常写入后整条链可验证（空链也算 ok）；
2. 改写 detail / 删除中间行都能被定位到第一处异常行；
3. v16 旧库升级时历史行被回填，且**不**重算已有哈希（幂等）；
4. `GET /api/audit/verify` 走本地守卫并返回同一结论。

⚠️ 本文件的断言刻意不检查具体哈希值（那会把 SHA-256 实现细节钉进测试），
只检查"链一致/不一致"与定位结果 —— 这正是端点对外的契约。
"""
from __future__ import annotations

import aiosqlite
import pytest

from db.audit import insert_audit, verify_audit_chain
from db.client import SCHEMA_VERSION, migrate


# ── 链正确性 ────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_empty_chain_is_ok(test_db):
    result = await verify_audit_chain(test_db)
    assert result == {"ok": True, "rows": 0, "first_bad_id": None, "reason": None}


@pytest.mark.asyncio
async def test_chain_is_valid_after_inserts(test_db):
    await insert_audit(test_db, "job-1", "status_transition", detail="pending → ocr_running")
    await insert_audit(
        test_db, "job-1", "finding_update", finding_id=7,
        detail="status: pending → confirmed",
    )
    await test_db.commit()
    result = await verify_audit_chain(test_db)
    assert result == {"ok": True, "rows": 2, "first_bad_id": None, "reason": None}


@pytest.mark.asyncio
async def test_tampered_detail_is_detected(test_db):
    await insert_audit(test_db, "job-1", "a", detail="original")
    await insert_audit(test_db, "job-1", "b", detail="second")
    await test_db.commit()

    await test_db.execute("UPDATE audit_log SET detail = 'tampered' WHERE id = 1")
    await test_db.commit()

    result = await verify_audit_chain(test_db)
    assert result["ok"] is False
    assert result["first_bad_id"] == 1
    assert "篡改" in result["reason"]


@pytest.mark.asyncio
async def test_deleted_middle_row_breaks_the_chain(test_db):
    for i in range(3):
        await insert_audit(test_db, "job-1", f"a{i}", detail=f"d{i}")
    await test_db.commit()

    await test_db.execute("DELETE FROM audit_log WHERE id = 2")
    await test_db.commit()

    result = await verify_audit_chain(test_db)
    assert result["ok"] is False
    assert result["first_bad_id"] == 3
    assert "prev_hash" in result["reason"]


# ── 尾部锚点（v19）────────────────────────────────────────────────────────
# 只靠 prev_hash 串联，**整段删尾**不会留下断点；锚点负责把这个洞补上。


@pytest.mark.asyncio
async def test_anchor_tracks_chain_tail(test_db):
    first_hash = await insert_audit(test_db, "job-1", "a", detail="d1")
    last_hash = await insert_audit(test_db, "job-1", "b", detail="d2")
    await test_db.commit()

    cur = await test_db.execute(
        "SELECT head_hash, row_count, last_hash FROM audit_anchor WHERE id = 1")
    anchor = dict(await cur.fetchone())
    assert anchor == {"head_hash": first_hash, "row_count": 2, "last_hash": last_hash}


@pytest.mark.asyncio
async def test_tail_truncation_is_detected(test_db):
    """删掉最后一行：链本身仍然自洽（这正是旧的盲区），锚点必须判红。"""
    for i in range(3):
        await insert_audit(test_db, "job-1", f"a{i}", detail=f"d{i}")
    await test_db.commit()

    await test_db.execute("DELETE FROM audit_log WHERE id = 3")
    await test_db.commit()

    result = await verify_audit_chain(test_db)
    assert result["ok"] is False, "整段删尾没有被发现 —— 锚点校验失效"
    assert result["first_bad_id"] is None, "锚点只能说明尾部不完整，指不出行号"
    assert "锚点" in result["reason"]
    assert "截断" in result["reason"]


@pytest.mark.asyncio
async def test_missing_anchor_is_reported(test_db):
    """锚点被删除/未迁移 ⇒ fail-closed，不得静默返回 ok。"""
    await insert_audit(test_db, "job-1", "a", detail="d1")
    await test_db.commit()
    await test_db.execute("DELETE FROM audit_anchor")
    await test_db.commit()

    result = await verify_audit_chain(test_db)
    assert result["ok"] is False
    assert "缺少审计链锚点" in result["reason"]


@pytest.mark.asyncio
async def test_tampered_anchor_is_detected(test_db):
    await insert_audit(test_db, "job-1", "a", detail="d1")
    await test_db.commit()
    await test_db.execute(
        "UPDATE audit_anchor SET last_hash = 'forged' WHERE id = 1")
    await test_db.commit()

    result = await verify_audit_chain(test_db)
    assert result["ok"] is False
    assert "锚点" in result["reason"]


@pytest.mark.asyncio
async def test_insert_audit_self_heals_missing_anchor_table(tmp_path):
    """未经 init_schema 的库（只建了 audit_log）也要能写并自建锚点。"""
    db_path = str(tmp_path / "bare_audit.db")
    async with aiosqlite.connect(db_path) as db:
        db.row_factory = aiosqlite.Row
        await db.execute(
            "CREATE TABLE audit_log ("
            " id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL,"
            " finding_id INTEGER, action TEXT NOT NULL, detail TEXT,"
            " created_at TIMESTAMP, prev_hash TEXT, row_hash TEXT,"
            " operator TEXT)")
        await db.commit()

        await insert_audit(db, "job-1", "a", detail="d1")
        await db.commit()

        assert (await verify_audit_chain(db))["ok"] is True


# ── 迁移回填（v16 → v17） ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_migrate_v17_backfills_history_and_is_idempotent(tmp_path):
    """旧库的 audit_log 没有链列：升级后必须能验证，且不得重算已有哈希。

    "不重算"不是洁癖：重算会把**已经发生的篡改**洗成合法链，等于销毁证据。
    """
    db_path = str(tmp_path / "v16_audit.db")
    async with aiosqlite.connect(db_path) as db:
        db.row_factory = aiosqlite.Row
        await db.execute(
            "CREATE TABLE audit_log ("
            " id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " job_id TEXT NOT NULL, finding_id INTEGER,"
            " action TEXT NOT NULL, detail TEXT, created_at TIMESTAMP)"
        )
        await db.execute(
            "INSERT INTO audit_log (job_id, finding_id, action, detail, created_at) "
            "VALUES ('j1', NULL, 'a', 'd1', '2026-01-01 00:00:00')")
        await db.execute(
            "INSERT INTO audit_log (job_id, finding_id, action, detail, created_at) "
            "VALUES ('j1', 3, 'b', NULL, '2026-01-01 00:00:01')")
        await db.execute("PRAGMA user_version = 16")
        await db.commit()

        await migrate(db)

        cols = {
            r["name"] for r in await (await db.execute(
                "PRAGMA table_info(audit_log)")).fetchall()
        }
        assert {"prev_hash", "row_hash"} <= cols
        assert (await (await db.execute("PRAGMA user_version")).fetchone())[0] \
            == SCHEMA_VERSION

        first = await verify_audit_chain(db)
        assert first["ok"] is True and first["rows"] == 2

        # v19：升级时按已提交的链一次性初始化锚点（首 hash / 行数 / 尾 hash）
        anchor = dict(await (await db.execute(
            "SELECT head_hash, row_count, last_hash FROM audit_anchor WHERE id = 1"
        )).fetchone())
        assert anchor["row_count"] == 2
        assert anchor["head_hash"] and anchor["last_hash"]
        assert anchor["head_hash"] != anchor["last_hash"]

        # 幂等 + 不重算：再跑一次迁移，两列与两行哈希逐字不变
        hashes_before = [
            r["row_hash"] for r in await (await db.execute(
                "SELECT row_hash FROM audit_log ORDER BY id")).fetchall()
        ]
        await migrate(db)
        hashes_after = [
            r["row_hash"] for r in await (await db.execute(
                "SELECT row_hash FROM audit_log ORDER BY id")).fetchall()
        ]
        assert hashes_after == hashes_before
        second = await verify_audit_chain(db)
        assert second == first


@pytest.mark.asyncio
async def test_migrate_v17_skips_missing_table(tmp_path):
    """构造性/极旧库连 audit_log 都没有时，迁移不得抛错（启动不能坏）。"""
    db_path = str(tmp_path / "bare.db")
    async with aiosqlite.connect(db_path) as db:
        db.row_factory = aiosqlite.Row
        await db.execute(
            "CREATE TABLE jobs (id TEXT PRIMARY KEY, filename TEXT, status TEXT)")
        await db.execute("PRAGMA user_version = 16")
        await db.commit()

        await migrate(db)
        assert (await (await db.execute("PRAGMA user_version")).fetchone())[0] \
            == SCHEMA_VERSION


# ── 端点 ────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_verify_endpoint_returns_chain_status(test_client, test_db):
    await insert_audit(test_db, "job-x", "pipeline_start", detail="pdf=a.pdf")
    await test_db.commit()

    resp = await test_client.get("/api/audit/verify")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["rows"] == 1


@pytest.mark.asyncio
async def test_verify_endpoint_reports_tampering(test_client, test_db):
    await insert_audit(test_db, "job-x", "pipeline_start", detail="pdf=a.pdf")
    await test_db.commit()
    await test_db.execute("UPDATE audit_log SET action = 'forged' WHERE id = 1")
    await test_db.commit()

    body = (await test_client.get("/api/audit/verify")).json()
    assert body["ok"] is False
    assert body["first_bad_id"] == 1


@pytest.mark.asyncio
async def test_verify_endpoint_is_local_only(test_client, monkeypatch):
    import core.security

    monkeypatch.setattr(core.security, "is_local_request", lambda request: False)
    resp = await test_client.get("/api/audit/verify")
    assert resp.status_code == 403


# ── 操作者通道（P2a v22）──────────────────────────────────────────────────
# operator 非 NULL ⇒ v2 载荷；历史行（NULL）⇒ v1 载荷逐字节不变。
# 篡改 operator 的任何方向都必须被定位。


@pytest.mark.asyncio
async def test_operator_rows_verify_ok(test_db):
    await insert_audit(test_db, "job-1", "a", detail="d1")  # 历史口径（None）
    await insert_audit(test_db, "job-1", "finding_update", detail="d2",
                       operator="local_user")
    await insert_audit(test_db, "job-1", "status_transition", detail="d3",
                       operator="pipeline")
    await test_db.commit()
    result = await verify_audit_chain(test_db)
    assert result == {"ok": True, "rows": 3, "first_bad_id": None, "reason": None}


@pytest.mark.asyncio
async def test_operator_none_keeps_v1_hash(test_db):
    """不传 operator 与显式 None 必须产出同一哈希（历史行可复算）。"""
    from db.audit import audit_row_hash

    kw = dict(prev_hash="", job_id="j", finding_id=None, action="a",
              detail=None, created_at="2026-01-01 00:00:00")
    assert audit_row_hash(**kw) == audit_row_hash(**kw, operator=None)
    assert audit_row_hash(**kw) != audit_row_hash(**kw, operator="pipeline")


@pytest.mark.asyncio
async def test_tampered_operator_value_is_detected(test_db):
    await insert_audit(test_db, "job-1", "finding_update", detail="d",
                       operator="local_user")
    await test_db.commit()
    await test_db.execute("UPDATE audit_log SET operator = 'pipeline' WHERE id = 1")
    await test_db.commit()
    result = await verify_audit_chain(test_db)
    assert result["ok"] is False
    assert result["first_bad_id"] == 1


@pytest.mark.asyncio
async def test_stripping_operator_is_detected(test_db):
    """把 v2 行的 operator 抹成 NULL（退回 v1 复算）⇒ 哈希不符。"""
    await insert_audit(test_db, "job-1", "finding_update", detail="d",
                       operator="local_user")
    await test_db.commit()
    await test_db.execute("UPDATE audit_log SET operator = NULL WHERE id = 1")
    await test_db.commit()
    result = await verify_audit_chain(test_db)
    assert result["ok"] is False
    assert result["first_bad_id"] == 1


@pytest.mark.asyncio
async def test_adding_operator_to_history_row_is_detected(test_db):
    """给历史 v1 行补 operator（升到 v2 复算）⇒ 哈希不符。"""
    await insert_audit(test_db, "job-1", "a", detail="d")
    await test_db.commit()
    await test_db.execute("UPDATE audit_log SET operator = 'local_user' WHERE id = 1")
    await test_db.commit()
    result = await verify_audit_chain(test_db)
    assert result["ok"] is False
    assert result["first_bad_id"] == 1


@pytest.mark.asyncio
async def test_verify_tolerates_missing_operator_column(test_db):
    """v17 迁移中途（v22 加列之前）调用 verify：列缺失按 NULL 复算，不抛错。"""
    await insert_audit(test_db, "job-1", "a", detail="d1")
    await insert_audit(test_db, "job-1", "b", detail="d2")
    await test_db.commit()
    await test_db.execute("ALTER TABLE audit_log DROP COLUMN operator")
    await test_db.commit()
    result = await verify_audit_chain(test_db)
    assert result == {"ok": True, "rows": 2, "first_bad_id": None, "reason": None}
