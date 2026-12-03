"""Finding 离线评测（M2/T2.3）—— precision / recall / F1 + 噪声 KPI。

定位
----
把"降噪靠手感"变成"可证明"。对 `scripts/synthetic_corpus.py` 的合成语料
（每例埋有已知缺陷）跑**规则层**（纯函数、零 LLM 零 OCR、逐位可复现），
与 `docs/FINDING_GROUND_TRUTH.json` 的标签比对，输出：

- 逐例 TP/FP/FN 与 missing（漏报清单）、unexpected（误报清单）
- 汇总 precision / recall / F1
- 噪声 KPI：`noise_types` 的产出条数占比（当前 = completeness 洪水）

`known_gap=true` 的用例**不计入** P/R（如 self_review 尚无规则覆盖），
但仍打印，作为 M4 的可见 TODO —— 规则落地后把 known_gap 翻成 false 即成验收。

用法：
  python scripts/eval_findings.py                # 文本报告 + 落盘 JSON
  python scripts/eval_findings.py --json         # 额外打印 JSON
  python scripts/eval_findings.py --min-f1 0.9   # 低于阈值退出码 1（可作 CI 门禁）

设计：纯离线（不碰 DB/网络/LLM）。规则层的 LLM 兜底/语义两处调用被替换为
空实现，故不产生任何外部依赖。
"""
from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import sys
from datetime import datetime
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
GT_PATH = REPO_ROOT / "docs" / "FINDING_GROUND_TRUTH.json"

sys.path.insert(0, str(REPO_ROOT))


def _load_corpus_module():
    """importlib 按路径加载 scripts/synthetic_corpus.py（scripts/ 非包）。"""
    path = Path(__file__).parent / "synthetic_corpus.py"
    spec = importlib.util.spec_from_file_location("synthetic_corpus", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["synthetic_corpus"] = mod
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


# ── 加载与校验 ──────────────────────────────────────────────────────────────


def load_ground_truth(path: Path = GT_PATH) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def validate_cases(gt: dict, corpus: dict[str, list[dict]]) -> None:
    """金标与语料的 case_id 必须一一对应（缺一即 RuntimeError）。"""
    gt_ids = [c["case_id"] for c in gt["cases"]]
    missing = [c for c in gt_ids if c not in corpus]
    orphan = [c for c in corpus if c not in gt_ids]
    if missing or orphan:
        raise RuntimeError(
            f"金标/语料 case_id 不一致：金标缺语料={missing}，语料缺金标={orphan}"
        )


# ── 规则层执行（离线：屏蔽 LLM 两条支路）────────────────────────────────────


async def _run_all(corpus: dict[str, list[dict]],
                   case_ids: list[str]) -> dict[str, list[dict]]:
    """单事件循环跑全部 case（屏蔽 LLM 两条支路，零外部依赖）。"""
    from unittest.mock import AsyncMock, patch

    from core.rules import analyze_cross_page

    out: dict[str, list[dict]] = {}
    with patch("core.rules._llm_fallback_check", new=AsyncMock(return_value=[])), \
            patch("core.rules._llm_based_check", new=AsyncMock(return_value=[])):
        for cid in case_ids:
            out[cid] = await analyze_cross_page(corpus[cid], job_id="eval")
    return out


# ── 打分（纯函数）──────────────────────────────────────────────────────────


def score_case(case: dict, findings: list[dict], noise_types: set[str]) -> dict:
    """单例打分（P1b：rule_id 精确匹配）。

    - expect **带 rule_id**：按 (page,type,rule_id) 三元组**多重集**匹配（计数敏感）。
    - expect **无 rule_id**（legacy 11 例）：按 (page,type) **集合语义** —— 吸收该 pair
      的全部 produced（重复不记 FP，保持旧行为）；tp 项回填首条 produced 的 rule_id。
    - FP = remaining 产出中 type 不在 allowed_extra_types 的项。
    tp/fp/fn 项：有 rule_id → [page,type,rule_id]，否则 [page,type]（sorted 兼容旧测试）。
    """
    allowed = set(case.get("allowed_extra_types", []))
    produced = [(f.get("page"), f.get("type"), f.get("rule_id")) for f in findings]
    remaining = list(produced)
    tp: list[list] = []
    fn: list[list] = []
    for e in case.get("expect", []):
        page, ftype = e["page"], e["type"]
        rid = e.get("rule_id")
        if rid is None:
            hits = [x for x in remaining if x[0] == page and x[1] == ftype]
            if hits:
                first_rid = hits[0][2]
                tp.append([page, ftype, first_rid] if first_rid else [page, ftype])
                remaining = [x for x in remaining
                             if not (x[0] == page and x[1] == ftype)]
            else:
                fn.append([page, ftype])
        else:
            triple = (page, ftype, rid)
            if triple in remaining:
                remaining.remove(triple)
                tp.append([page, ftype, rid])
            else:
                fn.append([page, ftype, rid])
    fp: list[list] = []
    for page, ftype, rid in remaining:
        if ftype not in allowed:
            fp.append([page, ftype, rid] if rid else [page, ftype])
    noise = sum(1 for _, t, _ in produced if t in noise_types)
    return {
        "case_id": case["case_id"],
        "known_gap": bool(case.get("known_gap")),
        "n_findings": len(findings),
        "tp": sorted(tp),
        "fp": sorted(fp),
        "fn": sorted(fn),
        "noise": noise,
        "precision": _safe_div(len(tp), len(tp) + len(fp)),
        "recall": _safe_div(len(tp), len(tp) + len(fn)),
    }


def _safe_div(a: int, b: int) -> float | None:
    return round(a / b, 4) if b else None


def aggregate(scored: list[dict]) -> dict:
    """汇总（**排除** known_gap 用例）：micro 口径 P/R/F1。"""
    active = [s for s in scored if not s["known_gap"]]
    tp = sum(len(s["tp"]) for s in active)
    fp = sum(len(s["fp"]) for s in active)
    fn = sum(len(s["fn"]) for s in active)
    p = _safe_div(tp, tp + fp)
    r = _safe_div(tp, tp + fn)
    f1 = round(2 * p * r / (p + r), 4) if (p and r) else None
    total = sum(s["n_findings"] for s in active)
    noise = sum(s["noise"] for s in active)
    # per-rule 分桶：仅统计带 rule_id 的三元组项（legacy 无 rule_id 项不进桶，
    # 但仍计入上面的 micro 汇总）。n = tp+fn = 该规则的期望正例样本量。
    per_rule: dict[str, dict] = {}
    for s in active:
        for kind in ("tp", "fp", "fn"):
            for item in s[kind]:
                if len(item) == 3:
                    b = per_rule.setdefault(item[2], {"tp": 0, "fp": 0, "fn": 0})
                    b[kind] += 1
    for b in per_rule.values():
        b["n"] = b["tp"] + b["fn"]
        b["precision"] = _safe_div(b["tp"], b["tp"] + b["fp"])
        b["recall"] = _safe_div(b["tp"], b["tp"] + b["fn"])
    return {
        "cases_scored": len(active),
        "cases_known_gap": len(scored) - len(active),
        "tp": tp, "fp": fp, "fn": fn,
        "precision": p, "recall": r, "f1": f1,
        "total_findings": total,
        "noise_findings": noise,
        "noise_ratio": _safe_div(noise, total),
        "per_rule": dict(sorted(per_rule.items())),
    }


# ── 编排 ────────────────────────────────────────────────────────────────────


def evaluate() -> dict:
    gt = load_ground_truth()
    mod = _load_corpus_module()
    corpus = mod.build_cases() | mod.build_generated_cases()
    validate_cases(gt, corpus)
    noise_types = set(gt.get("noise_types", []))

    findings_by_case = asyncio.run(
        _run_all(corpus, [c["case_id"] for c in gt["cases"]]))
    scored = [score_case(case, findings_by_case[case["case_id"]], noise_types)
              for case in gt["cases"]]

    return {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "ground_truth": str(GT_PATH.relative_to(REPO_ROOT)),
        "schema_version": gt.get("schema_version"),
        "summary": aggregate(scored),
        "cases": scored,
    }


def _print_report(report: dict) -> None:
    s = report["summary"]
    print("\n════════ Finding 离线评测（规则层）════════")
    failed = [c for c in report["cases"] if c["fp"] or c["fn"]]
    if failed:
        print(f"{'case':<38}{'n':>4} {'TP':>3} {'FP':>3} {'FN':>3}  P/R")
        for c in failed:
            tag = "  [known_gap]" if c["known_gap"] else ""
            p = "—" if c["precision"] is None else f"{c['precision']:.2f}"
            r = "—" if c["recall"] is None else f"{c['recall']:.2f}"
            print(f"{c['case_id']:<38}{c['n_findings']:>4} "
                  f"{len(c['tp']):>3} {len(c['fp']):>3} {len(c['fn']):>3}  {p}/{r}{tag}")
            for kind in ("fn", "fp"):
                for item in c[kind]:
                    label = "漏报" if kind == "fn" else "误报"
                    rid = f" [{item[2]}]" if len(item) == 3 else ""
                    print(f"      {label}: p{item[0]} {item[1]}{rid}")
    else:
        print("  全部 case 通过（无 FP / FN）。")
    print(f"\n汇总（{s['cases_scored']} 例，排除 {s['cases_known_gap']} 例 known_gap）：")
    print(f"  precision={s['precision']}  recall={s['recall']}  F1={s['f1']}")
    print(f"  TP={s['tp']} FP={s['fp']} FN={s['fn']}")
    print(f"  噪声 KPI：{s['noise_findings']}/{s['total_findings']} "
          f"条为噪声类型（占比 {s['noise_ratio']}）")
    per_rule = s.get("per_rule") or {}
    if per_rule:
        print(f"\n  {'rule':<8}{'n':>4} {'TP':>4} {'FP':>4} {'FN':>4}  precision/recall")
        for rid, b in per_rule.items():
            pp = "—" if b["precision"] is None else f"{b['precision']:.3f}"
            rr = "—" if b["recall"] is None else f"{b['recall']:.3f}"
            print(f"  {rid:<8}{b['n']:>4} {b['tp']:>4} {b['fp']:>4} {b['fn']:>4}  {pp}/{rr}")


def _print_real_samples_note() -> None:
    """**独立小节**：真实样本口径（**非判据**，不产生 P/R）。

    与 `cases`（合成语料、规则层、逐位可复现）**分开呈现** —— 真实样本
    **无标签**（`annotation.label is None`）、系统输出**非确定**且来自
    **旧版本**，混进 F1 会产出"看似权威、实则无据"的精度数字。
    """
    print("\n════════ 真实样本口径（**非判据**，不产生 P/R）════════")
    try:
        gt = load_ground_truth()
    except Exception as exc:  # 缺块 / 坏 JSON 不得影响判据路径
        print(f"  （读不到：{exc}）")
        return
    rs = gt.get("real_samples") or {}
    samples = rs.get("samples") or []
    if not samples:
        print("  （未登记真实样本）")
        return
    for s in samples:
        ann = s.get("annotation") or {}
        loc = s.get("locator") or {}
        obs = s.get("observed_system_output") or {}
        print(f"  · {s.get('sample_id')}  标签="
              f"{'已确认' if ann.get('intent_confirmed') else '未确认'}"
              f"（intent_confirmed={bool(ann.get('intent_confirmed'))}）")
        print(f"      标注：规格 `{ann.get('spec_text')}` / 实测 `{ann.get('measured_text')}`")
        print(f"      定位：{loc.get('filename')} p{loc.get('page')}"
              f"（job {loc.get('job_id')}）")
        print(f"      系统输出：该页 {obs.get('page_findings')} 条 findings"
              f"（{obs.get('page_types')}），"
              f"param_out_of_spec={obs.get('page_param_out_of_spec')}；"
              f"实测值命中 {obs.get('measured_value_hits_in_job')} 次")
    print("  ⚠️ 本口径**不进**上面的 F1；合成集口径与真实样本口径**不可混用**。")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Finding 离线评测（M2）")
    ap.add_argument("--json", action="store_true", help="额外打印 JSON")
    ap.add_argument("--out", default=None, help="报告落盘路径（默认 devlogs/）")
    ap.add_argument("--min-f1", type=float, default=None,
                    help="F1 低于该值 → 退出码 1（可作 CI 门禁）")
    args = ap.parse_args(argv)

    report = evaluate()
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out = Path(args.out) if args.out else REPO_ROOT / "devlogs" / f"eval_findings_{stamp}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    _print_report(report)
    _print_real_samples_note()
    print(f"报告: {out}")
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))

    f1 = report["summary"]["f1"]
    if args.min_f1 is not None:
        if f1 is None or f1 < args.min_f1:
            print(f"F1 门禁未达标：{f1} < {args.min_f1}")
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
