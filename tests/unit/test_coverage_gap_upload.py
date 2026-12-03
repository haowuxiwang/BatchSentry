"""api.jobs.upload 覆盖补齐 — 非本地守卫、图片转换失败矩阵、DB/启动失败收敛。

注意：line 292（total_bytes==0）与 line 359（PNG 编码为空）分别被前置
`total_bytes < 5` 与 Pillow `save` 失败必抛的约束挡住，属不可达防御代码。
"""
import io
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

import api.jobs as jobs_mod
import api.jobs.upload as upload_mod


def _png_bytes() -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (8, 8), "white").save(buf, format="PNG")
    return buf.getvalue()


@pytest.mark.asyncio
async def test_create_job_rejects_non_local(monkeypatch):
    from fastapi import UploadFile

    monkeypatch.setattr("core.security.is_local_request", lambda req: False)
    upload = UploadFile(file=io.BytesIO(b"%PDF-1.4"), filename="x.pdf")
    with pytest.raises(HTTPException) as exc:
        await upload_mod.create_job(file=upload, request=object())
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_image_conversion_timeout_returns_408(test_db, test_client, monkeypatch):
    """图片转换超时 → 408，且 job 目录被清理（lines 405-409）。"""
    from config import config as _cfg
    from pathlib import Path

    monkeypatch.setattr(upload_mod, "_IMAGE_CONVERT_TIMEOUT_S", 0)
    output_dir = Path(_cfg["app"].output_dir)

    r = await test_client.post(
        "/api/jobs", files={"file": ("x.png", _png_bytes(), "image/png")}
    )
    assert r.status_code == 408
    assert "图片转换超时" in r.json()["detail"]
    assert list(output_dir.iterdir()) == []


@pytest.mark.asyncio
async def test_image_conversion_error_returns_500(test_db, test_client, monkeypatch):
    """图片转换内部异常 → 500，且 job 目录被清理（lines 416-420）。"""
    from config import config as _cfg
    from pathlib import Path

    monkeypatch.setattr(
        upload_mod.asyncio, "to_thread", AsyncMock(side_effect=RuntimeError("boom"))
    )
    output_dir = Path(_cfg["app"].output_dir)

    r = await test_client.post(
        "/api/jobs", files={"file": ("x.png", _png_bytes(), "image/png")}
    )
    assert r.status_code == 500
    assert "图片转换失败" in r.json()["detail"]
    assert list(output_dir.iterdir()) == []


class _InsertFailingDB:
    """只让 INSERT 失败，其余（计数/审计）走真实连接。"""

    def __init__(self, db):
        self._db = db

    def __getattr__(self, name):
        return getattr(self._db, name)

    async def execute(self, sql, *args, **kwargs):
        if sql.lstrip().upper().startswith("INSERT INTO JOBS"):
            raise RuntimeError("insert failed")
        return await self._db.execute(sql, *args, **kwargs)

    async def rollback(self):
        raise RuntimeError("rollback failed")


@pytest.mark.asyncio
async def test_db_insert_failure_cleans_job_dir(test_db, test_client, sample_pdf, monkeypatch):
    """jobs INSERT 失败 → rollback + 删目录 + 500（lines 520-528）。"""
    monkeypatch.setattr(
        upload_mod, "get_db", AsyncMock(return_value=_InsertFailingDB(test_db))
    )

    with open(sample_pdf, "rb") as f:
        content = f.read()
    r = await test_client.post(
        "/api/jobs", files={"file": ("batch.pdf", content, "application/pdf")}
    )
    assert r.status_code == 500
    assert "数据库写入失败" in r.json()["detail"]
    row = await (await test_db.execute("SELECT COUNT(*) FROM jobs")).fetchone()
    assert row[0] == 0


@pytest.mark.asyncio
async def test_launch_failure_marks_job_error(test_db, test_client, sample_pdf, monkeypatch):
    """launch 抛异常 → job 收敛为 error + 500，不留下 pending 黑洞（lines 541-545）。"""
    def _boom(job_id, pdf_path):
        raise RuntimeError("no running loop")

    monkeypatch.setattr(jobs_mod, "launch_pipeline", _boom)

    with open(sample_pdf, "rb") as f:
        content = f.read()
    r = await test_client.post(
        "/api/jobs", files={"file": ("batch.pdf", content, "application/pdf")}
    )
    assert r.status_code == 500
    assert "流水线启动失败" in r.json()["detail"]
    row = await (
        await test_db.execute("SELECT status, error_message FROM jobs")
    ).fetchone()
    assert row["status"] == "error"
    assert row["error_message"]


@pytest.mark.asyncio
async def test_allow_external_persisted_and_audited(
        test_db, test_client, sample_pdf, monkeypatch):
    """H0：upload ?allow_external= 任务级外溢授权。

    true/false ⇒ jobs.allow_external 落 1/0 且 upload 审计留痕；
    省略 ⇒ NULL（跟随全局 llm_external_fallback，默认 fail-closed），
    审计不追加授权字段（无独立决策可记）。
    """
    monkeypatch.setattr(jobs_mod, "launch_pipeline", lambda job_id, pdf_path: None)
    with open(sample_pdf, "rb") as f:
        content = f.read()

    async def _upload(query: str) -> str:
        # 同一内容重复上传需 force（md5 去重）
        r = await test_client.post(
            f"/api/jobs?force=true{query}",
            files={"file": ("batch.pdf", content, "application/pdf")},
        )
        assert r.status_code == 200, r.text
        return r.json()["job_id"]

    jid_yes = await _upload("&allow_external=true")
    jid_no = await _upload("&allow_external=false")
    jid_null = await _upload("")

    cur = await test_db.execute(
        "SELECT id, allow_external FROM jobs ORDER BY created_at, id")
    rows = {r["id"]: r["allow_external"] for r in await cur.fetchall()}
    assert rows[jid_yes] == 1
    assert rows[jid_no] == 0
    assert rows[jid_null] is None

    async def _detail(jid: str) -> str:
        cur = await test_db.execute(
            "SELECT detail FROM audit_log WHERE job_id = ? AND action = 'pipeline_start'",
            (jid,),
        )
        return (await cur.fetchone())["detail"]

    assert "[allow_external=1]" in await _detail(jid_yes)
    assert "[allow_external=0]" in await _detail(jid_no)
    assert "allow_external" not in await _detail(jid_null)
