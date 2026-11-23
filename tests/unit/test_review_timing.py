"""复核耗时聚合口径（报告页"省时"数字的唯一来源）。"""
from __future__ import annotations

from core.review_timing import format_duration, summarize_review_timing


class TestSummarize:
    def test_basic_metrics(self):
        events = [
            "2026-11-23 10:00:00",
            "2026-11-23 10:00:00",   # 同秒批量裁决 ⇒ 只算 1 批
            "2026-11-23 10:05:00",
            "2026-11-23 10:20:00",
        ]
        out = summarize_review_timing(events, uploaded_at="2026-11-23 09:50:00")
        assert out["decisions"] == 4
        assert out["batches"] == 3
        assert out["first_decision_lag_s"] == 600
        assert out["review_span_s"] == 1200
        assert out["median_batch_gap_s"] == 600
        assert out["per_decision_s"] == 300.0

    def test_empty_events_not_zero(self):
        out = summarize_review_timing([], uploaded_at="2026-11-23 09:50:00")
        assert out == {
            "decisions": 0, "batches": 0,
            "first_decision_lag_s": None, "review_span_s": None,
            "median_batch_gap_s": None, "per_decision_s": None,
        }

    def test_invalid_and_missing_timestamps_ignored(self):
        out = summarize_review_timing(
            ["", "not-a-time", None, "2026-11-23 10:00:00"],
            uploaded_at="2026-11-23 09:00:00",
        )
        assert out["decisions"] == 1
        assert out["batches"] == 1
        assert out["first_decision_lag_s"] == 3600
        assert out["review_span_s"] == 0
        assert out["median_batch_gap_s"] is None
        assert out["per_decision_s"] == 0.0

    def test_missing_upload_time(self):
        out = summarize_review_timing(["2026-11-23 10:00:00"])
        assert out["first_decision_lag_s"] is None

    def test_clock_skew_clamped(self):
        out = summarize_review_timing(
            ["2026-11-23 09:00:00"], uploaded_at="2026-11-23 10:00:00")
        assert out["first_decision_lag_s"] == 0


class TestFormatDuration:
    def test_seconds_minutes_hours(self):
        assert format_duration(0) == "0 秒"
        assert format_duration(1.5) == "1.5 秒"
        assert format_duration(59) == "59 秒"
        assert format_duration(192) == "3 分 12 秒"
        assert format_duration(3900) == "1 小时 05 分"

    def test_unknown_is_dash(self):
        assert format_duration(None) == "—"
        assert format_duration("bad") == "—"
