"""复核耗时聚合口径（报告页"省时"数字的唯一来源）。"""
from __future__ import annotations

from core.review_timing import (
    format_duration,
    summarize_family_timing,
    summarize_page_dwell,
    summarize_review_timing,
)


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


class TestPageDwell:
    """页驻留口径：只看 page_view 间隔，超上限视为离开。

    埋点只做统计，坏数据（缺 page、时间戳非法、action 不符）一律忽略，
    不能因为统计把复核流程搞挂。
    """

    @staticmethod
    def _pv(ts: str, page: object) -> dict:
        return {"action": "page_view", "created_at": ts,
                "detail": {"action": "page_view", "page": page}}

    def test_dwell_between_consecutive_views(self):
        out = summarize_page_dwell([
            self._pv("2026-11-24 09:00:00", 1),
            self._pv("2026-11-24 09:01:00", 2),
            self._pv("2026-11-24 09:02:00", 1),
        ])
        # 第 1 页两次进入（第二次没有离开时刻，只计访问）、第 2 页一次
        assert out["pages"][1] == {"visits": 2, "dwell_s": 60}
        assert out["pages"][2] == {"visits": 1, "dwell_s": 60}
        assert out["median_dwell_s"] == 60
        assert out["away_visits"] == 0
        assert out["views"] == 3

    def test_gap_over_cap_is_away_not_dwell(self):
        out = summarize_page_dwell([
            self._pv("2026-11-24 09:00:00", 1),
            self._pv("2026-11-24 10:00:00", 2),   # 1 小时：人去吃饭了
        ])
        assert out["away_visits"] == 1
        assert out["pages"][1]["dwell_s"] == 0
        # 没有可测量的离开 ⇒ 中位数缺失，而不是报 0 秒
        assert out["median_dwell_s"] is None

    def test_bad_rows_ignored(self):
        out = summarize_page_dwell([
            {"action": "evidence_open", "created_at": "2026-11-24 09:00:00",
             "detail": '{"page": 1}'},
            {"action": "page_view", "created_at": "bad", "detail": '{"page":1}'},
            {"action": "page_view", "created_at": "2026-11-24 09:00:00",
             "detail": "not-json"},
            {"action": "page_view", "created_at": "2026-11-24 09:00:00",
             "detail": '{"page": 0}'},
            self._pv("2026-11-24 09:00:10", 3),
        ])
        assert out["views"] == 1
        assert out["pages"] == {3: {"visits": 1, "dwell_s": 0}}
        assert out["median_dwell_s"] is None

    def test_empty(self):
        out = summarize_page_dwell([])
        assert out["views"] == 0
        assert out["pages"] == {}
        assert out["median_dwell_s"] is None
        assert out["away_visits"] == 0


class TestFamilyTiming:
    """族摘要覆盖：一次裁决替人省了几条逐条核对。"""

    @staticmethod
    def _update(fid: int, ts: str = "2026-11-24 09:00:00") -> dict:
        return {"action": "finding_update", "finding_id": fid,
                "created_at": ts, "detail": "{}"}

    def test_covered_counts_members(self):
        findings = [
            {"id": 7, "aggregate_meta": {"family": "signature", "count": 27}},
            {"id": 8, "aggregate_meta": '{"family": "date", "count": 21}'},
            {"id": 9, "aggregate_meta": None},        # 普通逐条，无族
        ]
        out = summarize_family_timing(
            [self._update(7), self._update(7), self._update(8), self._update(9)],
            findings,
        )
        assert out["decisions"] == 3          # 9 号没有族，不计入
        assert out["covered"] == 75           # 27*2 + 21
        assert out["per_decision"] == 25.0
        assert out["families"]["signature"] == {"decisions": 2, "covered": 54}
        assert out["families"]["date"] == {"decisions": 1, "covered": 21}

    def test_count_falls_back_to_members(self):
        findings = [{"id": 1, "aggregate_meta": {
            "family": "date", "members": [{"page": 1}, {"page": 2}]}}]
        out = summarize_family_timing([self._update(1)], findings)
        assert out["covered"] == 2

    def test_unknown_finding_id_ignored(self):
        out = summarize_family_timing([self._update(999)], [])
        assert out["decisions"] == 0
        assert out["per_decision"] is None
        assert out["families"] == {}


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
