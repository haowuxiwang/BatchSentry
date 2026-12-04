"""`scripts/build_real_calibration.py` 的阈值与隐私契约（P0b）。

真实校准快照直接决定 auto 层准入：阈值算错 = 错放免复核；
输出夹带原文 = 隐私泄漏。两条都必须钉死。
"""
from __future__ import annotations

import json

import scripts.build_real_calibration as brc
from scripts.prelabel_annotations import _desc_key


def _rule(rid="R-X", page=1, i=1, desc="时间倒序"):
    return {"id": i, "page": page, "source": "rule", "rule_id": rid,
            "type": "time_reversal", "description": desc}


def _sheet(fs, verdicts):
    """按 uid 建标注表（与 assign_uids 同口径）。"""
    from scripts.score_real_run import assign_uids
    return {uid: {"判定": v} for uid, v in zip(assign_uids(fs), verdicts)}


def _write_findings(path, findings):
    """落盘 findings JSON（verdicts 测试复用），返回路径。"""
    path.write_text(json.dumps(findings, ensure_ascii=False), encoding="utf-8")
    return path


def _write_sheet(path, rows):
    """落盘两列标注表 csv（finding_uid,判定；load_sheet 口径），返回路径。"""
    lines = ["finding_uid,判定"] + [f"{uid},{v}" for uid, v in rows]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_precision_and_insufficient_small_n():
    fs = [_rule(i=i) for i in range(1, 5)]
    cal = brc.build(fs, _sheet(fs, ["正确", "正确", "正确", "误报"]))
    b = cal["per_rule"]["R-X"]
    assert (b["tp"], b["fp"], b["n"], b["precision"]) == (3, 1, 4, 0.75)
    assert not b["sufficient"] and not b["veto"]  # n<10 不 veto


def test_sufficient_threshold():
    fs = [_rule(i=i) for i in range(1, 31)]
    cal = brc.build(fs, _sheet(fs, ["正确"] * 30))
    b = cal["per_rule"]["R-X"]
    assert b["n"] == 30 and b["precision"] == 1.0
    assert b["sufficient"] and not b["veto"]


def test_veto_threshold():
    fs = [_rule(i=i) for i in range(1, 11)]
    cal = brc.build(fs, _sheet(fs, ["正确"] * 8 + ["误报"] * 2))
    b = cal["per_rule"]["R-X"]
    assert b["n"] == 10 and b["precision"] == 0.8
    assert b["veto"] and not b["sufficient"]


def test_unattributed_rule_without_id():
    fs = [_rule(rid=""), _rule(rid=None, i=2)]
    cal = brc.build(fs, {})
    assert cal["unattributed"] == 2 and cal["per_rule"] == {}


def test_non_rule_sources_ignored():
    fs = [{"id": 1, "page": 1, "source": "llm_page", "description": "x"}]
    cal = brc.build(fs, {})
    assert cal["per_rule"] == {} and cal["unattributed"] == 0


def test_unlabeled_not_counted_as_negative():
    fs = [_rule(i=1), _rule(i=2), _rule(i=3)]
    sheet = _sheet(fs, ["正确", "不确定", ""])
    cal = brc.build(fs, sheet)
    assert cal["unlabeled"] == 2
    assert cal["per_rule"]["R-X"]["n"] == 1


def test_desc_key_fallback_when_uid_drifts():
    fs = [_rule(desc="跨运行漂移的描述")]
    sheet = {_desc_key(1, "跨运行漂移的描述"): {"判定": "误报"}}
    cal = brc.build(fs, sheet)
    assert cal["per_rule"]["R-X"]["fp"] == 1


def test_output_contains_no_source_text():
    fs = [_rule(desc="批号 B20250101 秘密描述")]
    cal = brc.build(fs, _sheet(fs, ["正确"]))
    dumped = json.dumps(cal, ensure_ascii=False)
    assert "秘密描述" not in dumped and "B20250101" not in dumped
    assert cal["corpus"] == "real"


def test_main_empty_findings_exit2(tmp_path):
    f = tmp_path / "f.json"
    f.write_text("[]", encoding="utf-8")
    s = tmp_path / "s.csv"
    s.write_text("finding_uid,判定\n", encoding="utf-8")
    assert brc.main(["--findings", str(f), "--sheet", str(s),
                     "--out", str(tmp_path / "o.json")]) == 2


def test_main_missing_sheet_exit2(tmp_path):
    f = tmp_path / "f.json"
    f.write_text(json.dumps([_rule()]), encoding="utf-8")
    assert brc.main(["--findings", str(f), "--sheet", str(tmp_path / "no.csv"),
                     "--out", str(tmp_path / "o.json")]) == 2


def test_main_writes_snapshot(tmp_path):
    fs = [_rule(i=1), _rule(i=2, desc="另一条不同的描述")]
    f = tmp_path / "f.json"
    f.write_text(json.dumps(fs), encoding="utf-8")
    s = tmp_path / "s.csv"
    s.write_text("finding_uid,页号,序号,描述,判定\n1#1,1,1,时间倒序,正确\n",
                 encoding="utf-8-sig")
    out = tmp_path / "o.json"
    assert brc.main(["--findings", str(f), "--sheet", str(s), "--out", str(out)]) == 0
    cal = json.loads(out.read_text(encoding="utf-8"))
    assert cal["per_rule"]["R-X"]["tp"] == 1 and cal["unlabeled"] == 1