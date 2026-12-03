"""`scripts/score_real_run.py` 的判分契约（R133）。

评分脚本是"准确性"的唯一度量入口 —— 它自己 fail-open（把没命中判成通过、
把空输入判成通过）会让后续所有拟合失去意义。本项目已多次栽在"判据本身不判"。
"""
from __future__ import annotations

import json

import pytest

import scripts.score_real_run as ev


def _f(page=8, ftype="suspicious_date", severity="warning",
       desc="日期读数异常", source="llm_cross"):
    return {"page": page, "type": ftype, "severity": severity,
            "description": desc, "source": source}


GOLD = {
    "record": "unit",
    "forbid_text": ["篡改", "伪造"],
    "labels": [
        {
            "id": "L1", "criterion": True, "evidence": "test", "description": "日期异常只报一条",
            "match": {"page": 8, "type_any": ["suspicious_date"]},
            "expect": {"min": 1, "max": 1, "severity_max": "warning"},
        },
        {
            "id": "L2", "criterion": False, "evidence": "pin", "description": "回归钉",
            "match": {"page": 9}, "expect": {"min": 0},
        },
    ],
}


def test_load_findings_accepts_three_shells(tmp_path):
    body = [_f()]
    for name, payload in {
        "e2e.json": {"job": {"id": "x"}, "findings": {"findings": body}},
        "wrap.json": {"findings": body},
        "bare.json": body,
    }.items():
        p = tmp_path / name
        p.write_text(json.dumps(payload), encoding="utf-8")
        assert ev.load_findings(str(p)) == body, name


def test_load_findings_rejects_garbage(tmp_path):
    p = tmp_path / "bad.json"
    p.write_text(json.dumps({"job": {}}), encoding="utf-8")
    with pytest.raises(ValueError):
        ev.load_findings(str(p))


def test_recall_counts_only_criterion_labels():
    rep = ev.evaluate([_f()], GOLD)
    assert rep["criterion_labels"] == 1
    assert rep["criterion_passed"] == 1
    assert rep["recall_proxy"] == 1.0
    assert rep["labels_total"] == 2


def test_duplicate_over_max_fails():
    """同一误读报两条 ⇒ 判红（0-75 的验收点）。"""
    rep = ev.evaluate([_f(), dict(_f(), description="另一条")], GOLD)
    l1 = next(r for r in rep["labels"] if r["id"] == "L1")
    assert not l1["pass"] and any("重复" in p for p in l1["problems"])
    assert not rep["ok"]


def test_missing_under_min_fails():
    rep = ev.evaluate([_f(page=3)], GOLD)
    l1 = next(r for r in rep["labels"] if r["id"] == "L1")
    assert not l1["pass"] and any("漏报" in p for p in l1["problems"])


def test_severity_ceiling_is_enforced():
    rep = ev.evaluate([_f(severity="critical")], GOLD)
    l1 = next(r for r in rep["labels"] if r["id"] == "L1")
    assert not l1["pass"] and any("过度定性" in p for p in l1["problems"])


def test_forbidden_wording_anywhere_fails():
    rep = ev.evaluate([_f(), _f(page=8, desc="存在记录篡改嫌疑")], GOLD)
    assert len(rep["forbidden_hits"]) == 1
    assert not rep["ok"], "禁用措辞命中不得判通过"


def test_text_and_negative_filters():
    gold = {
        "labels": [{
            "id": "T", "criterion": True, "evidence": "t", "description": "带附注且不含断言",
            "match": {"text_all": ["不作为偏差结论"], "text_none": ["存在逻辑错误"]},
            "expect": {"min": 1, "max": 1},
        }],
    }
    assert ev.evaluate([_f(desc="读数不平衡（不作为偏差结论）")], gold)["ok"]
    assert not ev.evaluate([_f(desc="存在逻辑错误（不作为偏差结论）")], gold)["ok"]


def _two_same_page():
    return [
        dict(_f(page=8, desc="日期读数异常（目标）"), id=1),
        dict(_f(page=8, desc="日期读数异常（另一条）"), id=2),
    ]


def test_assign_uids_is_page_scoped_and_follows_export_order():
    """uid = `<page>#<页内序号>`；序号按 (page,id) 升序 —— 与标注表导出同口径。

    变异方向：改成全局计数器（不按页分组）⇒ 本用例必须红。
    """
    fs = [{"page": 3, "id": 30}, {"page": 1, "id": 12},
          {"page": 3, "id": 31}, {"page": 1, "id": 10}]
    assert ev.assign_uids(fs) == ["3#1", "1#2", "3#2", "1#1"]


def test_uid_match_is_exact_and_beats_free_text():
    """uid 声明后只按 uid 判：既不漏目标，也不被「关键词」式的自由文本挡回。

    变异方向：去掉 uid 分支 ⇒ 同页两条都被命中（len=2 而非 1）⇒ 红。
    """
    fs = _two_same_page()
    uids = ev.assign_uids(fs)
    hits = [f for f, u in zip(fs, uids) if ev._matches(f, {"uid": "8#2"}, u)]
    assert len(hits) == 1 and hits[0]["id"] == 2
    # 负控：改一位数字就不命中（同一页没有 8#9）
    assert not [f for f, u in zip(fs, uids) if ev._matches(f, {"uid": "8#9"}, u)]
    # 优先性：uid 命中时，附带的自由文本条件不得把它挡回去
    assert len([f for f, u in zip(fs, uids)
                if ev._matches(f, {"uid": "8#1", "text_all": ["不可能出现"]}, u)]) == 1


def test_uid_expect_zero_is_red_while_target_still_present():
    """`expect 0` 的 uid 标签必须真的测到东西：目标还在 ⇒ 红；消失 ⇒ 绿。"""
    gold = {"labels": [{
        "id": "FP", "criterion": True, "evidence": "manual", "description": "误报",
        "match": {"uid": "8#2"}, "expect": {"min": 0, "max": 0},
    }]}
    fs = _two_same_page()
    assert not ev.evaluate(fs, gold)["ok"], "目标还在却判绿 = 假通过"
    assert ev.evaluate(fs[:1], gold)["ok"]


def test_non_criterion_label_does_not_gate():
    """钉住既有语义：`ok` 只由 criterion 标签决定 ⇒ 误报回归**必须**标 criterion。

    B12-0 实测：merge 曾把误报写成 criterion:false，`expect 0` 因此从不判红。
    """
    pin = {"labels": [{
        "id": "PIN", "criterion": False, "evidence": "pin", "description": "误报钉",
        "match": {"uid": "8#2"}, "expect": {"min": 0, "max": 0},
    }]}
    rep = ev.evaluate(_two_same_page(), pin)
    assert rep["ok"], "criterion:false 的标签按既有语义不参与 ok"
    assert not rep["labels"][0]["pass"], "但标签自身仍应判出「重复」违规"


def test_fingerprint_is_content_key_and_type_sensitive():
    """指纹是跨运行内容键：空白归一后同文同键；类型/页号变了必须换键。"""
    a = _f(desc="同一条  描述")
    b = _f(desc="同一条 描述")
    assert ev.finding_fingerprint(a) == ev.finding_fingerprint(b)
    assert ev.finding_fingerprint(a) != ev.finding_fingerprint(dict(a, type="other_type"))
    assert ev.finding_fingerprint(a) != ev.finding_fingerprint(dict(a, page=9))


def test_fingerprint_match_is_exact_and_beats_free_text():
    """fingerprint 声明后只按内容判（与 uid 同纪律）。

    变异方向：去掉 fingerprint 分支 ⇒ 同页两条都被自由文本兜底命中 ⇒ 红。
    """
    fs = _two_same_page()
    fp2 = ev.finding_fingerprint(fs[1])
    hits = [f for f in fs if ev._matches(f, {"fingerprint": fp2})]
    assert len(hits) == 1 and hits[0]["id"] == 2
    # 负控：不存在的指纹不命中
    assert not [f for f in fs if ev._matches(f, {"fingerprint": "0" * 12})]
    # 优先性：指纹命中时，附带的自由文本条件不得把它挡回去
    fp1 = ev.finding_fingerprint(fs[0])
    assert len([f for f in fs
                if ev._matches(f, {"fingerprint": fp1, "text_all": ["不可能出现"]})]) == 1


def test_fingerprint_expect_zero_survives_uid_drift():
    """仲裁金标跨运行可判：页内序号整体漂移，内容键仍命中目标。"""
    target = _f(page=8, desc="日期读数异常（另一条）")
    gold = {"labels": [{
        "id": "FP", "criterion": True, "evidence": "manual", "description": "误报",
        "match": {"fingerprint": ev.finding_fingerprint(target)},
        "expect": {"min": 0, "max": 0},
    }]}
    fs = _two_same_page()
    assert not ev.evaluate(fs, gold)["ok"], "目标还在却判绿 = 假通过"
    # 新一轮：同页多了一条更早的条目 ⇒ 目标 uid 从 8#2 漂到 8#3
    drifted = [dict(_f(page=8, desc="新增条目"), id=0)] + fs
    assert ev.assign_uids(drifted)[2] == "8#3"
    assert not ev.evaluate(drifted, gold)["ok"], "uid 漂移不得让误报钉失效"
    assert ev.evaluate(fs[:1], gold)["ok"], "目标消失 ⇒ 绿"


def test_main_fails_closed_on_empty_inputs(tmp_path, capsys):
    gold_p = tmp_path / "gold.json"
    gold_p.write_text(json.dumps(GOLD), encoding="utf-8")
    empty = tmp_path / "empty.json"
    empty.write_text("[]", encoding="utf-8")
    assert ev.main(["--findings", str(empty), "--gold", str(gold_p)]) == 2
    assert "不得判通过" in capsys.readouterr().err

    no_labels = tmp_path / "nolabels.json"
    no_labels.write_text(json.dumps({"labels": []}), encoding="utf-8")
    findings = tmp_path / "f.json"
    findings.write_text(json.dumps([_f()]), encoding="utf-8")
    assert ev.main(["--findings", str(findings), "--gold", str(no_labels)]) == 2


def test_main_exit_code_reflects_verdict(tmp_path):
    gold_p = tmp_path / "gold.json"
    gold_p.write_text(json.dumps(GOLD), encoding="utf-8")
    good = tmp_path / "good.json"
    good.write_text(json.dumps([_f()]), encoding="utf-8")
    assert ev.main(["--findings", str(good), "--gold", str(gold_p)]) == 0
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps([_f(), _f()]), encoding="utf-8")
    assert ev.main(["--findings", str(bad), "--gold", str(gold_p)]) == 1
