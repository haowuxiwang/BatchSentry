"""模板规格知识库单测 —— 全部合成内容（自编产品名/编号），零真实模板、零真实 LLM。"""
from __future__ import annotations

import copy
import importlib.util
import json
import sqlite3
from pathlib import Path

import fitz
import pytest

from core.rules.base import _normalize_pages
from core.template_spec import backfill_specs, page_quality, probe_dir, store
from core.template_spec.extract import _validate_spec, extract_page_specs
from core.template_spec.store import (
    get_confirmed_specs,
    insert_specs,
    list_specs,
    list_templates,
    register_template,
    set_spec_status,
)

REPO_ROOT = Path(__file__).resolve().parent.parent.parent

# DDL 权威在 db/schema.sql（v25）；测试直接执行它，不维护副本。
_SCHEMA_SQL = (REPO_ROOT / "db" / "schema.sql").read_text(encoding="utf-8")

SYN_TEXT = (
    "合成产品甲批生产记录\n"
    "H3-SOP-99999-R01\n"
    "01 版\n"
    "温度控制在 20-25℃ 范围内，压力不超过0.2MPa。"
)


def _make_pdf(path: Path, text: str | None = None, pages: int = 1) -> Path:
    doc = fitz.open()
    for _ in range(pages):
        page = doc.new_page()
        if text:
            page.insert_text((50, 50), text, fontname="china-s", fontsize=10)
    doc.save(str(path))
    doc.close()
    return path


class FakeLLM:
    def __init__(self, payload=None, exc: Exception | None = None):
        self.payload = payload
        self.exc = exc
        self.calls = []

    async def chat_json(self, system_prompt, user_content, **kwargs):
        self.calls.append((system_prompt, user_content, kwargs))
        if self.exc:
            raise self.exc
        return self.payload


def _load_script(name: str):
    path = REPO_ROOT / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ── probe_dir / page_quality ────────────────────────────────────────


class TestProbe:
    def test_ok_pdf(self, tmp_path):
        _make_pdf(tmp_path / "a.pdf", SYN_TEXT)
        out = probe_dir(tmp_path)
        assert len(out) == 1
        e = out[0]
        assert e["status"] == "ok"
        assert e["file_code"] == "H3-SOP-99999-R01"
        assert e["version"] == "01"
        assert e["title"] == "合成产品甲批生产记录"
        assert e["page_count"] == 1
        assert "20-25℃" in e["page_texts"][0]
        assert e["md5"]

    def test_scanned_and_empty(self, tmp_path):
        _make_pdf(tmp_path / "a_short.pdf", "x")
        _make_pdf(tmp_path / "b_empty.pdf")
        out = {e["filename"]: e for e in probe_dir(tmp_path)}
        assert out["a_short.pdf"]["status"] == "scanned"
        assert out["b_empty.pdf"]["status"] == "scanned"

    def test_corrupt_zero_pages_and_bad_bytes(self, tmp_path):
        # fitz 不允许保存 0 页文档，手工构造最小 0 页 PDF
        (tmp_path / "a_zero.pdf").write_bytes(
            b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
            b"2 0 obj<</Type/Pages/Kids[]/Count 0>>endobj\n"
            b"trailer<</Root 1 0 R>>\n%%EOF"
        )
        (tmp_path / "b_bad.pdf").write_bytes(b"this is not a pdf at all")
        out = {e["filename"]: e for e in probe_dir(tmp_path)}
        assert out["a_zero.pdf"]["status"] == "corrupt"
        assert out["b_bad.pdf"]["status"] == "corrupt"
        assert out["b_bad.pdf"]["skip_reason"]

    def test_duplicate_keeps_first(self, tmp_path):
        p = _make_pdf(tmp_path / "a.pdf", SYN_TEXT)
        (tmp_path / "b.pdf").write_bytes(p.read_bytes())
        out = {e["filename"]: e for e in probe_dir(tmp_path)}
        assert out["a.pdf"]["status"] == "ok"
        assert out["b.pdf"]["status"] == "duplicate"
        assert "a.pdf" in out["b.pdf"]["skip_reason"]

    def test_no_file_code_left_empty(self, tmp_path):
        _make_pdf(tmp_path / "a.pdf", "synthetic template line\n" * 4)
        e = probe_dir(tmp_path)[0]
        assert e["status"] == "ok"
        assert e["file_code"] == ""
        assert e["version"] == ""

    def test_version_from_filename(self, tmp_path):
        _make_pdf(tmp_path / "合成03版.pdf", "synthetic template line\n" * 4)
        e = probe_dir(tmp_path)[0]
        assert e["version"] == "03"

    def test_missing_dir_empty(self, tmp_path):
        assert probe_dir(tmp_path / "nope") == []


class TestPageQuality:
    def test_good_text(self):
        assert page_quality(SYN_TEXT) is True

    def test_garbage(self):
        assert page_quality("\ufffd\u0001\u0002" * 50) is False

    def test_empty_and_whitespace(self):
        assert page_quality("") is False
        assert page_quality(" \n\t ") is False

    def test_boundary_half(self):
        assert page_quality("ab\ufffd\ufffd") is True
        assert page_quality("a\ufffd\ufffd") is False


# ── extract 校验四分支 ──────────────────────────────────────────────


PAGE_TEXT = "岗位操作指导：理论产量(114-132)kg，压力0.04-0.05MPa。"


def _spec(**kw):
    base = {"param_name": "理论产量", "spec_raw": "114-132", "unit": "kg",
            "record_field": "", "critical": False,
            "evidence": "理论产量(114-132)kg"}
    base.update(kw)
    return base


class TestExtract:
    async def test_valid_pending(self):
        llm = FakeLLM({"specs": [_spec(critical=True)]})
        out = await extract_page_specs(
            PAGE_TEXT, page_no=3, file_code="H3-SOP-99999-R01",
            version="01", llm=llm)
        assert len(out) == 1
        s = out[0]
        assert s["status"] == "pending"
        assert s["review_reason"] == ""
        assert s["critical"] is True
        assert s["page"] == 3
        assert s["file_code"] == "H3-SOP-99999-R01"
        assert llm.calls and llm.calls[0][1] == PAGE_TEXT

    async def test_ocr_spaces_normalized(self):
        text = "理论产量(11 4- 132 )kg"
        llm = FakeLLM({"specs": [_spec(evidence=text)]})
        out = await extract_page_specs(
            text, page_no=1, file_code="X", version="01", llm=llm)
        assert out[0]["status"] == "pending"

    async def test_unparseable(self):
        llm = FakeLLM({"specs": [_spec(spec_raw="应符合要求")]})
        out = await extract_page_specs(
            PAGE_TEXT, page_no=1, file_code="X", version="01", llm=llm)
        assert out[0]["status"] == "needs_review"
        assert out[0]["review_reason"] == "unparseable"

    async def test_evidence_not_found(self):
        llm = FakeLLM({"specs": [_spec(evidence="不存在的片段114-132")]})
        out = await extract_page_specs(
            PAGE_TEXT, page_no=1, file_code="X", version="01", llm=llm)
        assert out[0]["review_reason"] == "evidence_not_found"

    async def test_number_fabricated(self):
        llm = FakeLLM({"specs": [
            _spec(spec_raw="0.9-1.1MPa", evidence="压力0.04-0.05MPa")]})
        out = await extract_page_specs(
            PAGE_TEXT, page_no=1, file_code="X", version="01", llm=llm)
        assert out[0]["status"] == "needs_review"
        assert out[0]["review_reason"] == "number_not_in_evidence"

    async def test_llm_exception_returns_empty(self):
        llm = FakeLLM(exc=RuntimeError("boom"))
        out = await extract_page_specs(
            PAGE_TEXT, page_no=1, file_code="X", version="01", llm=llm)
        assert out == []

    async def test_illegal_structures_return_empty(self):
        for payload in (None, [], {"specs": "x"}, {"no_specs": []}):
            llm = FakeLLM(payload)
            out = await extract_page_specs(
                PAGE_TEXT, page_no=1, file_code="X", version="01", llm=llm)
            assert out == []

    async def test_non_dict_item_skipped(self):
        llm = FakeLLM({"specs": ["junk", _spec()]})
        out = await extract_page_specs(
            PAGE_TEXT, page_no=1, file_code="X", version="01", llm=llm)
        assert len(out) == 1 and out[0]["status"] == "pending"

    async def test_empty_specs(self):
        llm = FakeLLM({"specs": []})
        out = await extract_page_specs(
            PAGE_TEXT, page_no=1, file_code="X", version="01", llm=llm)
        assert out == []

    def test_validate_non_dict(self):
        assert _validate_spec(None, PAGE_TEXT) == (False, "invalid_item")

    def test_validate_empty_evidence(self):
        ok, reason = _validate_spec(_spec(evidence=""), PAGE_TEXT)
        assert not ok and reason == "evidence_not_found"


# ── store CRUD ──────────────────────────────────────────────────────


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.executescript(_SCHEMA_SQL)
    yield c
    c.close()


def _probe(md5="m1", status="ok"):
    return {"md5": md5, "filename": "syn.pdf", "file_code": "H3-SOP-99999-R01",
            "version": "01", "title": "合成模板", "page_count": 2,
            "status": status, "skip_reason": "" if status == "ok" else status}


def _db_spec(**kw):
    base = {"file_code": "H3-SOP-99999-R01", "version": "01", "page": 1,
            "param_name": "理论产量", "spec_raw": "114-132", "unit": "kg",
            "record_field": "", "critical": True, "evidence": "理论产量(114-132)",
            "status": "pending", "review_reason": ""}
    base.update(kw)
    return base


class TestStore:
    def test_register_idempotent(self, conn):
        tid1 = register_template(conn, _probe())
        tid2 = register_template(conn, _probe())
        assert tid1 == tid2
        assert len(list_templates(conn)) == 1

    def test_register_skipped_status(self, conn):
        register_template(conn, _probe(md5="m2", status="scanned"))
        row = list_templates(conn)[0]
        assert row["status"] == "skipped"
        assert row["skip_reason"] == "scanned"

    def test_insert_and_list_filters(self, conn):
        tid = register_template(conn, _probe())
        insert_specs(conn, tid, [
            _db_spec(),
            _db_spec(param_name="压力", status="needs_review",
                     review_reason="unparseable"),
        ])
        assert len(list_specs(conn)) == 2
        assert len(list_specs(conn, status="pending")) == 1
        assert len(list_specs(conn, template_id=tid)) == 2
        assert len(list_specs(conn, status="pending", template_id=tid)) == 1
        row = list_specs(conn, status="needs_review")[0]
        assert row["review_reason"] == "unparseable"
        assert row["critical"] == 1

    def test_set_status_and_confirmed_at(self, conn):
        tid = register_template(conn, _probe())
        insert_specs(conn, tid, [_db_spec()])
        sid = list_specs(conn)[0]["id"]
        assert set_spec_status(conn, sid, "confirmed", "人工核对无误") is True
        row = get_confirmed_specs(conn, "H3-SOP-99999-R01", "01")[0]
        assert row["status"] == "confirmed"
        assert row["confirmed_at"]
        assert row["reviewer_note"] == "人工核对无误"
        assert set_spec_status(conn, sid, "disabled") is True
        assert get_confirmed_specs(conn, "H3-SOP-99999-R01", "01") == []
        assert set_spec_status(conn, 99999, "pending") is False

    def test_invalid_status_raises(self, conn):
        with pytest.raises(ValueError):
            set_spec_status(conn, 1, "approved")

    def test_confirmed_match_by_code_version(self, conn):
        tid = register_template(conn, _probe())
        insert_specs(conn, tid, [
            _db_spec(status="confirmed"),
            _db_spec(status="confirmed", version="02"),
            _db_spec(status="pending"),
        ])
        rows = get_confirmed_specs(conn, "H3-SOP-99999-R01", "01")
        assert len(rows) == 1 and rows[0]["version"] == "01"


# ── inject 回填 ─────────────────────────────────────────────────────


def _pages(file_code="H3-SOP-99999-R01", version="01", steps=None):
    return _normalize_pages([{
        "page": 5,
        "data": {
            "page_info": {"page_number": 5, "file_code": file_code,
                          "version": version, "product_name": "合成产品甲"},
            "steps": steps if steps is not None else [{
                "step_no": 1, "operation": "合成工序",
                "parameters": [{"name": "理论产量", "value": "120",
                                "spec_range": "", "unit": ""}],
            }],
            "findings": [],
        },
    }])


def _kb(**kw):
    base = {"file_code": "H3-SOP-99999-R01", "version": "01",
            "param_name": "理论产量", "spec_raw": "114-132", "unit": "kg",
            "record_field": "", "status": "confirmed"}
    base.update(kw)
    return base


class TestInject:
    def test_fill_parameter(self):
        pages = _pages()
        res = backfill_specs(pages, [_kb()])
        p = pages[0]["steps"][0]["parameters"][0]
        assert p["spec_range"] == "114-132"
        assert p["unit"] == "kg"
        assert p["spec_source"] == "template_kb"
        assert res["stats"] == {"matched_pages": 1, "filled": 1, "conflicts": 0}
        assert res["findings"] == []

    def test_existing_unit_not_overwritten(self):
        pages = _pages(steps=[{"step_no": 1, "operation": "x", "parameters": [
            {"name": "理论产量", "value": "120", "spec_range": "", "unit": "g"}]}])
        backfill_specs(pages, [_kb()])
        assert pages[0]["steps"][0]["parameters"][0]["unit"] == "g"

    def test_no_match_byte_identical(self):
        pages = _pages(file_code="SYN-MPD-88888-R01")
        before = json.dumps(pages, ensure_ascii=False, sort_keys=True)
        res = backfill_specs(pages, [_kb()])
        after = json.dumps(pages, ensure_ascii=False, sort_keys=True)
        assert before == after
        assert res["stats"] == {"matched_pages": 0, "filled": 0, "conflicts": 0}

    def test_empty_code_or_version_no_match(self):
        for pi_kw in ({"file_code": ""}, {"version": ""}):
            pages = _pages(**pi_kw)
            res = backfill_specs(pages, [_kb()])
            assert res["stats"]["matched_pages"] == 0
        # 规格侧为空同样不匹配
        for sp_kw in ({"file_code": ""}, {"version": ""}):
            res = backfill_specs(_pages(), [_kb(**sp_kw)])
            assert res["stats"]["matched_pages"] == 0

    def test_version_norm_r_prefix(self):
        pages = _pages(version=" R01 ")
        res = backfill_specs(pages, [_kb(version="01")])
        assert res["stats"]["filled"] == 1

    def test_conflict_keeps_original(self):
        pages = _pages(steps=[{"step_no": 1, "operation": "x", "parameters": [
            {"name": "理论产量", "value": "105", "spec_range": "100-110",
             "unit": "kg"}]}])
        res = backfill_specs(pages, [_kb()])
        p = pages[0]["steps"][0]["parameters"][0]
        assert p["spec_range"] == "100-110"
        assert "spec_source" not in p
        assert res["stats"]["conflicts"] == 1
        f = res["findings"][0]
        assert f["type"] == "template_spec_conflict"
        assert f["severity"] == "warning"
        assert f["source"] == "rule" and f["rule_id"] == "TKB"
        assert f["page"] == 5
        assert "100-110" in f["description"] and "114-132" in f["description"]
        assert "理论产量" in f["description"]

    def test_equal_bounds_different_literal_no_conflict(self):
        pages = _pages(steps=[{"step_no": 1, "operation": "x", "parameters": [
            {"name": "理论产量", "value": "120", "spec_range": "114~132"}]}])
        res = backfill_specs(pages, [_kb()])
        assert res["findings"] == []
        assert res["stats"]["filled"] == 0

    def test_unparseable_existing_no_conflict(self):
        pages = _pages(steps=[{"step_no": 1, "operation": "x", "parameters": [
            {"name": "理论产量", "value": "120", "spec_range": "见工艺规程"}]}])
        res = backfill_specs(pages, [_kb()])
        assert res["findings"] == []
        assert pages[0]["steps"][0]["parameters"][0]["spec_range"] == "见工艺规程"

    def test_measurements_fill_and_conflict(self):
        pages = _pages(steps=[{"step_no": 1, "operation": "巡查",
                               "measurements": [{"name": "记录", "values": {
                                   "理论产量": {"actual": "120", "spec": ""},
                                   "别的列": {"actual": "1", "spec": ""},
                                   "坏值": "not-a-dict",
                               }}]}])
        res = backfill_specs(pages, [_kb()])
        v = pages[0]["steps"][0]["measurements"][0]["values"]["理论产量"]
        assert v["spec"] == "114-132"
        assert v["unit"] == "kg"
        assert v["spec_source"] == "template_kb"
        assert res["stats"]["filled"] == 1
        # 冲突分支
        pages2 = _pages(steps=[{"step_no": 1, "operation": "巡查",
                                "measurements": [{"name": "记录", "values": {
                                    "理论产量": {"actual": "105",
                                                 "spec": "100-110"}}}]}])
        res2 = backfill_specs(pages2, [_kb()])
        assert res2["stats"]["conflicts"] == 1

    def test_record_field_and_fullwidth_name(self):
        pages = _pages(steps=[{"step_no": 1, "operation": "x", "parameters": [
            {"name": "理论产量(kg)", "value": "120", "spec_range": ""}]}])
        res = backfill_specs(pages, [_kb(record_field="理论产量(kg)")])
        assert res["stats"]["filled"] == 1
        pages2 = _pages(steps=[{"step_no": 1, "operation": "x", "parameters": [
            {"name": "理论产量", "value": "120", "spec_range": ""}]}])
        res2 = backfill_specs(pages2, [_kb(param_name="理论产量")])
        assert res2["stats"]["filled"] == 1

    def test_empty_specs_and_pages(self):
        pages = _pages()
        before = copy.deepcopy(pages)
        assert backfill_specs(pages, [])["stats"]["filled"] == 0
        assert pages == before
        assert backfill_specs([], [_kb()])["stats"]["matched_pages"] == 0


# ── 脚本冒烟 ────────────────────────────────────────────────────────


class TestScripts:
    def test_calibration_build(self):
        mod = _load_script("build_template_calibration")
        snap = mod.build()
        assert snap["n"] >= 30
        assert snap["precision"] == 1.0
        assert snap["recall"] == 1.0
        assert snap["fp"] == 0 and snap["fn"] == 0

    def test_ingest_dry_run(self, tmp_path, monkeypatch):
        _make_pdf(tmp_path / "a.pdf", SYN_TEXT)
        mod = _load_script("ingest_templates")
        manifest = tmp_path / "out" / "manifest.json"
        monkeypatch.setattr(mod, "MANIFEST_PATH", manifest)
        assert mod.main(["--dir", str(tmp_path), "--dry-run"]) == 0
        entries = json.loads(manifest.read_text(encoding="utf-8"))
        assert entries[0]["status"] == "ok"
        assert "page_texts" not in entries[0]

    def test_ingest_extract_with_fake_llm(self, tmp_path, monkeypatch):
        _make_pdf(tmp_path / "a.pdf", SYN_TEXT)
        mod = _load_script("ingest_templates")
        monkeypatch.setattr(mod, "MANIFEST_PATH", tmp_path / "m.json")
        db_path = tmp_path / "app.db"
        monkeypatch.setattr(mod, "_db_path", lambda: db_path)
        fake = FakeLLM({"specs": [{
            "param_name": "温度", "spec_raw": "20-25℃", "unit": "℃",
            "record_field": "", "critical": False, "evidence": "20-25℃",
        }]})
        monkeypatch.setattr(mod, "_make_llm", lambda provider="internal": fake)
        assert mod.main(["--dir", str(tmp_path), "--extract", "--limit", "1"]) == 0
        c = sqlite3.connect(str(db_path))
        try:
            c.executescript(_SCHEMA_SQL)
            assert len(list_templates(c)) == 1
            rows = list_specs(c)
            assert len(rows) == 1
            assert rows[0]["status"] == "pending"
            assert rows[0]["spec_raw"] == "20-25℃"
        finally:
            c.close()


class TestApiImport:
    def test_router_routes(self):
        import api.templates as m
        paths = {r.path for r in m.router.routes}
        assert "/api/templates" in paths
        assert "/api/templates/specs" in paths
        assert "/api/templates/specs/{spec_id}/status" in paths


class TestApiEndpoints:
    """三个端点全链路：本机守卫 / 计数 / 过滤 / 人工操作（合成 DB，零真实数据）。"""

    @pytest.fixture
    def client(self, tmp_path, monkeypatch):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        import api.templates as m
        from config import config as cfg

        db = tmp_path / "api.db"
        c = sqlite3.connect(str(db))
        c.executescript(_SCHEMA_SQL)
        tid = register_template(c, _probe())
        insert_specs(c, tid, [
            _db_spec(),
            _db_spec(param_name="压力", status="needs_review",
                     review_reason="unparseable"),
            _db_spec(param_name="温度", status="confirmed"),
        ])
        # 第二个模板无规格 → 覆盖默认计数分支
        register_template(c, _probe(md5="m2"))
        c.close()
        monkeypatch.setattr(cfg["app"], "database_path", str(db))
        app = FastAPI()
        app.include_router(m.router)
        # Host 须带端口才命中守卫的 "localhost:" 前缀（默认 80 端口省略会 403）
        with TestClient(app, base_url="http://localhost:58999") as tc:
            yield tc

    def test_is_local_none_request(self):
        import api.templates as m
        assert m._is_local(None) is True

    def test_templates_with_counts(self, client):
        r = client.get("/api/templates")
        assert r.status_code == 200
        ts = r.json()["templates"]
        assert len(ts) == 2
        assert ts[0]["spec_counts"] == {
            "total": 3, "pending": 1, "confirmed": 1,
            "disabled": 0, "needs_review": 1,
        }
        assert ts[1]["spec_counts"]["total"] == 0

    def test_specs_filters(self, client):
        r = client.get("/api/templates/specs")
        assert r.status_code == 200 and len(r.json()["specs"]) == 3
        r = client.get("/api/templates/specs", params={"status": "pending"})
        assert len(r.json()["specs"]) == 1
        r = client.get("/api/templates/specs", params={"template_id": 1})
        assert len(r.json()["specs"]) == 3
        r = client.get("/api/templates/specs", params={"status": "bogus"})
        assert r.status_code == 400

    def test_set_status_flow(self, client):
        sid = client.get("/api/templates/specs",
                         params={"status": "pending"}).json()["specs"][0]["id"]
        r = client.post(f"/api/templates/specs/{sid}/status",
                        json={"status": "confirmed", "reviewer_note": "核对无误"})
        assert r.status_code == 200 and r.json()["ok"] is True
        rows = client.get("/api/templates/specs",
                          params={"status": "confirmed"}).json()["specs"]
        assert any(s["id"] == sid and s["reviewer_note"] == "核对无误"
                   for s in rows)
        r = client.post(f"/api/templates/specs/{sid}/status",
                        json={"status": "approved"})
        assert r.status_code == 400
        r = client.post("/api/templates/specs/99999/status",
                        json={"status": "disabled"})
        assert r.status_code == 404

    def test_non_local_403_all_endpoints(self, client, monkeypatch):
        import core.security as sec
        monkeypatch.setattr(sec, "is_local_request", lambda req: False)
        assert client.get("/api/templates").status_code == 403
        assert client.get("/api/templates/specs").status_code == 403
        assert client.post("/api/templates/specs/1/status",
                           json={"status": "confirmed"}).status_code == 403


class TestEngineKB:
    """engine 注入点（v25）：confirmed 规格 → 规则循环前回填；fail-safe。"""

    def _make_db(self, tmp_path, specs):
        db = tmp_path / "kb.db"
        c = sqlite3.connect(str(db))
        c.executescript(_SCHEMA_SQL)
        tid = register_template(c, _probe())
        insert_specs(c, tid, specs)
        c.close()
        return db

    def test_helper_fills_and_reports_conflict(self, tmp_path, monkeypatch):
        import asyncio

        from config import config as cfg
        from core.rules.engine import _backfill_from_template_kb
        db = self._make_db(tmp_path, [
            _db_spec(status="confirmed"),
            _db_spec(param_name="压力", spec_raw="不超过0.2MPa",
                     unit="MPa", status="confirmed"),
        ])
        monkeypatch.setattr(cfg["app"], "database_path", str(db))
        pages = _pages(steps=[{"step_no": 1, "operation": "x", "parameters": [
            {"name": "理论产量", "value": "140", "spec_range": "", "unit": ""},
            {"name": "压力", "value": "0.1", "spec_range": "0.3-0.5", "unit": ""},
        ]}])
        findings = asyncio.run(_backfill_from_template_kb(pages, "t"))
        ps = pages[0]["steps"][0]["parameters"]
        assert ps[0]["spec_range"] == "114-132"
        assert ps[0]["spec_source"] == "template_kb"
        assert ps[1]["spec_range"] == "0.3-0.5"  # 冲突不改原值
        assert len(findings) == 1
        assert findings[0]["rule_id"] == "TKB"
        assert findings[0]["type"] == "template_spec_conflict"

    def test_helper_fail_safe_no_db(self, tmp_path, monkeypatch):
        import asyncio

        from config import config as cfg
        from core.rules.engine import _backfill_from_template_kb
        monkeypatch.setattr(cfg["app"], "database_path",
                            str(tmp_path / "nonexistent_dir" / "x.db"))
        pages = _pages()
        before = json.dumps(pages, ensure_ascii=False, sort_keys=True)
        assert asyncio.run(_backfill_from_template_kb(pages, "t")) == []
        assert json.dumps(pages, ensure_ascii=False, sort_keys=True) == before

    def test_helper_pending_specs_not_used(self, tmp_path, monkeypatch):
        import asyncio

        from config import config as cfg
        from core.rules.engine import _backfill_from_template_kb
        db = self._make_db(tmp_path, [_db_spec(status="pending")])
        monkeypatch.setattr(cfg["app"], "database_path", str(db))
        pages = _pages()
        assert asyncio.run(_backfill_from_template_kb(pages, "t")) == []
        assert pages[0]["steps"][0]["parameters"][0]["spec_range"] == ""

    def test_analyze_cross_page_r3_judges_filled_spec(self, tmp_path, monkeypatch):
        """端到端：KB 回填 → R3 判超差（零 LLM，全桩）。"""
        import asyncio
        from unittest.mock import AsyncMock, patch

        from config import config as cfg
        from core.rules.engine import analyze_cross_page
        db = self._make_db(tmp_path, [_db_spec(status="confirmed")])
        monkeypatch.setattr(cfg["app"], "database_path", str(db))
        structures = [{
            "page": 5,
            "data": {
                "page_info": {"page_number": 5,
                              "file_code": "H3-SOP-99999-R01", "version": "01"},
                "steps": [{"step_no": 1, "operation": "合成工序",
                           "parameters": [{"name": "理论产量", "value": "140",
                                           "spec_range": "", "unit": ""}],
                           "measurements": []}],
                "findings": [],
            },
        }]
        with patch("core.rules._llm_fallback_check", new=AsyncMock(return_value=[])), \
             patch("core.rules._llm_based_check", new=AsyncMock(return_value=[])):
            findings = asyncio.run(analyze_cross_page(structures, job_id="t"))
        oos = [f for f in findings if f.get("type") == "param_out_of_spec"]
        assert len(oos) == 1
        assert oos[0]["rule_id"] == "R3"
        assert "理论产量" in oos[0]["description"]