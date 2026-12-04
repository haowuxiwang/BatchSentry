"""阶段③ T3-3：UI 裁决必须回流到 finding_verdicts 台账（schema v24）。

护栏动机：真实校准快照此前只吃人工标注 xlsx，日常复核的裁决不产生任何
校准样本 —— 真实 veto 永远激活不了。本文件钉住回流链路的写侧：

1. confirmed/rejected/corrected 每次裁决**各记一行**（只增不改，pending 不入账）；
2. rejected 必须带有效理由（新 note 或行上既有 note），否则 400 且**零写入**；
3. 指纹用 core.finding_fingerprint.structured_fingerprint（fp-v1 结构键）；
4. 台账行与 UPDATE findings / audit 同一事务（db_lock 内）。

运行：pytest tests/integration/test_finding_verdict_write.py -q
"""
from __future__ import annotations

import pytest
from fastapi import HTTPException

from api.review_write import update_finding
from core.finding_fingerprint import FP_VERSION, structured_fingerprint


async def _seed(db, **cols):
    base = {"page": 3, "type": "suspicious_date", "severity": "warning",
            "description": "复核日期早于当前年份超过10年", "source": "rule",
            "status": "pending", "rule_id": "date_year_outlier"}
    base.update(cols)
    # R141：db/client.py 开 foreign_keys=ON ⇒ findings.job_id 必须有对应 jobs
    # 行。jobs 仅 filename 为 NOT NULL 且无默认（status 有默认），补齐最小行；
    # OR IGNORE 保证同一测试内多次 _seed 幂等。全部为合成占位数据。
    await db.execute(
        "INSERT OR IGNORE INTO jobs (id, filename, status, pdf_path) "
        "VALUES ('job-001', 'synthetic-batch.pdf', 'review', '/tmp/synthetic-batch.pdf')"
    )
    await db.execute(
        "INSERT INTO findings (job_id, page, type, severity, description, "
        "source, status, rule_id, user_rule_id, reviewer_note) "
        "VALUES ('job-001', ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (base["page"], base["type"], base["severity"], base["description"],
         base["source"], base["status"], base["rule_id"],
         base.get("user_rule_id"), base.get("reviewer_note")),
    )
    await db.commit()
    cur = await db.execute("SELECT last_insert_rowid() AS id")
    return (await cur.fetchone())["id"]


async def _verdicts(db):
    cur = await db.execute(
        "SELECT * FROM finding_verdicts WHERE job_id='job-001' ORDER BY id")
    return [dict(r) for r in await cur.fetchall()]


async def _status(db, fid):
    cur = await db.execute("SELECT status FROM findings WHERE id=?", (fid,))
    return (await cur.fetchone())["status"]


class TestVerdictLedgerWrite:
    async def test_confirmed_appends_ledger_row(self, test_db):
        fid = await _seed(test_db)
        await update_finding("job-001", fid, status="confirmed")
        rows = await _verdicts(test_db)
        assert len(rows) == 1
        v = rows[0]
        assert v["finding_id"] == fid and v["verdict"] == "confirmed"
        assert v["origin"] == "ui"
        assert v["page"] == 3 and v["source"] == "rule"
        assert v["type"] == "suspicious_date"
        assert v["rule_id"] == "date_year_outlier"
        cur = await test_db.execute(
            "SELECT page, source, type, rule_id, user_rule_id "
            "FROM findings WHERE id=?", (fid,))
        assert v["fingerprint"] == structured_fingerprint(dict(await cur.fetchone()))
        assert v["fingerprint"].startswith(FP_VERSION + ":")

    async def test_rejected_without_reason_is_400_and_writes_nothing(self, test_db):
        fid = await _seed(test_db)
        with pytest.raises(HTTPException) as ei:
            await update_finding("job-001", fid, status="rejected")
        assert ei.value.status_code == 400
        assert await _verdicts(test_db) == []
        assert await _status(test_db, fid) == "pending", "400 前不得有任何写"

    async def test_rejected_whitespace_reason_is_400(self, test_db):
        fid = await _seed(test_db)
        with pytest.raises(HTTPException) as ei:
            await update_finding("job-001", fid, status="rejected",
                                 reviewer_note="   ")
        assert ei.value.status_code == 400
        assert await _verdicts(test_db) == []

    async def test_rejected_with_reason_records_note(self, test_db):
        fid = await _seed(test_db)
        await update_finding("job-001", fid, status="rejected",
                             reviewer_note="模板占位日期，非实际缺陷")
        rows = await _verdicts(test_db)
        assert len(rows) == 1
        assert rows[0]["verdict"] == "rejected"
        assert rows[0]["reviewer_note"] == "模板占位日期，非实际缺陷"

    async def test_rejected_falls_back_to_existing_note(self, test_db):
        fid = await _seed(test_db, reviewer_note="此前已记录的驳回理由")
        await update_finding("job-001", fid, status="rejected")
        rows = await _verdicts(test_db)
        assert len(rows) == 1
        assert rows[0]["reviewer_note"] == "此前已记录的驳回理由"

    async def test_corrected_records_corrected_text(self, test_db):
        fid = await _seed(test_db)
        await update_finding("job-001", fid, status="corrected",
                             corrected_text="2025.06.03")
        rows = await _verdicts(test_db)
        assert len(rows) == 1
        assert rows[0]["verdict"] == "corrected"
        assert rows[0]["corrected_text"] == "2025.06.03"

    async def test_pending_and_note_only_do_not_write_ledger(self, test_db):
        fid = await _seed(test_db)
        await update_finding("job-001", fid, status="confirmed")
        await update_finding("job-001", fid, status="pending")
        await update_finding("job-001", fid, reviewer_note="补充意见")
        rows = await _verdicts(test_db)
        assert len(rows) == 1, "pending / 仅改 note 不得产生台账行"
        assert rows[0]["verdict"] == "confirmed"

    async def test_ledger_is_append_only_latest_wins(self, test_db):
        fid = await _seed(test_db)
        await update_finding("job-001", fid, status="confirmed")
        await update_finding("job-001", fid, status="rejected",
                             reviewer_note="改判：复核后认为误报")
        rows = await _verdicts(test_db)
        assert len(rows) == 2, "台账只增不改 —— 改判必须留痕"
        assert [r["verdict"] for r in rows] == ["confirmed", "rejected"]
        assert rows[-1]["id"] > rows[0]["id"]

    async def test_user_rule_id_copied_to_ledger(self, test_db):
        fid = await _seed(test_db, rule_id=None, user_rule_id="UR-7")
        await update_finding("job-001", fid, status="confirmed")
        rows = await _verdicts(test_db)
        assert rows[0]["user_rule_id"] == "UR-7"
        assert rows[0]["rule_id"] is None


class TestVerdictWriteAtomicity:
    """R141 P1：中途失败必须整笔回滚。

    共享单连接 + 全局 db_lock：失败事务若不回滚，未决写会挂在连接上，
    锁释放后**下一个任意写者的 commit** 把半写态固化（UPDATE 生效而
    audit/台账缺失）。注入点选 insert_audit（UPDATE 之后、台账之前）。
    """

    async def test_midway_failure_rolls_back_and_next_commit_stays_clean(
        self, test_db, monkeypatch
    ):
        fid = await _seed(test_db)

        async def _boom(*args, **kwargs):
            raise RuntimeError("故障注入：audit 写入中途失败（合成）")

        monkeypatch.setattr("api.review_write.insert_audit", _boom)
        with pytest.raises(RuntimeError):
            await update_finding("job-001", fid, status="confirmed")

        # 同一共享连接上，未回滚的 UPDATE 对本连接立即可见 ⇒ 直接钉原值。
        assert await _status(test_db, fid) == "pending", "失败事务未回滚"
        cur = await test_db.execute(
            "SELECT COUNT(*) AS n FROM audit_log "
            "WHERE job_id='job-001' AND action='finding_update'")
        assert (await cur.fetchone())["n"] == 0
        assert await _verdicts(test_db) == []

        # 随后另一笔正常写提交 ⇒ 半写态不得被这笔 commit 固化。
        monkeypatch.undo()
        fid2 = await _seed(test_db, page=4, description="另一条合成缺陷")
        await update_finding("job-001", fid2, status="confirmed")
        assert await _status(test_db, fid) == "pending", "半写态被后续 commit 固化"
        assert await _status(test_db, fid2) == "confirmed"
        rows = await _verdicts(test_db)
        assert [r["finding_id"] for r in rows] == [fid2]
        cur = await test_db.execute(
            "SELECT COUNT(*) AS n FROM audit_log "
            "WHERE job_id='job-001' AND action='finding_update'")
        assert (await cur.fetchone())["n"] == 1
        # 审计链锚点与 audit 行同事务推进：回滚必须连锚点一起回退，
        # 否则后续正常写会留下「锚点比链超前」的假截断。
        from db.audit import verify_audit_chain
        assert (await verify_audit_chain(test_db))["ok"] is True


class TestNoteOnlyRejectedReason:
    """R141 P2：仅改 note（status=None）不得清空已 rejected 行的当前态理由。"""

    async def test_note_only_empty_on_rejected_is_400(self, test_db):
        fid = await _seed(test_db, status="rejected", reviewer_note="既有驳回理由")
        with pytest.raises(HTTPException) as ei:
            await update_finding("job-001", fid, reviewer_note="")
        assert ei.value.status_code == 400
        cur = await test_db.execute(
            "SELECT reviewer_note FROM findings WHERE id=?", (fid,))
        assert (await cur.fetchone())["reviewer_note"] == "既有驳回理由"
        assert await _verdicts(test_db) == []

    async def test_note_only_whitespace_on_rejected_is_400(self, test_db):
        fid = await _seed(test_db, status="rejected", reviewer_note="既有驳回理由")
        with pytest.raises(HTTPException) as ei:
            await update_finding("job-001", fid, reviewer_note="   ")
        assert ei.value.status_code == 400
        assert await _status(test_db, fid) == "rejected"

    async def test_note_only_nonempty_updates_without_ledger_row(self, test_db):
        fid = await _seed(test_db, status="rejected", reviewer_note="既有驳回理由")
        await update_finding("job-001", fid, reviewer_note="补充后的驳回理由")
        cur = await test_db.execute(
            "SELECT status, reviewer_note FROM findings WHERE id=?", (fid,))
        row = await cur.fetchone()
        assert row["status"] == "rejected"
        assert row["reviewer_note"] == "补充后的驳回理由"
        assert await _verdicts(test_db) == [], "仅改 note 不得产生台账行"