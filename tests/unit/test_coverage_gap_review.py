"""api.review 覆盖补齐 — 本地守卫、损坏证据 JSON、备注长度、状态回退、豁免幂等。"""
import json

import pytest
from fastapi import HTTPException

import api.review as review_mod


async def _seed_job(db, job_id="rv-job"):
    await db.execute(
        "INSERT INTO jobs (id, filename, status) VALUES (?, ?, 'review')",
        (job_id, "batch.pdf"),
    )
    await db.commit()


async def _seed_page(db, job_id="rv-job", page=1, ocr_diagnostics=None, regions_json=None,
                     structured_json=None):
    await db.execute(
        "INSERT INTO page_cache (job_id, page, raw_html, ocr_diagnostics, regions_json, "
        "structured_json) VALUES (?, ?, ?, ?, ?, ?)",
        (job_id, page, "<p>x</p>", ocr_diagnostics, regions_json, structured_json),
    )
    await db.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "func,args",
    [
        (review_mod.get_review_stats, ("rv-job",)),
        (review_mod.list_suppressions, ("rv-job",)),
        (review_mod.revert_suppression, ("rv-job", 1)),
        (review_mod.list_findings, ("rv-job",)),
        (review_mod.get_finding, ("rv-job", 1)),
        (review_mod.update_finding, ("rv-job", 1)),
        (review_mod.set_page_exemption, ("rv-job", 1)),
        (review_mod.get_audit_log, ("rv-job",)),
    ],
)
async def test_read_and_write_endpoints_reject_non_local(func, args, monkeypatch):
    """所有复核读写端点统一 403（lines 116/159/226/346/507/539/648/717）。"""
    monkeypatch.setattr("core.security.is_local_request", lambda req: False)
    with pytest.raises(HTTPException) as exc:
        await func(*args, request=object())
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_list_suppressions_broken_evidence_json(test_db):
    """evidence 非法 JSON → 返回 {}，条目仍可见（lines 185-186）。"""
    await _seed_job(test_db)
    await test_db.execute(
        "INSERT INTO finding_suppressions "
        "(job_id, page, type, severity, description, reason, evidence) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("rv-job", 1, "温度越界", "warning", "被抑制", "重复候选", "{not-json"),
    )
    await test_db.commit()
    payload = await review_mod.list_suppressions("rv-job")
    assert payload["count"] == 1
    assert payload["entries"][0]["evidence"] == {}


@pytest.mark.asyncio
async def test_list_findings_ignores_broken_page_json(test_db):
    """页级 structured_json / regions_json 损坏只丢标记，不返回 500（lines 422-431）。"""
    await _seed_job(test_db)
    await _seed_page(test_db, structured_json="{bad", regions_json="{bad")
    await test_db.execute(
        "INSERT INTO findings (job_id, page, type, severity, description, status) "
        "VALUES (?, ?, ?, ?, ?, 'pending')",
        ("rv-job", 1, "时间逻辑", "critical", "工序顺序异常"),
    )
    await test_db.commit()
    payload = await review_mod.list_findings("rv-job")
    assert payload["count"] == 1
    assert payload["findings"][0]["confidence"] > 0
    assert payload["findings"][0]["region_ref"] is None


@pytest.mark.asyncio
async def test_update_finding_rejects_overlong_note(test_db, test_client):
    """reviewer_note 超 2000 字符 → 400（line 553）。"""
    await _seed_job(test_db)
    await test_db.execute(
        "INSERT INTO findings (job_id, page, type, severity, description, status) "
        "VALUES (?, ?, ?, ?, ?, 'pending')",
        ("rv-job", 1, "时间逻辑", "critical", "工序顺序异常"),
    )
    await test_db.commit()
    r = await test_client.post(
        "/api/jobs/rv-job/findings/1", data={"reviewer_note": "x" * 2001}
    )
    assert r.status_code == 400
    assert "reviewer_note" in r.json()["detail"]


@pytest.mark.asyncio
async def test_update_finding_pending_clears_reviewed_at(test_db, test_client):
    """状态回退到 pending 时 reviewed_at 必须清空（line 573）。"""
    await _seed_job(test_db)
    await test_db.execute(
        "INSERT INTO findings "
        "(job_id, page, type, severity, description, status, reviewed_at) "
        "VALUES (?, ?, ?, ?, ?, 'confirmed', '2026-01-01 10:00:00')",
        ("rv-job", 1, "时间逻辑", "critical", "工序顺序异常"),
    )
    await test_db.commit()
    r = await test_client.post("/api/jobs/rv-job/findings/1", data={"status": "pending"})
    assert r.status_code == 200
    row = await (
        await test_db.execute("SELECT status, reviewed_at FROM findings WHERE id = 1")
    ).fetchone()
    assert row["status"] == "pending"
    assert row["reviewed_at"] is None


@pytest.mark.asyncio
async def test_page_exemption_rejects_overlong_reason(test_db, test_client):
    """豁免原因超 500 字符 → 400（line 654）。"""
    await _seed_job(test_db)
    await _seed_page(test_db)
    r = await test_client.post(
        "/api/jobs/rv-job/pages/1/exemption", data={"reason": "x" * 501}
    )
    assert r.status_code == 400
    assert "500" in r.json()["detail"]


@pytest.mark.asyncio
async def test_page_exemption_repairs_broken_diagnostics_json(test_db, test_client):
    """ocr_diagnostics 非 JSON → 重写为合法对象（lines 677-678）。"""
    await _seed_job(test_db)
    await _seed_page(test_db, ocr_diagnostics="{not-json")
    r = await test_client.post(
        "/api/jobs/rv-job/pages/1/exemption", data={"reason": "已核对原图"}
    )
    assert r.status_code == 200
    row = await (
        await test_db.execute(
            "SELECT ocr_diagnostics FROM page_cache WHERE job_id = 'rv-job' AND page = 1"
        )
    ).fetchone()
    diag = json.loads(row["ocr_diagnostics"])
    assert diag["exemption"]["reason"] == "已核对原图"


@pytest.mark.asyncio
async def test_page_exemption_replaces_non_dict_diagnostics(test_db, test_client):
    """ocr_diagnostics 是合法 JSON 但非 dict（列表）→ 重置为 dict（line 680）。"""
    await _seed_job(test_db)
    await _seed_page(test_db, ocr_diagnostics="[]")
    r = await test_client.post(
        "/api/jobs/rv-job/pages/1/exemption", data={"reason": "已核对原图"}
    )
    assert r.status_code == 200
    assert r.json()["exemption"]["reason"] == "已核对原图"
