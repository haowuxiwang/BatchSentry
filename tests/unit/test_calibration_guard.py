"""T3-5 校准快照/金标防篡改护栏（scripts/calibration_guard.py）。

两层判据各自有判别力测试：
  - 哈希层：改文件不重登记 ⇒ 红；
  - 复算层：**改文件且重登记哈希**仍红（手翻 sufficient/veto 而不动计数）。
后者是关键 —— 只测哈希层的话，"改完顺手 --record" 就绕过了。
"""
from __future__ import annotations

import json

import pytest

from scripts import calibration_guard as cg

SYNTH = {
    "schema_version": 1, "generated_at": "2026-12-03T00:00:00", "seed": 1,
    "thresholds": {"min_precision": 0.98, "min_n": 30},
    "per_rule": {
        "R-A": {"tp": 30, "fp": 0, "fn": 0, "n": 30, "precision": 1.0,
                "recall": 1.0, "sufficient": True},
        "R-B": {"tp": 1, "fp": 1, "fn": 0, "n": 2, "precision": 0.5,
                "recall": 1.0, "sufficient": False},
        # n=0 ⇒ precision=None（eval_findings._safe_div 语义），不得误判
        "R-C": {"tp": 0, "fp": 0, "fn": 3, "n": 0, "precision": None,
                "recall": 0.0, "sufficient": False},
    },
}
REAL = {
    "schema_version": 1, "generated_at": "2026-12-03T00:00:00", "corpus": "real",
    "thresholds": {"min_precision": 0.98, "min_n": 30,
                   "veto_min_n": 10, "veto_max_precision": 0.9},
    "per_rule": {
        "R3": {"tp": 2, "fp": 7, "n": 9, "precision": 0.2222,
               "sufficient": False, "veto": False},
        "R-V": {"tp": 5, "fp": 5, "n": 10, "precision": 0.5,
                "sufficient": False, "veto": True},
    },
    "unattributed": 0, "unlabeled": 0,
}
GOLD = {"schema_version": 1, "cases": []}


def _write(root, rel, obj):
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n",
                 encoding="utf-8")


def _rerecord(root, rel):
    cg.record_snapshot(root, rel, builder="test")


@pytest.fixture()
def root(tmp_path):
    _write(tmp_path, cg.SYNTH_REL, SYNTH)
    _write(tmp_path, cg.REAL_REL, REAL)
    _write(tmp_path, cg.GOLD_REL, GOLD)
    for rel in cg.REGISTERED:
        cg.record_snapshot(tmp_path, rel, builder="test")
    return tmp_path


def _mutate(root, rel, fn):
    data = json.loads((root / rel).read_text(encoding="utf-8"))
    fn(data)
    _write(root, rel, data)


class TestHashLayer:
    def test_clean_passes(self, root):
        assert cg.verify_calibration(root) == []

    def test_tamper_without_rerecord_caught(self, root):
        _mutate(root, cg.SYNTH_REL,
                lambda d: d["per_rule"]["R-B"].update(sufficient=True))
        problems = cg.verify_calibration(root)
        assert any("哈希不符" in p for p in problems)

    def test_missing_manifest_fail_closed(self, root):
        (root / cg.MANIFEST_REL).unlink()
        problems = cg.verify_calibration(root)
        assert problems and "缺失" in problems[0]

    def test_corrupt_manifest_fail_closed(self, root):
        (root / cg.MANIFEST_REL).write_text("{", encoding="utf-8")
        problems = cg.verify_calibration(root)
        assert problems and "损坏" in problems[0]

    def test_missing_snapshot_file(self, root):
        (root / cg.REAL_REL).unlink()
        assert any("缺失" in p for p in cg.verify_calibration(root))

    def test_manifest_extra_entry(self, root):
        m = json.loads((root / cg.MANIFEST_REL).read_text(encoding="utf-8"))
        m["files"]["docs/ROGUE.json"] = {"sha256": "x"}
        _write(root, cg.MANIFEST_REL, m)
        assert any("未登记文件" in p for p in cg.verify_calibration(root))

    def test_manifest_missing_entry(self, root):
        m = json.loads((root / cg.MANIFEST_REL).read_text(encoding="utf-8"))
        del m["files"][cg.GOLD_REL]
        _write(root, cg.MANIFEST_REL, m)
        assert any("缺登记项" in p for p in cg.verify_calibration(root))

    def test_record_rejects_unregistered(self, root):
        with pytest.raises(ValueError):
            cg.record_snapshot(root, "docs/ROGUE.json", builder="test")

    def test_record_preserves_other_entries(self, root):
        before = json.loads((root / cg.MANIFEST_REL).read_text(encoding="utf-8"))
        cg.record_snapshot(root, cg.GOLD_REL, builder="manual (--record)")
        after = json.loads((root / cg.MANIFEST_REL).read_text(encoding="utf-8"))
        assert set(after["files"]) == set(before["files"])
        assert after["files"][cg.SYNTH_REL] == before["files"][cg.SYNTH_REL]


class TestRecomputeLayer:
    """关键判别力：篡改 + 重登记哈希后，复算层仍须抓住。"""

    def test_synthetic_sufficient_flip_rerecorded_still_caught(self, root):
        _mutate(root, cg.SYNTH_REL,
                lambda d: d["per_rule"]["R-B"].update(sufficient=True))
        _rerecord(root, cg.SYNTH_REL)
        problems = cg.verify_calibration(root)
        assert any("sufficient" in p and "R-B" in p for p in problems), problems

    def test_real_sufficient_flip_rerecorded_still_caught(self, root):
        _mutate(root, cg.REAL_REL,
                lambda d: d["per_rule"]["R3"].update(sufficient=True))
        _rerecord(root, cg.REAL_REL)
        assert any("sufficient" in p and "R3" in p
                   for p in cg.verify_calibration(root))

    def test_real_veto_flip_rerecorded_still_caught(self, root):
        _mutate(root, cg.REAL_REL,
                lambda d: d["per_rule"]["R-V"].update(veto=False))
        _rerecord(root, cg.REAL_REL)
        assert any("veto" in p and "R-V" in p
                   for p in cg.verify_calibration(root))

    def test_threshold_drift_caught(self, root):
        _mutate(root, cg.SYNTH_REL, lambda d: d["thresholds"].update(min_n=10))
        _rerecord(root, cg.SYNTH_REL)
        assert any("thresholds" in p for p in cg.verify_calibration(root))

    def test_precision_inconsistent_with_counts(self, root):
        _mutate(root, cg.REAL_REL,
                lambda d: d["per_rule"]["R3"].update(precision=0.9))
        _rerecord(root, cg.REAL_REL)
        assert any("precision" in p for p in cg.verify_calibration(root))

    def test_n_inconsistent_with_counts(self, root):
        _mutate(root, cg.SYNTH_REL,
                lambda d: d["per_rule"]["R-A"].update(n=31))
        _rerecord(root, cg.SYNTH_REL)
        assert any("n=31" in p for p in cg.verify_calibration(root))

    def test_empty_per_rule_anti_vacuity(self, root):
        _mutate(root, cg.SYNTH_REL, lambda d: d.update(per_rule={}))
        _rerecord(root, cg.SYNTH_REL)
        assert any("per_rule" in p for p in cg.verify_calibration(root))

    def test_corrupt_snapshot_json_fail_closed(self, root):
        (root / cg.SYNTH_REL).write_text("{", encoding="utf-8")
        _rerecord(root, cg.SYNTH_REL)
        problems = cg.verify_calibration(root)
        assert any("JSON 解析失败" in p for p in problems)

    def test_missing_field_fail_closed(self, root):
        _mutate(root, cg.REAL_REL, lambda d: d["per_rule"]["R3"].pop("veto"))
        _rerecord(root, cg.REAL_REL)
        assert any("字段缺失" in p for p in cg.verify_calibration(root))

    def test_gold_is_hash_only(self, root):
        # 金标是人工标注，不可复算 —— 改内容 + 显式重登记 ⇒ 通过（边界披露）。
        _mutate(root, cg.GOLD_REL, lambda d: d.update(cases=[{"x": 1}]))
        cg.record_snapshot(root, cg.GOLD_REL, builder="manual (--record)")
        assert cg.verify_calibration(root) == []


class TestCli:
    def test_record_rejects_snapshot_paths(self, root, monkeypatch, capsys):
        monkeypatch.setattr(cg, "ROOT", root)
        assert cg.main(["--record", cg.SYNTH_REL]) == 2
        assert cg.main(["--record", cg.REAL_REL]) == 2

    def test_record_gold_ok(self, root, monkeypatch):
        monkeypatch.setattr(cg, "ROOT", root)
        assert cg.main(["--record", cg.GOLD_REL]) == 0
        assert cg.verify_calibration(root) == []

    def test_check_clean_and_tampered(self, root, monkeypatch):
        monkeypatch.setattr(cg, "ROOT", root)
        assert cg.main(["--check"]) == 0
        _mutate(root, cg.SYNTH_REL,
                lambda d: d["per_rule"]["R-B"].update(sufficient=True))
        assert cg.main(["--check"]) == 1

    def test_usage_error(self, root, monkeypatch):
        monkeypatch.setattr(cg, "ROOT", root)
        assert cg.main([]) == 2
        assert cg.main(["--bogus"]) == 2