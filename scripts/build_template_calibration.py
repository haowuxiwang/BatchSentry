"""模板规格知识库合成校准 —— label-by-construction，零 LLM。

全部内容为自编合成规格（产品名/编号虚构），不读真实模板。
构造已填写页（与 page_cache.structured_json 同构，经 _normalize_pages 归一），
调 backfill_specs + rule_spec._check_param_out_of_spec（直接调规则函数，
llm_queue 只收集不调 LLM），按构造标签算 precision / recall。

超差/冲突 finding 按 (page, type, param) 与标签匹配。
快照落 data/template_specs/TEMPLATE_CALIBRATION.json（gitignored）。

用法：python scripts/build_template_calibration.py
"""
from __future__ import annotations

import json
import re
import sys
from datetime import datetime
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from core.rules.base import _normalize_pages
from core.rules.finding_aggregate import AGG_PARTS
from core.rules.rule_spec import _check_param_out_of_spec
from core.template_spec.inject import backfill_specs

SNAPSHOT_PATH = REPO_ROOT / "data" / "template_specs" / "TEMPLATE_CALIBRATION.json"

FILE_CODE = "SYN-MPD-90001-R01"
VERSION = "01"

#: 9 个合成规格，覆盖 区间 / ≤ / ≥ / ± / 中文不超过 / 括号区间 / 波浪区间。
#: ok / bad1 / bad2 三个值均避开既有护栏（边缘软化 ≤10%、小数丢失、比值离谱 ≥5、
#: 单字符形近混淆 4↔9/5↔6/1↔7），保证 label-by-construction 与 R3 语义一致。
SYN_SPECS = [
    {"param_name": "理论产量", "spec_raw": "114-132", "unit": "kg",
     "ok": "120", "bad1": "200", "bad2": "60"},
    {"param_name": "搅拌压力", "spec_raw": "0.04-0.05MPa", "unit": "MPa",
     "ok": "0.045", "bad1": "0.08", "bad2": "0.02"},
    {"param_name": "罐内压力", "spec_raw": "不超过0.2MPa", "unit": "MPa",
     "ok": "0.1", "bad1": "0.5", "bad2": "0.6"},
    {"param_name": "配液体积", "spec_raw": "【480-520】L", "unit": "L",
     "ok": "500", "bad1": "700", "bad2": "300"},
    {"param_name": "干燥时长", "spec_raw": "12-16", "unit": "小时",
     "ok": "14", "bad1": "24", "bad2": "6"},
    {"param_name": "残留溶剂", "spec_raw": "≤500ppm", "unit": "ppm",
     "ok": "300", "bad1": "800", "bad2": "1500"},
    {"param_name": "收率", "spec_raw": "≥90%", "unit": "%",
     "ok": "95", "bad1": "60", "bad2": "30"},
    {"param_name": "保温温度", "spec_raw": "40±3℃", "unit": "℃",
     "ok": "40", "bad1": "55", "bad2": "30"},
    {"param_name": "滤液pH", "spec_raw": "6.0~8.0", "unit": "",
     "ok": "7.0", "bad1": "3.0", "bad2": "12.0"},
]


def _confirmed_specs() -> list[dict]:
    return [
        {"param_name": s["param_name"], "spec_raw": s["spec_raw"],
         "unit": s["unit"], "record_field": "", "critical": False,
         "file_code": FILE_CODE, "version": VERSION, "status": "confirmed"}
        for s in SYN_SPECS
    ]


def _page(page_info: dict, steps: list[dict]) -> dict:
    return {"page": 1, "data": {
        "page_info": {"page_number": 1, **page_info},
        "steps": steps, "findings": [],
    }}


def _param_step(name: str, value: str, unit: str, spec_range: str = "") -> dict:
    return {"step_no": 1, "operation": "合成工序", "parameters": [
        {"name": name, "value": value, "spec_range": spec_range,
         "unit": unit, "value_source": "handwritten"},
    ]}


def _pi(file_code: str = FILE_CODE, version: str = VERSION) -> dict:
    return {"file_code": file_code, "version": version,
            "product_name": "合成产品甲", "batch_no": "S9001"}


def _build_cases() -> list[dict]:
    cases: list[dict] = []
    for s in SYN_SPECS:
        name = s["param_name"]
        # 合规值（version 用 R01 形态，顺带验证保守归一 R01 ≡ 01）
        cases.append({
            "case_id": f"{name}_ok",
            "page": _page(_pi(version="R01"),
                          [_param_step(name, s["ok"], s["unit"])]),
            "expected": set(),
        })
        # 两个不同形态的超差值
        for tag in ("bad1", "bad2"):
            cases.append({
                "case_id": f"{name}_oos_{tag}",
                "page": _page(_pi(), [_param_step(name, s[tag], s["unit"])]),
                "expected": {(1, "param_out_of_spec", name)},
            })
    # measurements 列回填（合规 / 超差）
    for tag, value, expected in (
        ("ok", "40", set()),
        ("oos", "55", {(1, "param_out_of_spec", "保温温度")}),
    ):
        cases.append({
            "case_id": f"measure_{tag}",
            "page": _page(_pi(), [{"step_no": 1, "operation": "保温巡查",
                                   "measurements": [{
                                       "name": "温度记录",
                                       "values": {"保温温度": {
                                           "actual": value, "spec": "", "unit": "℃",
                                           "value_source": "handwritten"}},
                                   }]}]),
            "expected": expected,
        })
    # file_code 不匹配：不得回填、不得报（无规格 → 进 llm_queue）
    cases.append({
        "case_id": "file_code_mismatch",
        "page": _page(_pi(file_code="SYN-MPD-99999-R01"),
                      [_param_step("理论产量", "200", "kg")]),
        "expected": set(),
    })
    # version 不匹配：同上
    cases.append({
        "case_id": "version_mismatch",
        "page": _page(_pi(version="02"),
                      [_param_step("理论产量", "200", "kg")]),
        "expected": set(),
    })
    # 已有规格冲突：原值 100-110 与模板 114-132 不同 → 冲突 finding；
    # 值 105 对原规格合规 → 不产超差
    cases.append({
        "case_id": "existing_spec_conflict",
        "page": _page(_pi(), [_param_step("理论产量", "105", "kg", "100-110")]),
        "expected": {(1, "template_spec_conflict", "理论产量")},
    })
    # 干净页：匹配但无可回填参数 / 完全不匹配
    cases.append({
        "case_id": "clean_matched",
        "page": _page(_pi(), [{"step_no": 1, "operation": "清场检查",
                               "parameters": []}]),
        "expected": set(),
    })
    cases.append({
        "case_id": "clean_unmatched",
        "page": _page(_pi(file_code="SYN-SOP-88888-R01"),
                      [_param_step("无关参数", "1", "")]),
        "expected": set(),
    })
    return cases


def build() -> dict:
    specs = _confirmed_specs()
    cases = _build_cases()
    tp = fp = fn = 0
    details = []
    for case in cases:
        pages = _normalize_pages([case["page"]])
        res = backfill_specs(pages, specs)
        llm_queue: list = []
        r3 = _check_param_out_of_spec(pages, llm_queue)
        predicted: set[tuple] = set()
        for f in res["findings"]:
            m = re.search(r"参数「(.+?)」", f["description"])
            predicted.add((f["page"], f["type"], m.group(1) if m else ""))
        for f in r3:
            parts = f.get(AGG_PARTS) or {}
            predicted.add((f["page"], f["type"], parts.get("subject", "")))
        expected = case["expected"]
        tp += len(predicted & expected)
        fp += len(predicted - expected)
        fn += len(expected - predicted)
        details.append({
            "case_id": case["case_id"],
            "expected": sorted(expected),
            "predicted": sorted(predicted),
            "missed": sorted(expected - predicted),
            "extra": sorted(predicted - expected),
            "llm_queued": len(llm_queue),
            "stats": res["stats"],
        })
    precision = tp / (tp + fp) if (tp + fp) else 1.0
    recall = tp / (tp + fn) if (tp + fn) else 1.0
    return {
        "schema_version": 1,
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "kind": "template_spec_synthetic_label_by_construction",
        "n": len(cases),
        "tp": tp, "fp": fp, "fn": fn,
        "precision": precision, "recall": recall,
        "cases": details,
    }


def main() -> int:
    snap = build()
    SNAPSHOT_PATH.parent.mkdir(parents=True, exist_ok=True)
    SNAPSHOT_PATH.write_text(
        json.dumps(snap, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"合成校准 n={snap['n']} tp={snap['tp']} fp={snap['fp']} fn={snap['fn']} "
          f"precision={snap['precision']:.4f} recall={snap['recall']:.4f}")
    for c in snap["cases"]:
        if c["missed"] or c["extra"]:
            print(f"  ✗ {c['case_id']}: missed={c['missed']} extra={c['extra']}")
    print(f"快照: {SNAPSHOT_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())