"""schema v24 ``finding_verdicts`` 裁决台账护栏（阶段③ 0-94，T3-1）。

锁四件事：
1. 新库（init_schema）与 v23 老库升级都建出台账，列集合完整、旧数据不动；
2. 幂等：重复 init+migrate 不丢已写入的裁决行（台账只增不改）；
3. 表级 CHECK 的判别力：pending / 无理由 rejected / 非法 origin /
   无版本前缀指纹一律拒绝（拍板 b「只收显式裁决+理由」在数据层 fail-closed）；
4. v14 规矩：DDL 唯一声明处是 db/schema.sql，``_migrate_v24`` 函数体不得写 DDL
   （防两处手抄静默漂移）。
"""
import ast
import inspect
import sqlite3
from pathlib import Path

import aiosqlite
import pytest

from db.client import SCHEMA_VERSION, _migrate_v24, init_schema, migrate

_EXPECTED_COLS = {
    "id", "job_id", "finding_id", "fingerprint", "page", "source", "type",
    "rule_id", "user_rule_id", "verdict", "reviewer_note", "corrected_text",
    "origin", "created_at",
}


async def _seed_v23_db(db):
    """最小 v23 结构库：只有 jobs/findings 与旧数据，user_version=23。"""
    db.row_factory = aiosqlite.Row
    # created_at 必须带上：真实 v23 库的 jobs 自初始提交就有该列
    # （schema.sql idx_jobs_created_at 依赖它）。夹具缺列时 init_schema 的
    # CREATE INDEX 会报 no such column，升级路径根本走不到 v24。
    await db.execute(
        "CREATE TABLE jobs (id TEXT PRIMARY KEY, filename TEXT NOT NULL, "
        "status TEXT NOT NULL DEFAULT 'pending', "
        "created_at TIMESTAMP DEFAULT (datetime('now','localtime')))"
    )
    await db.execute(
        "INSERT INTO jobs (id, filename, status) VALUES ('old', 'old.pdf', 'review')"
    )
    await db.execute(
        "CREATE TABLE findings (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "job_id TEXT NOT NULL, page INTEGER NOT NULL, type TEXT NOT NULL, "
        "severity TEXT NOT NULL, description TEXT NOT NULL, "
        "status TEXT DEFAULT 'pending', source TEXT DEFAULT 'rule', rule_id TEXT)"
    )
    await db.execute(
        "INSERT INTO findings (job_id, page, type, severity, description, rule_id) "
        "VALUES ('old', 1, 'completeness', 'warning', 'x', 'R6')"
    )
    await db.execute("PRAGMA user_version = 23")
    await db.commit()


async def _cols(db, table):
    cur = await db.execute(f"PRAGMA table_info({table})")
    return {r["name"] for r in await cur.fetchall()}


async def _insert_verdict(db, **kw):
    row = {
        "job_id": "old", "finding_id": 1, "fingerprint": "fp-v1:0123456789abcdef",
        "page": 1, "source": "rule", "type": "completeness", "rule_id": "R6",
        "verdict": "confirmed", "reviewer_note": None, "corrected_text": None,
        "origin": "ui",
    }
    row.update(kw)
    await db.execute(
        "INSERT INTO finding_verdicts (job_id, finding_id, fingerprint, page, "
        "source, type, rule_id, verdict, reviewer_note, corrected_text, origin) "
        "VALUES (:job_id, :finding_id, :fingerprint, :page, :source, :type, "
        ":rule_id, :verdict, :reviewer_note, :corrected_text, :origin)",
        row,
    )
    await db.commit()


@pytest.mark.asyncio
async def test_fresh_schema_creates_verdicts_ledger():
    async with aiosqlite.connect(":memory:") as db:
        db.row_factory = aiosqlite.Row
        await init_schema(db)
        await migrate(db)
        assert await _cols(db, "finding_verdicts") == _EXPECTED_COLS
        cur = await db.execute("PRAGMA user_version")
        assert int((await cur.fetchone())[0]) == SCHEMA_VERSION >= 24
        cur = await db.execute(
            "SELECT name FROM sqlite_master WHERE type='index' "
            "AND name IN ('idx_verdicts_job', 'idx_verdicts_fingerprint')"
        )
        assert {r["name"] for r in await cur.fetchall()} == {
            "idx_verdicts_job", "idx_verdicts_fingerprint"
        }


@pytest.mark.asyncio
async def test_v23_upgrade_keeps_old_data_and_creates_ledger():
    async with aiosqlite.connect(":memory:") as db:
        await _seed_v23_db(db)
        # get_db 的真实顺序：先 init_schema（schema.sql 全量）再 migrate
        await init_schema(db)
        await migrate(db)
        assert await _cols(db, "finding_verdicts") == _EXPECTED_COLS
        cur = await db.execute("PRAGMA user_version")
        assert int((await cur.fetchone())[0]) == SCHEMA_VERSION
        cur = await db.execute("SELECT id, filename, status FROM jobs")
        row = await cur.fetchone()
        assert (row["id"], row["filename"], row["status"]) == ("old", "old.pdf", "review")
        cur = await db.execute("SELECT COUNT(*) AS n FROM findings")
        assert (await cur.fetchone())["n"] == 1


@pytest.mark.asyncio
async def test_double_init_is_idempotent_and_keeps_verdict_rows():
    async with aiosqlite.connect(":memory:") as db:
        await _seed_v23_db(db)
        await init_schema(db)
        await migrate(db)
        await _insert_verdict(db, verdict="rejected", reviewer_note="重复文本")
        await init_schema(db)
        await migrate(db)
        cur = await db.execute("SELECT verdict, reviewer_note FROM finding_verdicts")
        rows = await cur.fetchall()
        assert len(rows) == 1
        assert rows[0]["verdict"] == "rejected"
        assert rows[0]["reviewer_note"] == "重复文本"


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [
    {"verdict": "pending"},                            # 拍板 b：pending 不入账
    {"verdict": "rejected", "reviewer_note": None},    # 无理由驳回（NULL）
    {"verdict": "rejected", "reviewer_note": " \t\n"},  # 全空白理由
    {"origin": "bot"},                                 # 非法来源
    {"fingerprint": "0123456789abcdef"},               # 无版本前缀
    {"fingerprint": "fp-v1"},                          # 前缀缺冒号分隔
])
async def test_check_constraints_reject_bad_verdicts(bad):
    async with aiosqlite.connect(":memory:") as db:
        await _seed_v23_db(db)
        await init_schema(db)
        await migrate(db)
        with pytest.raises(sqlite3.IntegrityError):
            await _insert_verdict(db, **bad)


@pytest.mark.asyncio
async def test_valid_verdicts_accepted():
    async with aiosqlite.connect(":memory:") as db:
        await _seed_v23_db(db)
        await init_schema(db)
        await migrate(db)
        await _insert_verdict(db, verdict="confirmed")
        await _insert_verdict(db, finding_id=2, verdict="rejected",
                              reviewer_note="与上文重复")
        await _insert_verdict(db, finding_id=3, verdict="corrected",
                              corrected_text="修正后的表述")
        await _insert_verdict(db, finding_id=4, verdict="confirmed",
                              origin="arbitration")
        cur = await db.execute("SELECT COUNT(*) AS n FROM finding_verdicts")
        assert (await cur.fetchone())["n"] == 4


@pytest.mark.asyncio
async def test_foreign_key_blocks_orphan_job():
    async with aiosqlite.connect(":memory:") as db:
        await _seed_v23_db(db)
        await init_schema(db)
        await migrate(db)
        await db.execute("PRAGMA foreign_keys=ON")
        with pytest.raises(sqlite3.IntegrityError):
            await _insert_verdict(db, job_id="ghost")


def test_migration_body_has_no_ddl_single_source():
    """v14 规矩：DDL 只在 schema.sql；迁移体写 DDL 是死代码 + 漂移源。"""
    tree = ast.parse(inspect.getsource(_migrate_v24))
    fn = tree.body[0]
    body = fn.body
    if (body and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)):
        body = body[1:]  # 去掉 docstring（里面允许解释 CREATE 这个词）
    for node in body:
        for sub in ast.walk(node):
            if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                upper = sub.value.upper()
                assert "CREATE " not in upper, "_migrate_v24 不得写 DDL（v14 规矩）"
                assert "ALTER " not in upper, "_migrate_v24 不得写 DDL（v14 规矩）"
    schema = (Path(__file__).resolve().parents[2] / "db" / "schema.sql").read_text(
        encoding="utf-8"
    )
    assert "CREATE TABLE IF NOT EXISTS finding_verdicts" in schema, (
        "schema.sql 必须声明 finding_verdicts（唯一声明处，防两边都空）"
    )