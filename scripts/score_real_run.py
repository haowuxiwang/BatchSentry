"""按**人工标注集**给一轮真实语料的 findings 打分（R133）。

与既有的 `scripts/eval_findings.py` 的分工（两者并存，不互相替代）：

- `eval_findings.py`：**合成语料** + `docs/FINDING_GROUND_TRUTH.json`，跑规则层，
  量 precision/recall/F1 —— 它证明"规则对已知缺陷有效"，且完全离线可复现。
- 本脚本：**真实批记录**的一轮产物（OCR+LLM 全链路）对着一份**人工标注集**打分。
  标注集含真实批号与页号，只能放 gitignored 的 `devlogs/_verify/gold_*.json`；
  判分逻辑因此单独入库、可单测。

标注集要点：

- 每条 label 必须写 `evidence`。只有 `criterion: true` 才计入 `recall_proxy` ——
  它表示该缺陷有**独立于当前系统输出**的证据（页图核对 / OCR 原文结构 / 用户裁定）。
  从旧一轮输出抄来的条目只能记 `criterion: false`（回归钉），否则就是拿系统验证系统。
- `expect.min` / `expect.max` 判漏报与重复（GMP 复核队列里两种都伤人）。
- `severity_max` 判"过度定性"（把需核对写成 critical）。
- `match.uid`（`"<page>#<页内序号>"`）是**优先**匹配：声明即只按 uid 判，
  不再看 `text_all`/`text_any`。标注表「关键词」列是人工解释而不是定位串，
  拿它做文本匹配会让 `expect 0` 恒成立（B12-0 实测，假通过）。
- `match.fingerprint`（`finding_fingerprint` 内容键）与 uid 同纪律：声明即
  只按内容判。uid 跨运行会因页内条目增减整体漂移，**仲裁合并的金标**
  （merge_arbitration.py）一律用 fingerprint 定位，跨运行仍可判。
- 顶层 `forbid_text` 是全文档禁用措辞（指控性文案），任一命中即失败。

用法：
    python scripts/score_real_run.py --findings devlogs/_verify/e2e_sy_r3.json \
        --gold devlogs/_verify/gold_sy.json
退出码：0 全过；1 有判据失败；2 输入不可用（fail-closed）。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys

SEVERITY_ORDER = {"info": 0, "warning": 1, "critical": 2}


def load_findings(path: str) -> list[dict]:
    """容忍三种外壳：e2e 结果 / {"findings": [...]} / 裸列表。"""
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    if isinstance(data, dict):
        inner = data.get("findings")
        if isinstance(inner, dict):
            inner = inner.get("findings")
        if isinstance(inner, list):
            return inner
        raise ValueError(f"{path}: 找不到 findings 列表")
    if isinstance(data, list):
        return data
    raise ValueError(f"{path}: 无法识别的结构")


def _text_of(f: dict) -> str:
    return f"{f.get('description') or ''} {f.get('ocr_text') or ''}".lower()


def assign_uids(findings: list[dict]) -> list[str]:
    """逐条给出 `finding_uid = "<page>#<页内序号>"`（返回列表与输入同序）。

    页内序号按 `(page, id)` 升序编号 —— 与标注表导出的排序键完全一致，
    因此 `annot_slm.xlsx` 的「页号 + 序号」两列合起来就是 uid，可人工核对。

    ⚠️ 边界（B12-0 实测）：uid 在**同一份产物内**稳定，**跨运行不稳定** ——
    序号是页内相对位置，某页少一条/多一条会让后续条目整体重排。跨运行比对
    请用 `finding_fingerprint`（内容键），不要把 uid 当跨运行主键。
    """
    order = sorted(range(len(findings)),
                   key=lambda i: (int(findings[i].get("page") or 0),
                                  int(findings[i].get("id") or 0), i))
    uids = [""] * len(findings)
    counters: dict[int, int] = {}
    for i in order:
        page = int(findings[i].get("page") or 0)
        counters[page] = counters.get(page, 0) + 1
        uids[i] = f"{page}#{counters[page]}"
    return uids


def finding_fingerprint(f: dict) -> str:
    """内容指纹：`page|source|type|归一化描述` 的 sha1 前 12 位（跨运行可用）。

    与 uid 的分工：uid 是**行号**（人类可核对），指纹是**内容**（机器可比对）。
    代价是改文案就换指纹 —— 因此降噪若只改措辞不改结论，回归会判「已消失」，
    必须有正负对照（把旧条目原样注入）才判得动。
    """
    text = " ".join(str(f.get("description") or "").split()).lower()
    raw = f"{int(f.get('page') or 0)}|{f.get('source') or ''}|{f.get('type') or ''}|{text}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def _matches(f: dict, m: dict, uid: str | None = None) -> bool:
    want_uid = m.get("uid")
    if want_uid:
        # uid 是**结构化**标识：声明了就只按它判，不再拿自由文本兜底。
        # 原因（B12-0 实测）：标注表「关键词」列被人工写成了解释性文字
        # （"因为这个批记录把清洗记录与清洗指令合并…"），拿它做 text_all
        # 会让 `expect 0` 恒成立 —— 那不是修好了，是根本没测。
        return uid == want_uid
    want_fp = m.get("fingerprint")
    if want_fp:
        # 指纹是**内容**标识：声明了就只按它判（与 uid 同纪律）。
        # 跨运行页内序号漂移不影响命中 —— 仲裁金标靠它跨轮判分。
        return finding_fingerprint(f) == want_fp
    page = m.get("page")
    if page is not None and f.get("page") != page:
        return False
    types = m.get("type_any") or []
    if types and str(f.get("type") or "") not in types:
        return False
    text = _text_of(f)
    for needle in m.get("text_all") or []:
        if str(needle).lower() not in text:
            return False
    any_of = m.get("text_any") or []
    if any_of and not any(str(n).lower() in text for n in any_of):
        return False
    for needle in m.get("text_none") or []:
        if str(needle).lower() in text:
            return False
    return True


def evaluate(findings: list[dict], gold: dict) -> dict:
    """纯函数：逐 label 判定 + 全局禁用措辞命中。"""
    uids = assign_uids(findings)
    results = []
    for label in gold.get("labels") or []:
        hit = [f for f, u in zip(findings, uids)
               if _matches(f, label.get("match") or {}, u)]
        exp = label.get("expect") or {}
        lo, hi = exp.get("min", 0), exp.get("max")
        problems: list[str] = []
        if len(hit) < lo:
            problems.append(f"漏报：命中 {len(hit)} < 下限 {lo}")
        if hi is not None and len(hit) > hi:
            problems.append(f"重复：命中 {len(hit)} > 上限 {hi}")
        sev_max = exp.get("severity_max")
        if sev_max and hit:
            worst = max(SEVERITY_ORDER.get(str(f.get("severity") or "info"), 0) for f in hit)
            if worst > SEVERITY_ORDER[sev_max]:
                problems.append(
                    f"过度定性：最高严重度 {worst} > 允许 {SEVERITY_ORDER[sev_max]}"
                )
        results.append({
            "id": label.get("id"),
            "criterion": bool(label.get("criterion", False)),
            "evidence": label.get("evidence"),
            "description": label.get("description"),
            "hits": len(hit),
            "expect": {"min": lo, "max": hi, "severity_max": sev_max},
            "pass": not problems,
            "problems": problems,
            "hit_samples": [
                {
                    "page": f.get("page"), "source": f.get("source"),
                    "type": f.get("type"), "severity": f.get("severity"),
                    "description": (f.get("description") or "")[:120],
                }
                for f in hit[:5]
            ],
        })

    forbid = [str(w) for w in (gold.get("forbid_text") or [])]
    forbidden_hits = [
        {
            "page": f.get("page"), "source": f.get("source"), "type": f.get("type"),
            "word": w, "description": (f.get("description") or "")[:120],
        }
        for f in findings
        for w in forbid
        if w.lower() in _text_of(f)
    ]

    criterion = [r for r in results if r["criterion"]]
    passed = [r for r in criterion if r["pass"]]
    return {
        "record": gold.get("record"),
        "total_findings": len(findings),
        "labels_total": len(results),
        "criterion_labels": len(criterion),
        "criterion_passed": len(passed),
        "recall_proxy": round(len(passed) / len(criterion), 4) if criterion else None,
        "forbidden_hits": forbidden_hits,
        "labels": results,
        "ok": len(passed) == len(criterion) and not forbidden_hits,
    }


def _print_report(rep: dict) -> None:
    print(f"记录: {rep['record']}   findings: {rep['total_findings']}")
    print(f"判据性标签: {rep['criterion_passed']}/{rep['criterion_labels']} 通过"
          f"（recall_proxy={rep['recall_proxy']}）")
    for r in rep["labels"]:
        flag = "PASS" if r["pass"] else "FAIL"
        tag = "判据" if r["criterion"] else "回归钉"
        print(f"  [{flag}] {r['id']} ({tag}, {r['evidence']}) hits={r['hits']} {r['description']}")
        for p in r["problems"]:
            print(f"         - {p}")
        if not r["pass"]:
            for s in r["hit_samples"]:
                print(f"         · p{s['page']}/{s['source']}/{s['type']}/{s['severity']}: "
                      f"{s['description']}")
    if rep["forbidden_hits"]:
        print(f"禁用措辞命中 {len(rep['forbidden_hits'])} 处：")
        for h in rep["forbidden_hits"][:10]:
            print(f"  · p{h['page']}/{h['source']}/「{h['word']}」: {h['description']}")
    print("OVERALL:", "pass" if rep["ok"] else "fail")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="按人工标注集给真实语料 findings 打分")
    ap.add_argument("--findings", required=True)
    ap.add_argument("--gold", required=True)
    ap.add_argument("--json-out", default="")
    args = ap.parse_args(argv)

    try:
        findings = load_findings(args.findings)
        with open(args.gold, encoding="utf-8") as fh:
            gold = json.load(fh)
    except (OSError, ValueError) as exc:
        print(f"[FAIL] 输入不可用：{exc}", file=sys.stderr)
        return 2
    if not findings:
        print("[FAIL] findings 为空 —— 空输入不得判通过", file=sys.stderr)
        return 2
    if not gold.get("labels"):
        print("[FAIL] 标注集没有 label —— 空判据不得判通过", file=sys.stderr)
        return 2

    rep = evaluate(findings, gold)
    _print_report(rep)
    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as fh:
            json.dump(rep, fh, ensure_ascii=False, indent=2)
        print(f"报告: {args.json_out}")
    return 0 if rep["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
