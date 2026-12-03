"""`scripts/merge_arbitration.py` 的合并纪律契约（P0b）。

金标是准确性的地基：把机器建议当人判合进去 = 拿系统验证系统。
本文件钉死「只合并显式人判、缺依据不合、坏输入退 2 不写盘」。
"""
from __future__ import annotations

import csv
import json

import scripts.merge_arbitration as ma
import scripts.score_real_run as ev


def _fs():
    return [
        {"id": 1, "page": 8, "type": "suspicious_date", "severity": "warning",
         "source": "llm_page", "description": "日期读数异常（甲）"},
        {"id": 2, "page": 8, "type": "suspicious_date", "severity": "warning",
         "source": "llm_page", "description": "日期读数异常（乙）"},
    ]


def _pre(uid, verdict, status):
    return {"finding_uid": uid, "判定": verdict, "机判": verdict, "复核状态": status}


def _arb(uid, verdict, basis):
    return {"finding_uid": uid, "终判": verdict, "依据": basis}


def test_auto_confirm_merges_tp_and_fp():
    fs = _fs()
    rows = [_pre("8#1", "误报", "自动确认"), _pre("8#2", "正确", "自动确认")]
    gold, stats, errors = ma.merge(fs, rows, [], None)
    assert not errors
    assert stats["merged_auto"] == 2
    assert len(gold["labels"]) == 2
    by_fp = {lb["match"]["fingerprint"]: lb for lb in gold["labels"]}
    fp1, fp2 = ev.finding_fingerprint(fs[0]), ev.finding_fingerprint(fs[1])
    assert by_fp[fp1]["expect"] == {"min": 0, "max": 0}
    assert by_fp[fp2]["expect"] == {"min": 1, "max": 1}
    for lb in gold["labels"]:
        assert lb["criterion"] is True
        assert lb["id"] == f"ARB-{lb['match']['fingerprint']}"
        assert lb["evidence"] == ma.AUTO_EVIDENCE


def test_suggest_and_review_rows_never_merge():
    """建议采纳/需复核不是人判 —— 机器高置信绝不入金标。"""
    rows = [_pre("8#1", "误报", "建议采纳"), _pre("8#2", "正确", "需复核")]
    gold, stats, errors = ma.merge(_fs(), rows, [], None)
    assert not errors and gold["labels"] == []
    assert stats["skipped"] == 2


def test_auto_confirm_requires_explicit_verdict():
    rows = [_pre("8#1", "不确定", "自动确认"), _pre("8#2", "", "自动确认")]
    gold, _, errors = ma.merge(_fs(), rows, [], None)
    assert not errors and gold["labels"] == []


def test_arbitration_merges_with_basis():
    fs = _fs()
    gold, stats, errors = ma.merge(
        fs, [], [_arb("8#1", "误报", "原页为 N/A 划线，非缺失")], None)
    assert not errors and stats["merged_arbitration"] == 1
    lb = gold["labels"][0]
    assert lb["expect"] == {"min": 0, "max": 0}
    assert lb["evidence"] == "原页为 N/A 划线，非缺失"
    assert lb["match"]["fingerprint"] == ev.finding_fingerprint(fs[0])


def test_arbitration_missing_basis_is_error():
    gold, _, errors = ma.merge(_fs(), [], [_arb("8#1", "误报", "")], None)
    assert errors and gold["labels"] == []


def test_arbitration_unknown_uid_is_error():
    _, _, errors = ma.merge(_fs(), [], [_arb("9#9", "正确", "核对过")], None)
    assert errors


def test_arbitration_unrecognized_verdict_is_error():
    _, _, errors = ma.merge(_fs(), [], [_arb("8#1", "大概是误报", "理由")], None)
    assert errors


def test_blank_verdict_is_skipped_not_error():
    gold, stats, errors = ma.merge(_fs(), [], [_arb("8#1", "", "")], None)
    assert not errors and gold["labels"] == [] and stats["skipped"] == 1


def test_arbitration_overrides_auto_confirm():
    fs = _fs()
    gold, stats, errors = ma.merge(
        fs, [_pre("8#1", "误报", "自动确认")],
        [_arb("8#1", "正确", "原页核对确有缺陷")], None)
    assert not errors
    assert stats["merged_arbitration"] == 1 and stats["merged_auto"] == 0
    assert len(gold["labels"]) == 1
    assert gold["labels"][0]["expect"] == {"min": 1, "max": 1}
    assert gold["labels"][0]["evidence"] == "原页核对确有缺陷"


def test_dedup_against_existing_gold_by_fingerprint():
    fs = _fs()
    fp1 = ev.finding_fingerprint(fs[0])
    old = {"schema": "eval-findings/1", "record": "r", "labels": [
        {"id": "OLD", "criterion": True, "evidence": "e", "description": "d",
         "match": {"fingerprint": fp1}, "expect": {"min": 0, "max": 0}},
    ]}
    gold, stats, errors = ma.merge(
        fs, [_pre("8#1", "误报", "自动确认")], [], old)
    assert not errors and stats["deduped"] == 1
    assert [lb["id"] for lb in gold["labels"]] == ["OLD"]


def test_preserves_gold_meta():
    old = {"schema": "eval-findings/1", "record": "slm-51p", "pages": 51,
           "forbid_text": ["篡改", "伪造"], "labels": []}
    gold, _, _ = ma.merge(_fs(), [_pre("8#1", "误报", "自动确认")], [], old)
    assert gold["record"] == "slm-51p" and gold["pages"] == 51
    assert gold["forbid_text"] == ["篡改", "伪造"]
    assert old["labels"] == [], "不得就地改写入参 gold"


def _write_inputs(tmp_path, arb_rows):
    findings = tmp_path / "f.json"
    findings.write_text(json.dumps(_fs()), encoding="utf-8")
    pre = tmp_path / "pre.csv"
    with pre.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=["finding_uid", "判定", "机判", "复核状态"])
        w.writeheader()
        w.writerow(_pre("8#2", "正确", "自动确认"))
    arb = tmp_path / "arb.csv"
    with arb.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=["finding_uid", "终判", "依据"])
        w.writeheader()
        for r in arb_rows:
            w.writerow(r)
    return findings, pre, arb


def test_main_errors_exit2_and_no_write(tmp_path, capsys):
    findings, pre, arb = _write_inputs(tmp_path, [_arb("8#1", "误报", "")])
    out = tmp_path / "gold.json"
    rc = ma.main(["--findings", str(findings), "--prelabel", str(pre),
                  "--arbitration", str(arb), "--out", str(out)])
    assert rc == 2 and not out.exists()
    assert "fail-closed" in capsys.readouterr().err


def test_main_merges_and_output_scores(tmp_path):
    findings, pre, arb = _write_inputs(
        tmp_path, [_arb("8#1", "误报", "原页 N/A 划线")])
    out = tmp_path / "gold.json"
    rc = ma.main(["--findings", str(findings), "--prelabel", str(pre),
                  "--arbitration", str(arb), "--out", str(out), "--record", "unit"])
    assert rc == 0 and out.exists()
    gold = json.loads(out.read_text(encoding="utf-8"))
    assert len(gold["labels"]) == 2
    # 合并出的金标立刻可判：tp 命中绿，fp 目标仍在 ⇒ 红（诚实的修复清单）
    rep = ev.evaluate(_fs(), gold)
    by_id = {r["id"]: r for r in rep["labels"]}
    fp1 = ev.finding_fingerprint(_fs()[0])
    fp2 = ev.finding_fingerprint(_fs()[1])
    assert by_id[f"ARB-{fp2}"]["pass"]
    assert not by_id[f"ARB-{fp1}"]["pass"]


def test_main_empty_findings_exit2(tmp_path):
    findings, pre, _ = _write_inputs(tmp_path, [])
    empty = tmp_path / "empty.json"
    empty.write_text("[]", encoding="utf-8")
    assert ma.main(["--findings", str(empty), "--prelabel", str(pre),
                    "--out", str(tmp_path / "g.json")]) == 2