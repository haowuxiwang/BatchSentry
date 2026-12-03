"""生成**真实语料**规则层校准快照 —— docs/FINDING_CALIBRATION_REAL.json（P0b）。

与 `build_calibration.py`（合成语料，构造性标签）的分工：

- 合成快照给规模（1451 例，零成本可复现），背书"规则对已知缺陷有效"；
- 本快照给分布锚点：真实批记录产物 × 人工标注表，per-rule 真实精确率。

消费侧 `core/finding_quality.rule_is_calibrated` 的双快照纪律：

- real **veto**（n>=10 且 precision<0.90）⇒ 否决合成 sufficient（真实分布上
  误报太多的规则，合成再好也不许免复核）；
- real **sufficient**（n>=30 且 precision>=0.98）⇒ 独立授权 auto；
- 缺真实快照 / 缺条目 ⇒ 回落合成判据（现状不变）。

只统计 `source == "rule"` 且带 rule_id 的 finding：

- 缺 rule_id（旧 job 未落库）⇒ 计入 `unattributed`，不猜归属；
- 标注表查不到 / 判定非 tp/fp ⇒ 计入 `unlabeled`，不当负例。

输出**仅聚合计数**（无描述/批号/页号），可入库。标注表与产物本身含真实
数据，只能放 gitignored 的 devlogs/。

用法：
    python scripts/build_real_calibration.py \
        --findings devlogs/_verify/e2e_slm_r8.json \
        --sheet devlogs/_verify/annot_slm.xlsx
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.build_calibration import MIN_N, MIN_PRECISION  # noqa: E402
from scripts.prelabel_annotations import _desc_key, _norm_label, load_sheet  # noqa: E402
from scripts.score_real_run import assign_uids, load_findings  # noqa: E402

OUT_PATH = ROOT / "docs" / "FINDING_CALIBRATION_REAL.json"
VETO_MIN_N = 10
VETO_MAX_PRECISION = 0.90


def build(findings: list[dict], sheet: dict[str, dict]) -> dict:
    """纯函数：findings × 标注表 → 聚合快照（不含任何原文）。"""
    uids = assign_uids(findings)
    counts: dict[str, dict[str, int]] = {}
    unattributed = unlabeled = 0
    for uid, f in zip(uids, findings):
        if (f.get("source") or "").strip() != "rule":
            continue
        rid = str(f.get("rule_id") or "").strip()
        if not rid:
            unattributed += 1
            continue
        row = sheet.get(uid) or sheet.get(
            _desc_key(f.get("page"), f.get("description") or ""))
        lab = _norm_label((row or {}).get("判定", ""))
        if lab not in ("tp", "fp"):
            unlabeled += 1
            continue
        counts.setdefault(rid, {"tp": 0, "fp": 0})[lab] += 1

    per_rule: dict[str, dict] = {}
    for rid, b in counts.items():
        n = b["tp"] + b["fp"]
        p = round(b["tp"] / n, 4)
        per_rule[rid] = {
            **b, "n": n, "precision": p,
            "sufficient": n >= MIN_N and p >= MIN_PRECISION,
            "veto": n >= VETO_MIN_N and p < VETO_MAX_PRECISION,
        }
    return {
        "schema_version": 1,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "corpus": "real",
        "thresholds": {
            "min_precision": MIN_PRECISION, "min_n": MIN_N,
            "veto_min_n": VETO_MIN_N, "veto_max_precision": VETO_MAX_PRECISION,
        },
        "per_rule": per_rule,
        "unattributed": unattributed,
        "unlabeled": unlabeled,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="真实语料规则层校准快照")
    ap.add_argument("--findings", required=True)
    ap.add_argument("--sheet", required=True, help="人工标注表 csv/xlsx")
    ap.add_argument("--out", default=str(OUT_PATH))
    args = ap.parse_args(argv)

    try:
        findings = load_findings(args.findings)
    except (OSError, ValueError) as exc:
        print(f"[FAIL] 输入不可用：{exc}", file=sys.stderr)
        return 2
    if not findings:
        print("[FAIL] findings 为空 —— 空输入不得出快照", file=sys.stderr)
        return 2
    if not Path(args.sheet).exists():
        print(f"[FAIL] 标注表不存在：{args.sheet}", file=sys.stderr)
        return 2

    cal = build(findings, load_sheet(args.sheet))
    Path(args.out).write_text(
        json.dumps(cal, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    n_ok = sum(1 for b in cal["per_rule"].values() if b["sufficient"])
    n_veto = sum(1 for b in cal["per_rule"].values() if b["veto"])
    print(f"已写入 {args.out}：{len(cal['per_rule'])} 规则有真实标签，"
          f"{n_ok} sufficient，{n_veto} veto；"
          f"unattributed={cal['unattributed']} unlabeled={cal['unlabeled']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())