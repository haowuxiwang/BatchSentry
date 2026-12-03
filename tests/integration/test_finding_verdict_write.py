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