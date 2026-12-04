"""阶段③ T3-4/T3-5：真实校准快照的 DB 裁决源（fail-closed + 仲裁优先）。

钉住拍板 b/c/d 的会静默出错的点：
- confirmed→tp / rejected→fp / corrected→单独计数（不参与 precision）；
- 同 (job_id, finding_id) 取最新行（台账只增不改，改判留痕）；
- 同指纹冲突：人工仲裁 xlsx > UI 裁决，覆盖必须留理由；
- 指纹按完整版本前缀分组，fp-v1 / fp-v2 不合并、不互相仲裁；
- fail-closed：verdict 非法 / 指纹非法 / --db 缺表 ⇒ 显式失败，不静默回落。

运行：pytest tests/unit/test_real_calibration_verdicts.py -q
"""
from __future__ import annotations

import json
import sqlite3

import pytest

from core.finding_fingerprint import structured_fingerprint
from scripts.build_real_calibration import _latest_verdicts, build, load_verdicts, main
from tests.unit.test_build_real_calibration import _write_findings, _write_sheet


def _f(fid, rid="date_year_outlier", page=1, desc=None, job_id="J1"):
    return {"id": fid, "job_id": job_id, "page": page, "source": "rule",
            "rule_id": rid, "severity": "warning",
            "description": desc or f"日期年份异常 第{fid}处"}


def _v(vid, f, verdict, *, job_id="J1", source="rule", fp=None,
       origin="ui", note=None):
    return {"id": vid, "job_id": job_id, "finding_id": f["id"],
            "fingerprint": fp if fp is not None else structured_fingerprint(f),
            "page": f["page"], "source": source, "type": "suspicious_date",
            "rule_id": f.get("rule_id"), "user_rule_id": None,
            "verdict": verdict, "origin": origin,
            "reviewer_note": note if note is not None
            else ("测试理由" if verdict == "rejected" else None)}


class TestVerdictLabels:
    def test_confirmed_tp_rejected_fp(self):
        f1, f2 = _f(1), _f(2)
        cal = build([f1, f2], {}, [_v(10, f1, "confirmed"), _v(11, f2, "rejected")])
        b = cal["per_rule"]["date_year_outlier"]
        assert (b["tp"], b["fp"], b["n"]) == (1, 1, 2)
        assert cal["verdicts_applied"] == 2 and cal["unlabeled"] == 0

    def test_corrected_counted_separately_not_in_precision(self):
        f1, f2, f3 = _f(1), _f(2), _f(3)
        cal = build([f1, f2, f3], {}, [
            _v(10, f1, "confirmed"), _v(11, f2, "rejected"),
            _v(12, f3, "corrected"),
        ])
        b = cal["per_rule"]["date_year_outlier"]
        assert (b["tp"], b["fp"], b["corrected"], b["n"]) == (1, 1, 1, 2)
        assert b["precision"] == 0.5, "corrected 不得参与 precision"

    def test_corrected_only_rule_no_zero_division(self):
        f1 = _f(1)
        cal = build([f1], {}, [_v(10, f1, "corrected")])
        b = cal["per_rule"]["date_year_outlier"]
        assert b["n"] == 0 and b["precision"] == 0.0
        assert b["sufficient"] is False and b["veto"] is False

    def test_latest_row_wins_per_finding(self):
        f1 = _f(1)
        # 输入乱序：id 最大者（rejected）才是最新裁决
        cal = build([f1], {}, [_v(11, f1, "rejected"), _v(10, f1, "confirmed")])
        b = cal["per_rule"]["date_year_outlier"]
        assert (b["tp"], b["fp"]) == (0, 1)

    def test_sheet_label_beats_ui_on_same_finding(self):
        f1 = _f(1)
        cal = build([f1], {"J1|1": {"判定": "tp"}}, [_v(10, f1, "rejected")])
        b = cal["per_rule"]["date_year_outlier"]
        assert (b["tp"], b["fp"]) == (1, 0)
        assert cal["arbitration_overrides"] == []

    def test_non_rule_verdict_rows_ignored(self):
        f1 = _f(1)
        cal = build([f1], {}, [_v(10, f1, "confirmed", source="llm_page")])
        assert cal["per_rule"] == {} and cal["unlabeled"] == 1

    def test_unmatched_verdict_disclosed(self):
        f1 = _f(1)
        ghost = _f(99)
        cal = build([f1], {}, [_v(10, ghost, "confirmed")])
        assert cal["verdicts_unmatched"] == 1 and cal["unlabeled"] == 1

    def test_stale_fingerprint_not_applied(self):
        """裁决后结构身份变了（如重分析改 rule_id）⇒ 不套用旧裁决。"""
        f1 = _f(1)
        old = _f(1, rid="other_rule")
        cal = build([f1], {}, [_v(10, old, "confirmed")])
        assert cal["verdicts_stale"] == 1 and cal["unlabeled"] == 1
        assert cal["per_rule"] == {}


class TestArbitration:
    def test_same_fingerprint_sheet_overrides_ui_with_reason(self):
        # 同结构身份（同页/类型/规则），文案不同 ⇒ 同指纹
        f1 = _f(1, desc="日期年份异常 甲")
        f2 = _f(2, desc="日期年份异常 乙")
        assert structured_fingerprint(f1) == structured_fingerprint(f2)
        cal = build([f1, f2], {"J1|1": {"判定": "fp"}}, [_v(10, f2, "confirmed")])
        b = cal["per_rule"]["date_year_outlier"]
        assert (b["tp"], b["fp"]) == (0, 2), "人工仲裁必须胜出"
        assert len(cal["arbitration_overrides"]) == 1
        ov = cal["arbitration_overrides"][0]
        assert ov["ui_label"] == "tp" and ov["arbitration_label"] == "fp"
        assert ov["reason"], "覆盖必须留理由"

    def test_ambiguous_sheet_labels_do_not_propagate(self):
        f1 = _f(1, desc="甲")
        f2 = _f(2, desc="乙")
        f3 = _f(3, desc="丙")
        cal = build([f1, f2, f3],
                    {"J1|1": {"判定": "tp"}, "J1|2": {"判定": "fp"}},
                    [_v(10, f3, "confirmed")])
        b = cal["per_rule"]["date_year_outlier"]
        assert (b["tp"], b["fp"]) == (2, 1), "仲裁自相矛盾时不得传播"
        assert cal["arbitration_overrides"] == []

    def test_cross_job_same_fingerprint_not_arbitrated(self):
        # Round 141 F4：仲裁仅同 job 内传播 —— J1 的 xlsx 标签不得污染
        # J2 里同指纹的 UI 裁决（此前 sheet_fp_labels 只按指纹键，跨 job 串扰）。
        f1 = _f(1, desc="甲", job_id="J1")
        f2 = _f(1, desc="乙", job_id="J2")
        assert structured_fingerprint(f1) == structured_fingerprint(f2)
        cal = build([f1, f2], {"J1|1": {"判定": "fp"}},
                    [_v(10, f2, "confirmed", job_id="J2")])
        b = cal["per_rule"]["date_year_outlier"]
        assert (b["tp"], b["fp"]) == (1, 1), "跨 job 仲裁污染"
        assert cal["arbitration_overrides"] == []

    def test_arbitration_origin_row_not_overridden_by_sheet(self):
        # Round 141 F5：origin='arbitration' 的台账行视同人工仲裁，
        # 不被 xlsx 覆盖，且计入 verdicts_applied。
        f1 = _f(1, desc="甲")
        f2 = _f(2, desc="乙")
        cal = build([f1, f2], {"J1|1": {"判定": "fp"}},
                    [_v(10, f2, "confirmed", origin="arbitration")])
        b = cal["per_rule"]["date_year_outlier"]
        assert (b["tp"], b["fp"]) == (1, 1)
        assert cal["arbitration_overrides"] == []
        assert cal["verdicts_applied"] == 1

    def test_cross_version_fingerprints_never_merge(self):
        f1 = _f(1, desc="甲")
        f2 = _f(2, desc="乙")
        fp_v1 = structured_fingerprint(f1)
        fp_v2 = "fp-v2:" + fp_v1.split(":", 1)[1]
        # fp-v2 的仲裁标签不得影响 fp-v1 的 UI 裁决
        cal = build([f1, f2], {"J1|1": {"判定": "fp"}},
                    [_v(10, f2, "confirmed", fp=fp_v1)])
        assert cal["arbitration_overrides"][0]["fingerprint"] == fp_v1
        cal2 = build([f1, f2], {}, [_v(10, f2, "confirmed", fp=fp_v2)])
        # fp-v2 裁决与 finding 的 fp-v1 身份不一致 ⇒ stale，不入账
        assert cal2["verdicts_stale"] == 1 and cal2["per_rule"] == {}


class TestFailClosed:
    def test_unknown_verdict_raises(self):
        f1 = _f(1)
        with pytest.raises(ValueError, match="verdict"):
            build([f1], {}, [_v(10, f1, "maybe")])

    def test_bad_fingerprint_raises(self):
        f1 = _f(1)
        with pytest.raises(ValueError, match="指纹"):
            build([f1], {}, [_v(10, f1, "confirmed", fp="sha1:abc")])

    def test_bad_origin_raises(self):
        # Round 141 F5：origin 非法 ⇒ 显式失败，不静默当 ui
        f1 = _f(1)
        with pytest.raises(ValueError, match="origin"):
            build([f1], {}, [_v(10, f1, "confirmed", origin="import")])

    def test_rejected_without_reason_raises(self):
        # Round 141 F6：rejected 缺理由（空/纯空白）⇒ 显式失败
        f1 = _f(1)
        with pytest.raises(ValueError, match="理由"):
            build([f1], {}, [_v(10, f1, "rejected", note="")])
        with pytest.raises(ValueError, match="理由"):
            build([f1], {}, [_v(10, f1, "rejected", note="   ")])

    def test_latest_verdicts_empty_ok(self):
        assert _latest_verdicts(None) == {} and _latest_verdicts([]) == {}

    def test_main_db_missing_table_exits_2(self, tmp_path, capsys):
        findings = [_f(1)]
        fp = _write_findings(tmp_path / "f.json", findings)
        sheet = _write_sheet(tmp_path / "s.csv", [("J1|1", "tp")])
        db = tmp_path / "empty.db"
        sqlite3.connect(str(db)).close()
        out = tmp_path / "cal.json"
        assert main(["--findings", str(fp), "--sheet", str(sheet),
                     "--db", str(db), "--out", str(out)]) == 2
        assert not out.exists(), "fail-closed：不得静默回落出快照"
        assert "fail-closed" in capsys.readouterr().err

    def test_main_db_wiring(self, tmp_path):
        f1, f2 = _f(1), _f(2)
        fp = _write_findings(tmp_path / "f.json", [f1, f2])
        sheet = _write_sheet(tmp_path / "s.csv", [])
        db = tmp_path / "app.db"
        con = sqlite3.connect(str(db))
        con.execute(
            "CREATE TABLE finding_verdicts (id INTEGER PRIMARY KEY, "
            "job_id TEXT, finding_id INTEGER, fingerprint TEXT, page INTEGER, "
            "source TEXT, type TEXT, rule_id TEXT, user_rule_id TEXT, "
            "verdict TEXT, origin TEXT, reviewer_note TEXT)")
        for v in (_v(10, f1, "confirmed"), _v(11, f2, "rejected")):
            con.execute(
                "INSERT INTO finding_verdicts (id, job_id, finding_id, "
                "fingerprint, page, source, type, rule_id, user_rule_id, "
                "verdict, origin, reviewer_note) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (v["id"], v["job_id"], v["finding_id"], v["fingerprint"],
                 v["page"], v["source"], v["type"], v["rule_id"],
                 v["user_rule_id"], v["verdict"], v["origin"],
                 v["reviewer_note"]))
        con.commit()
        con.close()
        out = tmp_path / "cal.json"
        assert main(["--findings", str(fp), "--sheet", str(sheet),
                     "--db", str(db), "--out", str(out)]) == 0
        cal = json.loads(out.read_text(encoding="utf-8"))
        b = cal["per_rule"]["date_year_outlier"]
        assert (b["tp"], b["fp"]) == (1, 1)

    def test_load_verdicts_readonly(self, tmp_path):
        db = tmp_path / "app.db"
        con = sqlite3.connect(str(db))
        con.execute("CREATE TABLE finding_verdicts (id INTEGER PRIMARY KEY, "
                    "job_id TEXT, finding_id INTEGER, fingerprint TEXT, "
                    "page INTEGER, source TEXT, type TEXT, rule_id TEXT, "
                    "user_rule_id TEXT, verdict TEXT, origin TEXT, "
                    "reviewer_note TEXT)")
        con.commit()
        con.close()
        assert load_verdicts(str(db)) == []

    def test_load_verdicts_includes_reviewer_note(self, tmp_path):
        # Round 141 F6：SELECT 必须带 reviewer_note，否则理由校验形同虚设
        f1 = _f(1)
        v = _v(10, f1, "rejected", note="日期实为批号尾缀")
        db = tmp_path / "app.db"
        con = sqlite3.connect(str(db))
        con.execute("CREATE TABLE finding_verdicts (id INTEGER PRIMARY KEY, "
                    "job_id TEXT, finding_id INTEGER, fingerprint TEXT, "
                    "page INTEGER, source TEXT, type TEXT, rule_id TEXT, "
                    "user_rule_id TEXT, verdict TEXT, origin TEXT, "
                    "reviewer_note TEXT)")
        con.execute(
            "INSERT INTO finding_verdicts VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (v["id"], v["job_id"], v["finding_id"], v["fingerprint"],
             v["page"], v["source"], v["type"], v["rule_id"],
             v["user_rule_id"], v["verdict"], v["origin"], v["reviewer_note"]))
        con.commit()
        con.close()
        rows = load_verdicts(str(db))
        assert len(rows) == 1
        assert rows[0]["reviewer_note"] == "日期实为批号尾缀"


class TestPrivacy:
    def test_snapshot_contains_no_raw_text(self):
        f1 = _f(1, desc="批号X 日期异常")
        f2 = _f(2, desc="批号Y 日期异常")
        cal = build([f1, f2], {"J1|1": {"判定": "fp"}}, [_v(10, f2, "confirmed")])
        s = json.dumps(cal, ensure_ascii=False)
        assert "批号X" not in s and "批号Y" not in s
        assert "日期异常" not in s