"""把「机器预标注 + 人工仲裁」合并成真实金标（P0b 闭环的后半段）。

输入
----
- findings：一轮真实产物导出 JSON（与 prelabel 同一份，uid 才对得上）；
- prelabel：`prelabel_annotations.py` 的输出 CSV（含 判定/机判/复核状态）；
- arbitration（可选）：分歧仲裁表 CSV（finding_uid/终判/依据）——
  人只填「需复核」那几十条，终判 + 依据都写了才算数；
- gold（可选）：既有金标 JSON，合并时保留 schema/record/pages/forbid_text。

合并纪律（fail-closed）
----------------------
只合并**显式人判**，绝不把机器建议当金标：

1. 仲裁行：终判 ∈ {正确, tp, 误报, fp} 且 依据非空。缺依据 / 终判无法识别 /
   uid 定位不到 ⇒ 记 error，main 退 2 **不写盘**（宁可不合，不可错合）。
2. 预标注行：仅 `复核状态 == 自动确认`（人机一致）且 判定显式 tp/fp。
   `建议采纳` / `需复核` 一律跳过 —— 机器高置信不是人判。
3. 同一 uid 仲裁优先于自动确认（显式终判覆盖历史一致）。

金标形态
--------
- `match.fingerprint`（内容键）而非 uid —— 页内序号跨运行漂移，指纹不漂；
- tp ⇒ expect {min:1, max:1}；fp ⇒ expect {min:0, max:0}（误报回归钉）；
- 一律 `criterion: true`（人工判定本身就是独立于系统输出的证据）；
- 按 fingerprint 对既有 gold 去重。

⚠️ 隐私：输出含真实描述/批号，--out 必须指向 gitignored 的
   `devlogs/_verify/gold_*.json`，严禁写入被跟踪目录。

用法：
    python scripts/merge_arbitration.py \
        --findings devlogs/_verify/e2e_slm_r8.json \
        --prelabel devlogs/_verify/annot_slm_prelabel_llm.csv \
        --arbitration devlogs/_verify/arbitration_slm.csv \
        --gold devlogs/_verify/gold_slm.json \
        --out devlogs/_verify/gold_slm.json
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.prelabel_annotations import _norm_label  # noqa: E402
from scripts.score_real_run import (  # noqa: E402
    assign_uids,
    finding_fingerprint,
    load_findings,
)

AUTO_EVIDENCE = "人机一致自动确认（annot_slm.xlsx 人工判定+机器预标注一致）"


def _read_csv(path: str) -> list[dict]:
    with open(path, encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


def merge(
    findings: list[dict],
    prelabel_rows: list[dict],
    arbitration_rows: list[dict],
    gold: dict | None,
) -> tuple[dict, dict[str, int], list[str]]:
    """纯函数：返回 (new_gold, stats, errors)。errors 非空时调用方不得写盘。"""
    uids = assign_uids(findings)
    by_uid = dict(zip(uids, findings))
    base: dict[str, Any] = dict(gold) if gold else {
        "schema": "eval-findings/1", "record": "", "labels": [], "forbid_text": [],
    }
    labels = list(base.get("labels") or [])
    seen_fp = {
        str((lb.get("match") or {}).get("fingerprint") or "")
        for lb in labels
    } - {""}
    errors: list[str] = []
    stats = {"merged_auto": 0, "merged_arbitration": 0, "skipped": 0, "deduped": 0}
    decided: dict[str, tuple[str, str]] = {}  # uid -> (tp/fp, evidence)

    # 1) 仲裁行：显式终判优先（覆盖同 uid 的自动确认）
    for row in arbitration_rows:
        uid = (row.get("finding_uid") or "").strip()
        verdict = (row.get("终判") or "").strip()
        basis = (row.get("依据") or "").strip()
        if not verdict:
            stats["skipped"] += 1
            continue
        lab = _norm_label(verdict)
        if lab not in ("tp", "fp"):
            errors.append(f"仲裁行 {uid}: 终判「{verdict}」无法识别（只接受 正确/tp/误报/fp）")
            continue
        if not basis:
            errors.append(f"仲裁行 {uid}: 缺依据 —— 显式人判必须写明理由")
            continue
        if uid not in by_uid:
            errors.append(f"仲裁行 {uid}: 在 findings 中定位不到")
            continue
        decided[uid] = (lab, basis)
        stats["merged_arbitration"] += 1

    # 2) 预标注行：只收「自动确认」（人机一致），其余一律跳过
    for row in prelabel_rows:
        uid = (row.get("finding_uid") or "").strip()
        if uid in decided:
            continue
        if (row.get("复核状态") or "").strip() != "自动确认":
            stats["skipped"] += 1
            continue
        lab = _norm_label(row.get("判定", ""))
        if lab not in ("tp", "fp"):
            stats["skipped"] += 1
            continue
        if uid not in by_uid:
            errors.append(f"预标注行 {uid}: 自动确认但在 findings 中定位不到")
            continue
        decided[uid] = (lab, AUTO_EVIDENCE)
        stats["merged_auto"] += 1

    # 3) 落 label：fingerprint 定位 + 去重
    for uid, (lab, evidence) in decided.items():
        f = by_uid[uid]
        fp = finding_fingerprint(f)
        if fp in seen_fp:
            stats["deduped"] += 1
            continue
        seen_fp.add(fp)
        labels.append({
            "id": f"ARB-{fp}",
            "criterion": True,
            "evidence": evidence,
            "description": (f.get("description") or "")[:120],
            "match": {"fingerprint": fp},
            "expect": {"min": 1, "max": 1} if lab == "tp" else {"min": 0, "max": 0},
        })
    base["labels"] = labels
    return base, stats, errors


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="机器预标注 + 人工仲裁 → 真实金标")
    ap.add_argument("--findings", required=True)
    ap.add_argument("--prelabel", required=True)
    ap.add_argument("--arbitration", default="")
    ap.add_argument("--gold", default="")
    ap.add_argument("--out", required=True)
    ap.add_argument("--record", default="", help="无既有 gold 时的记录名")
    args = ap.parse_args(argv)

    try:
        findings = load_findings(args.findings)
        prelabel_rows = _read_csv(args.prelabel)
        arb_rows = _read_csv(args.arbitration) if args.arbitration else []
        gold = json.loads(Path(args.gold).read_text(encoding="utf-8")) if args.gold else None
    except (OSError, ValueError) as exc:
        print(f"[FAIL] 输入不可用：{exc}", file=sys.stderr)
        return 2
    if not findings:
        print("[FAIL] findings 为空 —— 空输入不得合金标", file=sys.stderr)
        return 2
    if gold is None:
        gold = {"schema": "eval-findings/1", "record": args.record,
                "labels": [], "forbid_text": []}

    new_gold, stats, errors = merge(findings, prelabel_rows, arb_rows, gold)
    if errors:
        for e in errors:
            print(f"[FAIL] {e}", file=sys.stderr)
        print(f"[FAIL] {len(errors)} 处仲裁输入不合格 —— 不写盘（fail-closed）", file=sys.stderr)
        return 2
    Path(args.out).write_text(
        json.dumps(new_gold, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"已写入 {args.out}：labels={len(new_gold['labels'])} "
          f"自动确认合并={stats['merged_auto']} 仲裁合并={stats['merged_arbitration']} "
          f"跳过={stats['skipped']} 去重={stats['deduped']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())