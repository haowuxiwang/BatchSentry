"""W2：裁剪切图 / 证据读接口 / evidence_open 埋点的 HTTP 边界测试。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient


@pytest_asyncio.fixture
async def client(test_db):
    from main import app
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://localhost:8000"
    ) as c:
        yield c


def _make_pdf(path: Path) -> Path:
    import fitz
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = fitz.open()
    page = doc.new_page(width=400, height=600)
    page.insert_text((40, 60), "batch record: residual solvent 0.3")
    page.insert_text((40, 90), "reviewer signature: ____")
    doc.save(str(path))
    doc.close()
    return path


async def _insert_job(db, job_id: str, pdf_path: str, total_pages: int = 1):
    await db.execute(
        "INSERT INTO jobs (id, filename, status, pdf_path, total_pages) "
        "VALUES (?, ?, 'review', ?, ?)",
        (job_id, Path(pdf_path).name, pdf_path, total_pages),
    )
    await db.commit()


async def _insert_page(db, job_id: str, *, structured=None, regions=None):
    await db.execute(
        "INSERT INTO page_cache (job_id, page, structured_json, regions_json) "
        "VALUES (?, 1, ?, ?)",
        (
            job_id,
            json.dumps(structured or {}, ensure_ascii=False),
            json.dumps(regions or {}, ensure_ascii=False),
        ),
    )
    await db.commit()


async def _insert_finding(db, job_id: str, *, desc: str, ocr: str,
                          page: int = 1) -> int:
    await db.execute(
        "INSERT INTO findings (job_id, page, type, severity, description, "
        "ocr_text, source, status) VALUES (?, ?, 'param_out_of_spec', "
        "'warning', ?, ?, 'rule', 'pending')",
        (job_id, page, desc, ocr),
    )
    await db.commit()
    cur = await db.execute("SELECT last_insert_rowid() AS id")
    return int((await cur.fetchone())["id"])


def _make_red_pdf(path: Path, *, rotate: bool = False) -> Path:
    import fitz
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = fitz.open()
    page = doc.new_page(width=400, height=600)
    page.draw_rect(fitz.Rect(40, 60, 80, 120), color=(1, 0, 0), fill=(1, 0, 0))
    if rotate:
        page.set_rotation(90)
    doc.save(str(path))
    doc.close()
    return path


def _jpeg_red_ratio(data: bytes) -> float:
    import io
    from PIL import Image
    img = Image.open(io.BytesIO(data)).convert("RGB")
    pixels = list(img.getdata())
    red = sum(1 for r, g, b in pixels if r > 180 and g < 90 and b < 90)
    return red / max(1, len(pixels))


class TestCropEndpoint:
    @pytest.mark.asyncio
    async def test_crop_content_matches_bbox(self, client, test_db, tmp_path):
        pdf = _make_red_pdf(tmp_path / "output" / "red.pdf")
        await _insert_job(test_db, "red", str(pdf))
        # 红块 (40,60)-(80,120) / 页面 400x600 ⇒ 取内部一小块，避免白边稀释。
        r = await client.get(
            "/api/jobs/red/page/1/crop?bbox=0.12,0.12,0.18,0.18&pad=0"
        )
        assert r.status_code == 200
        assert _jpeg_red_ratio(r.content) > 0.5

    @pytest.mark.asyncio
    async def test_rotated_page_crop_uses_rendered_space(self, client, test_db, tmp_path):
        # /Rotate 90（顺时针）后渲染图 600x400；点 (x,y) → (600-y, x)。
        # 红块 (40,60)-(80,120) → x 480..540 / y 40..80 ⇒ 归一化
        # (0.8,0.1)-(0.9,0.2)。取内部小块避免白边。
        pdf = _make_red_pdf(tmp_path / "output" / "redrot.pdf", rotate=True)
        await _insert_job(test_db, "redrot", str(pdf))
        r = await client.get(
            "/api/jobs/redrot/page/1/crop?bbox=0.82,0.12,0.88,0.18&pad=0"
        )
        assert r.status_code == 200
        assert _jpeg_red_ratio(r.content) > 0.5

    @pytest.mark.asyncio
    async def test_crop_success_and_etag(self, client, test_db, tmp_path):
        pdf = _make_pdf(tmp_path / "output" / "crop.pdf")
        await _insert_job(test_db, "cropjob", str(pdf))
        r = await client.get(
            "/api/jobs/cropjob/page/1/crop?bbox=0.05,0.05,0.55,0.35&pad=0.1"
        )
        assert r.status_code == 200
        assert r.headers["content-type"] == "image/jpeg"
        assert r.content[:2] == b"\xff\xd8"  # JPEG SOI
        etag = r.headers.get("etag")
        assert etag
        r2 = await client.get(
            "/api/jobs/cropjob/page/1/crop?bbox=0.05,0.05,0.55,0.35&pad=0.1",
            headers={"If-None-Match": etag},
        )
        assert r2.status_code == 304

    @pytest.mark.asyncio
    @pytest.mark.parametrize("bbox", [
        "0.1,0.2", "0.6,0.2,0.1,0.7", "nan,0,0.5,0.5", "-0.1,0,0.5,0.5",
        "0,0,1.5,0.5",
    ])
    async def test_invalid_bbox_rejected(self, client, test_db, tmp_path, bbox):
        pdf = _make_pdf(tmp_path / "output" / "badbb.pdf")
        await _insert_job(test_db, "badbb", str(pdf))
        r = await client.get(f"/api/jobs/badbb/page/1/crop?bbox={bbox}")
        assert r.status_code == 400

    @pytest.mark.asyncio
    async def test_non_numeric_bbox(self, client, test_db, tmp_path):
        pdf = _make_pdf(tmp_path / "output" / "nonnum.pdf")
        await _insert_job(test_db, "nonnum", str(pdf))
        r = await client.get("/api/jobs/nonnum/page/1/crop?bbox=a,0,0.5,0.5")
        assert r.status_code == 400

    @pytest.mark.asyncio
    async def test_path_traversal_blocked(self, client, test_db, tmp_path):
        outside = _make_pdf(tmp_path / "outside" / "secret.pdf")
        await _insert_job(test_db, "traversal", str(outside))
        r = await client.get(
            "/api/jobs/traversal/page/1/crop?bbox=0,0,0.5,0.5"
        )
        assert r.status_code == 403

    @pytest.mark.asyncio
    async def test_missing_and_corrupt_pdf(self, client, test_db, tmp_path):
        missing = tmp_path / "output" / "missing.pdf"
        await _insert_job(test_db, "missing", str(missing))
        r = await client.get(
            "/api/jobs/missing/page/1/crop?bbox=0,0,0.5,0.5"
        )
        assert r.status_code == 404

        corrupt = tmp_path / "output" / "corrupt.pdf"
        corrupt.parent.mkdir(parents=True, exist_ok=True)
        corrupt.write_bytes(b"not a pdf")
        await _insert_job(test_db, "corrupt", str(corrupt))
        r = await client.get(
            "/api/jobs/corrupt/page/1/crop?bbox=0,0,0.5,0.5"
        )
        assert r.status_code == 500

    @pytest.mark.asyncio
    async def test_pad_out_of_range(self, client, test_db, tmp_path):
        pdf = _make_pdf(tmp_path / "output" / "badpad.pdf")
        await _insert_job(test_db, "badpad", str(pdf))
        r = await client.get(
            "/api/jobs/badpad/page/1/crop?bbox=0,0,0.5,0.5&pad=2"
        )
        assert r.status_code == 400

    @pytest.mark.asyncio
    async def test_unknown_job_and_page(self, client, test_db, tmp_path):
        r = await client.get("/api/jobs/nope/page/1/crop?bbox=0,0,0.5,0.5")
        assert r.status_code == 404
        pdf = _make_pdf(tmp_path / "output" / "cpage.pdf")
        await _insert_job(test_db, "cpage", str(pdf))
        r = await client.get("/api/jobs/cpage/page/9/crop?bbox=0,0,0.5,0.5")
        assert r.status_code == 404

    @pytest.mark.asyncio
    async def test_non_local_rejected(self, test_db):
        from main import app
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://evil.com:8000"
        ) as c:
            r = await c.get("/api/jobs/x/page/1/crop?bbox=0,0,0.5,0.5")
        assert r.status_code == 403


class TestEvidenceEndpoint:
    @pytest.mark.asyncio
    async def test_values_structured_and_crop(self, client, test_db, tmp_path):
        pdf = _make_pdf(tmp_path / "output" / "evid.pdf")
        await _insert_job(test_db, "evid", str(pdf), total_pages=1)
        await _insert_page(
            test_db, "evid",
            structured={"steps": [{"parameters": [{
                "name": "残留溶剂", "spec": "≤0.5%", "value": "0.3",
                "unit": "%", "value_source": "printed",
            }]}]},
            regions={"space_aspect": 0.67, "regions": [{
                "label": "table", "bbox": [0.05, 0.10, 0.55, 0.30],
                "text": "残留溶剂 规格 ≤0.5% 实测 0.3",
            }]},
        )
        fid = await _insert_finding(
            test_db, "evid", desc="残留溶剂实测值 0.3 超过规格",
            ocr="残留溶剂: spec=≤0.5%, value=0.3",
        )
        r = await client.get(f"/api/jobs/evid/findings/{fid}/evidence")
        assert r.status_code == 200
        data = r.json()
        assert data["values"]["target"] == "残留溶剂"
        assert data["values"]["value"] == "0.3"
        assert data["structured"]["value"] == "0.3"
        assert data["crop"]["url"].startswith("/api/jobs/evid/page/1/crop?")
        assert data["page"] == {"n": 1, "total": 1}
        assert data["reread"] == []

    @pytest.mark.asyncio
    async def test_no_region_means_no_crop(self, client, test_db, tmp_path):
        pdf = _make_pdf(tmp_path / "output" / "evid2.pdf")
        await _insert_job(test_db, "evid2", str(pdf))
        await _insert_page(test_db, "evid2", regions={"regions": []})
        fid = await _insert_finding(
            test_db, "evid2", desc="某问题", ocr="无结构化格式",
        )
        r = await client.get(f"/api/jobs/evid2/findings/{fid}/evidence")
        assert r.status_code == 200
        data = r.json()
        assert data["crop"] is None
        assert data["values"] == {"raw": "无结构化格式"}

    @pytest.mark.asyncio
    async def test_unknown_finding_404(self, client, test_db):
        r = await client.get("/api/jobs/x/findings/99999/evidence")
        assert r.status_code == 404

    @pytest.mark.asyncio
    async def test_no_page_cache_still_returns_values(self, client, test_db, tmp_path):
        pdf = _make_pdf(tmp_path / "output" / "nocache.pdf")
        await _insert_job(test_db, "nocache", str(pdf))
        fid = await _insert_finding(
            test_db, "nocache", desc="某问题",
            ocr="残留溶剂: spec=≤0.5%, value=0.3",
        )
        r = await client.get(f"/api/jobs/nocache/findings/{fid}/evidence")
        assert r.status_code == 200
        data = r.json()
        assert data["structured"] is None
        assert data["crop"] is None


class TestReviewEventEndpoint:
    @pytest.mark.asyncio
    async def test_evidence_open_logged(self, client, test_db, tmp_path):
        pdf = _make_pdf(tmp_path / "output" / "evt.pdf")
        await _insert_job(test_db, "evt", str(pdf))
        fid = await _insert_finding(
            test_db, "evt", desc="某问题", ocr="证据文本",
        )
        r = await client.post(
            "/api/jobs/evt/review-events",
            json={"action": "evidence_open", "finding_id": fid},
        )
        assert r.status_code == 200 and r.json()["ok"] is True
        cur = await test_db.execute(
            "SELECT action, finding_id FROM audit_log WHERE job_id = 'evt' "
            "AND action = 'evidence_open'"
        )
        row = await cur.fetchone()
        assert row is not None and row["finding_id"] == fid

    @pytest.mark.asyncio
    async def test_page_view_logged(self, client, test_db, tmp_path):
        """页驻留埋点：写 audit_log，detail 带页码，时间戳由服务端生成。"""
        pdf = _make_pdf(tmp_path / "output" / "pv.pdf")
        await _insert_job(test_db, "pv", str(pdf))
        r = await client.post(
            "/api/jobs/pv/review-events",
            json={"action": "page_view", "page": 7},
        )
        assert r.status_code == 200 and r.json()["ok"] is True
        cur = await test_db.execute(
            "SELECT finding_id, detail, created_at FROM audit_log "
            "WHERE job_id = 'pv' AND action = 'page_view'"
        )
        row = await cur.fetchone()
        assert row is not None
        assert row["finding_id"] is None          # 页事件不挂 finding
        assert '"page": 7' in row["detail"]
        assert row["created_at"]                  # 服务端时间戳

    @pytest.mark.asyncio
    async def test_page_view_rejects_bad_page(self, client, test_db, tmp_path):
        pdf = _make_pdf(tmp_path / "output" / "pv2.pdf")
        await _insert_job(test_db, "pv2", str(pdf))
        for bad in (None, 0, -1, "abc", True):
            r = await client.post(
                "/api/jobs/pv2/review-events",
                json={"action": "page_view", "page": bad},
            )
            assert r.status_code == 400, f"page={bad!r} 应被拒绝"

    @pytest.mark.asyncio
    async def test_page_view_unknown_job_404(self, client, test_db):
        r = await client.post(
            "/api/jobs/nope/review-events",
            json={"action": "page_view", "page": 3},
        )
        assert r.status_code == 404

    @pytest.mark.asyncio
    async def test_bad_action_rejected(self, client, test_db):
        r = await client.post(
            "/api/jobs/x/review-events",
            json={"action": "auto_approve", "finding_id": 1},
        )
        assert r.status_code == 400

    @pytest.mark.asyncio
    async def test_unknown_finding_404(self, client, test_db):
        r = await client.post(
            "/api/jobs/x/review-events",
            json={"action": "evidence_open", "finding_id": 999},
        )
        assert r.status_code == 404

    @pytest.mark.asyncio
    async def test_missing_or_non_int_finding_id(self, client, test_db):
        r = await client.post(
            "/api/jobs/x/review-events",
            json={"action": "evidence_open"},
        )
        assert r.status_code == 400
        r = await client.post(
            "/api/jobs/x/review-events",
            json={"action": "evidence_open", "finding_id": "abc"},
        )
        assert r.status_code == 400

    @pytest.mark.asyncio
    async def test_non_local_rejected(self, test_db):
        from main import app
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://evil.com:8000"
        ) as c:
            r = await c.post(
                "/api/jobs/x/review-events",
                json={"action": "evidence_open", "finding_id": 1},
            )
        assert r.status_code == 403
