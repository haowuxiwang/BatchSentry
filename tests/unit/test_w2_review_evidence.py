"""W2：证据并排的纯函数（OCR 值解析 / 结构化定位 / 复读使用度量）。"""
from __future__ import annotations

from core.review_evidence import (
    build_evidence_payload,
    find_structured_value,
    parse_ocr_values,
)
from core.review_timing import summarize_evidence_usage


class TestParseOcrValues:
    def test_standard_value(self):
        got = parse_ocr_values("残留溶剂: spec=≤0.5%, value=0.3")
        assert got["target"] == "残留溶剂"
        assert got["spec"] == "≤0.5%"
        assert got["value"] == "0.3"
        assert got["where"] == ""

    def test_matrix_actual_with_time(self):
        got = parse_ocr_values("12:10 残留溶剂: spec=≤0.5%, actual=0.3")
        assert got["where"] == "12:10"
        assert got["target"] == "残留溶剂"
        assert got["value"] == "0.3"

    def test_unparseable_returns_raw(self):
        got = parse_ocr_values("签名栏为空，未见姓名")
        assert got == {"raw": "签名栏为空，未见姓名"}

    def test_empty(self):
        assert parse_ocr_values("") == {}

    def test_multiple_entries_only_first(self):
        got = parse_ocr_values(
            "残留溶剂: spec=≤0.5%, value=0.3；另一个: spec=1, value=2"
        )
        assert got["value"] == "0.3"


class TestStructuredLookup:
    PAGE = {
        "steps": [
            {
                "parameters": [
                    {"name": "残留溶剂", "spec": "≤0.5%", "value": "0.3",
                     "unit": "%", "value_source": "printed"},
                    {"name": "pH", "spec": "4.0~7.0", "value": "6.2"},
                ]
            }
        ]
    }

    def test_exact_match(self):
        got = find_structured_value(self.PAGE, "残留溶剂")
        assert got is not None
        assert got["value"] == "0.3"
        assert got["unit"] == "%"

    def test_loose_substring_match(self):
        got = find_structured_value(self.PAGE, "中和后 pH")
        assert got is not None
        assert got["name"] == "pH"

    def test_no_match(self):
        assert find_structured_value(self.PAGE, "收率") is None
        assert find_structured_value(None, "残留溶剂") is None
        assert find_structured_value(self.PAGE, "   ") is None
        assert find_structured_value({"foo": 1}, "残留溶剂") is None

    def test_matrix_cell(self):
        page = {
            "steps": [{
                "measurements": [
                    {"time": "12:10", "values": {"残留溶剂": {"spec": "≤0.5%",
                                                              "actual": "0.3"}}}
                ]
            }]
        }
        got = find_structured_value(page, "残留溶剂")
        assert got is not None
        assert got["value"] == "0.3"


class TestBuildPayload:
    def test_crop_only_with_bbox_and_url(self):
        finding = {"id": 1, "page": 3, "ocr_text": "残留溶剂: spec=≤0.5%, value=0.3"}
        payload = build_evidence_payload(
            finding,
            region_ref={"page_bbox": [0.1, 0.2, 0.6, 0.7]},
            page_total=51,
            crop_url="/api/jobs/j/page/3/crop?bbox=0.1,0.2,0.6,0.7",
        )
        assert payload["crop"]["bbox"] == [0.1, 0.2, 0.6, 0.7]
        assert "非单元格级" in payload["crop"]["label"]
        assert payload["page"] == {"n": 3, "total": 51}

    def test_no_bbox_no_crop(self):
        finding = {"id": 1, "page": 3, "ocr_text": ""}
        payload = build_evidence_payload(finding, crop_url="/x")
        assert payload["crop"] is None
        assert payload["values"] == {}

    def test_aggregate_json_decoded(self):
        finding = {
            "id": 1, "page": 3,
            "aggregate_meta": '{"family":"reviewer","count":9,"pages":[1,2]}',
        }
        payload = build_evidence_payload(finding)
        assert payload["aggregate"]["count"] == 9

    def test_bad_aggregate_json_degrades(self):
        finding = {"id": 1, "page": 3, "aggregate_meta": "{not json"}
        payload = build_evidence_payload(finding)
        assert payload["aggregate"] is None


class TestEvidenceUsage:
    def test_open_then_decision(self):
        got = summarize_evidence_usage([
            {"action": "evidence_open", "finding_id": 1,
             "created_at": "2026-11-23 10:00:00"},
            {"action": "finding_update", "finding_id": 1,
             "created_at": "2026-11-23 10:00:30"},
        ])
        assert got["opens"] == 1
        assert got["coverage"] == 1.0
        assert got["median_open_to_decision_s"] == 30

    def test_earliest_open_wins(self):
        got = summarize_evidence_usage([
            {"action": "evidence_open", "finding_id": 1,
             "created_at": "2026-11-23 10:00:10"},
            {"action": "evidence_open", "finding_id": 1,
             "created_at": "2026-11-23 10:00:00"},
            {"action": "finding_update", "finding_id": 1,
             "created_at": "2026-11-23 10:00:20"},
        ])
        assert got["median_open_to_decision_s"] == 20

    def test_decision_before_open_not_paired(self):
        got = summarize_evidence_usage([
            {"action": "finding_update", "finding_id": 1,
             "created_at": "2026-11-23 10:00:00"},
            {"action": "evidence_open", "finding_id": 1,
             "created_at": "2026-11-23 10:00:10"},
        ])
        assert got["decisions_with_evidence"] == 0
        assert got["decisions_without_evidence"] == 1
        assert got["median_open_to_decision_s"] is None

    def test_multiple_decisions_and_invalid_rows(self):
        got = summarize_evidence_usage([
            {"action": "evidence_open", "finding_id": 1,
             "created_at": "2026-11-23 10:00:00"},
            {"action": "finding_update", "finding_id": 1,
             "created_at": "2026-11-23 10:00:10"},
            {"action": "finding_update", "finding_id": 1,
             "created_at": "2026-11-23 10:00:20"},
            {"action": "evidence_open", "finding_id": None,
             "created_at": "2026-11-23 10:00:00"},
            {"action": "finding_update", "finding_id": 2,
             "created_at": "bad-time"},
            {"action": "evidence_open", "finding_id": "not-an-int",
             "created_at": "2026-11-23 10:00:00"},
        ])
        assert got["decisions"] == 2
        assert got["decisions_with_evidence"] == 2
        assert got["median_open_to_decision_s"] == 15

    def test_no_decisions(self):
        got = summarize_evidence_usage([
            {"action": "evidence_open", "finding_id": 1,
             "created_at": "2026-11-23 10:00:00"},
        ])
        assert got["coverage"] is None
        assert got["decisions"] == 0
