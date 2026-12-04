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
- 标注表查不到 / 判定非 tp/fp ⇒ 先查 DB 裁决台账（`--db`，阶段③），
  仍无 ⇒ 计入 `unlabeled`，不当负例。

DB 裁决源（阶段③拍板 b/c/d）：

- `finding_verdicts` 按 (job_id, finding_id) 取**最新**行；confirmed→tp、
  rejected→fp、corrected→单独计数（不计 tp/fp，不参与 precision）；
- 同指纹冲突：**人工仲裁 xlsx > UI 裁决**（仲裁仅在**同 job 内**传播；
  origin='arbitration' 的台账行视同人工仲裁，不被 xlsx 覆盖），覆盖记入
  `arbitration_overrides`（只含指纹/规则号/标签，不含原文）；同指纹仲裁
  标签自相矛盾时不传播；
- 指纹按**完整版本前缀**分组（fp-v1 / fp-v2 …），跨版本不合并、不仲裁；
- fail-closed：`--db` 给了但库不可读 / 缺表 / verdict 非法 / origin 非法 /
  rejected 缺理由 / 指纹格式非法 ⇒ 显式失败（exit 2 / ValueError），
  绝不静默回落成"只用标注表"。

输出**仅聚合计数**（无描述/批号/页号），可入库。标注表与产物本身含真实
数据，只能放 gitignored 的 devlogs/。

用法：
    python scripts/build_real_calibration.py \
        --findings devlogs/_verify/e2e_slm_r8.json \
        --sheet devlogs/_verify/annot_slm.xlsx \
        [--db devlogs/app.db]
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.finding_fingerprint import structured_fingerprint  # noqa: E402
from scripts.build_calibration import MIN_N, MIN_PRECISION  # noqa: E402
from scripts.calibration_guard import record_snapshot  # noqa: E402
from scripts.prelabel_annotations import _desc_key, _norm_label, load_sheet  # noqa: E402
from scripts.score_real_run import assign_uids, load_findings  # noqa: E402

OUT_PATH = ROOT / "docs" / "FINDING_CALIBRATION_REAL.json"
VETO_MIN_N = 10
VETO_MAX_PRECISION = 0.90


def load_verdicts(db_path: str) -> list[dict]:
    """读裁决台账（只读连接）。缺表/不可读 ⇒ 异常上抛，由 main 判 exit 2。"""
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        con.row_factory = sqlite3.Row
        rows = con.execute(
            "SELECT id, job_id, finding_id, fingerprint, page, source, type, "
            "rule_id, user_rule_id, verdict, origin, reviewer_note "
            "FROM finding_verdicts ORDER BY id"
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        con.close()


def _latest_verdicts(verdicts: list[dict] | None) -> dict[tuple, dict]:
    """纯函数：台账行 → 按 (job_id, finding_id) 取最新行（id 最大者）。

    fail-closed：verdict 非法 / origin 非法 / rejected 缺理由 / 指纹格式非法
    ⇒ ValueError（不静默跳过）；只收 source='rule'（与 build 的口径一致，
    llm 行不入规则校准）。
    """
    latest: dict[tuple, dict] = {}
    for v in sorted(verdicts or [], key=lambda r: int(r.get("id") or 0)):
        verdict = str(v.get("verdict") or "")
        if verdict not in ("confirmed", "rejected", "corrected"):
            raise ValueError(f"裁决台账含未知 verdict: {verdict!r}（fail-closed）")
        fp = str(v.get("fingerprint") or "")
        if not fp.startswith("fp-v") or ":" not in fp:
            raise ValueError(f"裁决台账指纹格式非法: {fp!r}（fail-closed）")
        origin = str(v.get("origin") or "")
        if origin not in ("ui", "arbitration"):
            raise ValueError(f"裁决台账含未知 origin: {origin!r}（fail-closed）")
        if verdict == "rejected" and not str(v.get("reviewer_note") or "").strip():
            raise ValueError(f"裁决台账 rejected 行缺理由（id={v.get('id')}）"
                             f"—— fail-closed")
        if str(v.get("source") or "").strip() != "rule":
            continue
        latest[(v.get("job_id"), v.get("finding_id"))] = v
    return latest


def build(findings: list[dict], sheet: dict[str, dict],
          verdicts: list[dict] | None = None) -> dict:
    """纯函数：findings × 标注表 × 裁决台账 → 聚合快照（不含任何原文）。"""
    uids = assign_uids(findings)
    latest = _latest_verdicts(verdicts)
    matched: set[tuple] = set()
    stale = 0
    # pass 1：逐条定标签。标注表（人工仲裁）优先；其次 DB 最新裁决。
    # entries: (rule_id, label, origin, fingerprint, job_id)
    entries: list[tuple[str, str, str, str, str]] = []
    sheet_fp_labels: dict[tuple[str, str], set[str]] = {}
    unattributed = unlabeled = 0
    for uid, f in zip(uids, findings):
        if (f.get("source") or "").strip() != "rule":
            continue
        rid = str(f.get("rule_id") or "").strip()
        if not rid:
            unattributed += 1
            continue
        fp = structured_fingerprint(f)
        row = sheet.get(uid) or sheet.get(
            _desc_key(f.get("page"), f.get("description") or ""))
        lab = _norm_label((row or {}).get("判定", ""))
        if lab in ("tp", "fp"):
            entries.append((rid, lab, "sheet", fp, f.get("job_id")))
            sheet_fp_labels.setdefault((f.get("job_id"), fp), set()).add(lab)
            continue
        key = (f.get("job_id"), f.get("id"))
        v = latest.get(key)
        if v is not None:
            if str(v.get("fingerprint")) != fp:
                # 裁决时的结构身份与当前产物不一致（如重分析改了 rule_id）
                # ⇒ 不套用旧裁决，单独披露，不猜。
                stale += 1
                unlabeled += 1
                continue
            matched.add(key)
            if v["verdict"] == "corrected":
                entries.append((rid, "corrected", v["origin"], fp, f.get("job_id")))
            else:
                entries.append((rid, "tp" if v["verdict"] == "confirmed" else "fp",
                                v["origin"], fp, f.get("job_id")))
            continue
        unlabeled += 1

    # pass 2：同指纹仲裁（拍板 c）——UI 标签与人工仲裁冲突时仲裁胜出。
    # 指纹键含版本前缀 ⇒ fp-v1 与 fp-v2 天然不合并、不互相仲裁；
    # 仲裁键含 job_id ⇒ 跨 job 同指纹不互相仲裁（Round 141 F4）。
    counts: dict[str, dict[str, int]] = {}
    overrides: list[dict] = []
    verdicts_applied = 0
    for rid, lab, origin, fp, job_id in entries:
        bucket = counts.setdefault(rid, {"tp": 0, "fp": 0, "corrected": 0})
        if origin in ("ui", "arbitration"):
            verdicts_applied += 1
        if lab == "corrected":
            bucket["corrected"] += 1
            continue
        if origin == "ui":
            arb = sheet_fp_labels.get((job_id, fp))
            if arb and len(arb) == 1:
                winner = next(iter(arb))
                if winner != lab:
                    overrides.append({
                        "fingerprint": fp, "rule_id": rid,
                        "ui_label": lab, "arbitration_label": winner,
                        "reason": "人工仲裁 xlsx 优先于 UI 裁决（阶段③拍板 c）",
                    })
                    lab = winner
        bucket[lab] += 1

    per_rule: dict[str, dict] = {}
    for rid, b in counts.items():
        n = b["tp"] + b["fp"]
        p = round(b["tp"] / n, 4) if n else 0.0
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
        "verdicts_applied": verdicts_applied,
        "verdicts_unmatched": len(latest) - len(matched) - stale,
        "verdicts_stale": stale,
        "arbitration_overrides": overrides,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="真实语料规则层校准快照")
    ap.add_argument("--findings", required=True)
    ap.add_argument("--sheet", required=True, help="人工标注表 csv/xlsx")
    ap.add_argument("--db", default=None,
                    help="SQLite 库路径（读 finding_verdicts 裁决台账，阶段③）")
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
    verdicts = None
    if args.db:
        try:
            verdicts = load_verdicts(args.db)
        except (OSError, ValueError, sqlite3.Error) as exc:
            print(f"[FAIL] 裁决台账不可用（fail-closed，不静默回落）：{exc}",
                  file=sys.stderr)
            return 2

    cal = build(findings, load_sheet(args.sheet), verdicts)
    Path(args.out).write_text(
        json.dumps(cal, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    # T3-5：只有落盘到被跟踪的正式快照位才登记哈希（--out 指别处是试算，不登记）。
    if Path(args.out).resolve() == OUT_PATH.resolve():
        record_snapshot(ROOT, "docs/FINDING_CALIBRATION_REAL.json",
                        builder="scripts/build_real_calibration.py")
    n_ok = sum(1 for b in cal["per_rule"].values() if b["sufficient"])
    n_veto = sum(1 for b in cal["per_rule"].values() if b["veto"])
    print(f"已写入 {args.out}：{len(cal['per_rule'])} 规则有真实标签，"
          f"{n_ok} sufficient，{n_veto} veto；"
          f"unattributed={cal['unattributed']} unlabeled={cal['unlabeled']}；"
          f"verdicts_applied={cal['verdicts_applied']} "
          f"unmatched={cal['verdicts_unmatched']} stale={cal['verdicts_stale']} "
          f"arbitration_overrides={len(cal['arbitration_overrides'])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())