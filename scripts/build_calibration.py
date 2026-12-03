"""生成规则层金标校准快照（P2）—— docs/FINDING_CALIBRATION.json。

跑 `eval_findings.evaluate()`（合成语料 1451 例，label-by-construction，
seed 固定、逐位可复现、零 LLM/OCR/网络），把 per-rule 的
tp/fp/fn/n/precision/recall 落成**快照**，并按阈值判 `sufficient`：

    sufficient = n >= 30 且 precision >= 0.98

消费方：`core/finding_quality.review_assurance` 的 auto 层 —— 只有
sufficient 的 rule_id 才允许"免复核"；缺文件/缺条目 ⇒ 降 suggest
（fail-closed）。与 dependency_vulns 同一模式：**生成侧重算，消费侧只读
快照**，运行期零评测开销、离线可用。

用法：
  python scripts/build_calibration.py    # 生成/刷新快照（约 40-60s）

⚠️ 本快照背书的是**合成语料上的规则层**（构造性标签），不是真实批记录
   分布；真实样本口径见 eval_findings 的独立小节，二者不可混用。
"""
from __future__ import annotations

import importlib.util
import json
import sys
from datetime import datetime
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
OUT_PATH = REPO_ROOT / "docs" / "FINDING_CALIBRATION.json"
MIN_PRECISION = 0.98
MIN_N = 30


def _load_module(name: str, path: Path):
    """scripts/ 非包 ⇒ importlib 按路径加载（与 eval_findings 同一模式）。"""
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def build() -> dict:
    ev = _load_module("eval_findings", Path(__file__).parent / "eval_findings.py")
    corpus = ev._load_corpus_module()
    report = ev.evaluate()
    per_rule: dict[str, dict] = {}
    for rid, b in report["summary"]["per_rule"].items():
        p = b["precision"]
        per_rule[rid] = {
            **b,
            "sufficient": b["n"] >= MIN_N and p is not None and p >= MIN_PRECISION,
        }
    return {
        "schema_version": 1,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "seed": corpus.DEFAULT_SEED,
        "thresholds": {"min_precision": MIN_PRECISION, "min_n": MIN_N},
        "per_rule": per_rule,
    }


def main() -> int:
    cal = build()
    OUT_PATH.write_text(json.dumps(cal, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8")
    # T3-5：快照落盘 ⇒ 同步登记哈希清单（单一实现点在 calibration_guard）。
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    from scripts.calibration_guard import record_snapshot
    record_snapshot(REPO_ROOT, "docs/FINDING_CALIBRATION.json",
                    builder="scripts/build_calibration.py")
    n_ok = sum(1 for b in cal["per_rule"].values() if b["sufficient"])
    print(f"已写入 {OUT_PATH.relative_to(REPO_ROOT)}："
          f"{n_ok}/{len(cal['per_rule'])} 规则 sufficient"
          f"（precision>={MIN_PRECISION} 且 n>={MIN_N}）")
    for rid, b in cal["per_rule"].items():
        if not b["sufficient"]:
            print(f"  不足: {rid} n={b['n']} precision={b['precision']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())